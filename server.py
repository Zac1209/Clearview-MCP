"""
ClearView Partner Connect MCP server (remote, Streamable HTTP, stateless JSON).

Every operation in swagger.json becomes one MCP tool. Upstream calls are
authenticated with an OAuth2 client credentials token and the ClearView
authorizationKey query parameter.
"""
import asyncio
import hmac
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

# ---------------------------------------------------------------- config
SPEC_PATH = Path(os.getenv("CV_SPEC_PATH", Path(__file__).with_name("swagger.json")))
BASE_URL = os.getenv("CV_BASE_URL", "").rstrip("/")
TOKEN_URL = os.getenv("CV_TOKEN_URL", "")
CLIENT_ID = os.getenv("CV_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("CV_CLIENT_SECRET", "")
SCOPE = os.getenv("CV_SCOPE", "")
AUDIENCE = os.getenv("CV_AUDIENCE", "")
CLIENT_AUTH = os.getenv("CV_CLIENT_AUTH", "body")  # "body" or "basic"
DEFAULT_AUTH_KEY = os.getenv("CV_AUTHORIZATION_KEY", "")
EXTRA_HEADERS = json.loads(os.getenv("CV_EXTRA_HEADERS", "{}") or "{}")
PATH_SECRET = os.getenv("MCP_PATH_SECRET", "")
MAX_CHARS = int(os.getenv("MCP_MAX_RESPONSE_CHARS", "100000"))
TIMEOUT = float(os.getenv("CV_TIMEOUT_SECONDS", "60"))

SUPPORTED_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26"]
SERVER_INFO = {"name": "clearview-mcp", "version": "1.0.0"}
HTTP_METHODS = ("get", "post", "put", "patch", "delete")

# ---------------------------------------------------------------- spec -> tools
SPEC = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
COMPONENTS = SPEC.get("components", {}).get("schemas", {})


def resolve(schema, depth=0, seen=()):
    """Inline $refs so each tool schema is self contained."""
    if isinstance(schema, list):
        return [resolve(s, depth, seen) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        if name in seen or depth > 8:
            return {"type": "object", "description": f"See {name} (recursive)"}
        return resolve(COMPONENTS.get(name, {}), depth + 1, seen + (name,))
    out = {}
    for k, v in schema.items():
        if k in ("example", "examples", "xml", "externalDocs"):
            continue
        out[k] = resolve(v, depth, seen)
    return out


NAME_OVERRIDES = {
    ("get", "/api/v2/shiftStrategy/employee/{employeeId}"): "GetShiftStrategiesByEmployee",
    ("get", "/api/v2/timezone"): "GetTimeZones",
    ("get", "/api/v2/timezone/{timeZoneId}"): "GetTimeZoneById",
}


def tool_name(op, method, path, used):
    if (method, path) in NAME_OVERRIDES:
        used.add(NAME_OVERRIDES[(method, path)])
        return NAME_OVERRIDES[(method, path)]
    raw = (op.get("operationId") or "").split(".")[-1]
    raw = raw.replace("2.0_", "")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]+", raw or ""):
        parts = [p for p in path.split("/") if p and p not in ("api", "v2")]
        parts = ["by_" + p[1:-1] if p.startswith("{") else p for p in parts]
        raw = method + "_" + "_".join(parts)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", raw)[:64]
    base, i = name, 2
    while name in used:
        name = f"{base[:60]}_{i}"
        i += 1
    used.add(name)
    return name


def is_destructive(method, path):
    return method == "delete" or "terminate" in path or method in ("put", "patch")


TOOLS = {}
_used = set()
for path, item in SPEC.get("paths", {}).items():
    shared = item.get("parameters", [])
    for method, op in item.items():
        if method not in HTTP_METHODS or not isinstance(op, dict):
            continue
        params = [resolve(p) for p in shared + op.get("parameters", [])]
        props, required, path_p, query_p, header_p = {}, [], [], [], []
        for p in params:
            n, loc = p["name"], p.get("in")
            sch = dict(p.get("schema", {"type": "string"}))
            if p.get("description"):
                sch["description"] = p["description"]
            if n == "authorizationKey":
                sch["description"] = ("ClearView authorization key (org scope). "
                                      "Optional: defaults to the server's configured key.")
                props[n] = sch
                query_p.append(n)
                continue
            props[n] = sch
            if p.get("required") or loc == "path":
                required.append(n)
            {"path": path_p, "query": query_p, "header": header_p}.get(loc, query_p).append(n)

        has_body = False
        rb = op.get("requestBody")
        if rb:
            content = rb.get("content", {})
            body_schema = (content.get("application/json") or next(iter(content.values()), {})).get("schema")
            if body_schema:
                has_body = True
                bs = resolve(body_schema)
                bs["description"] = rb.get("description", "Request body (JSON).")
                props["body"] = bs
                if rb.get("required", True):
                    required.append("body")

        name = tool_name(op, method, path, _used)
        desc = (op.get("summary") or "").strip()
        if op.get("description") and op["description"].strip() != desc:
            desc += "\n\n" + op["description"].strip()
        desc += f"\n\n{method.upper()} {path}"
        if is_destructive(method, path):
            desc += "\nWRITES LIVE DATA IN CLEARVIEW. Confirm with the user before calling."

        annotations = {
            "title": op.get("summary", name)[:120],
            "readOnlyHint": method == "get",
            "destructiveHint": is_destructive(method, path),
            "idempotentHint": method in ("get", "put", "delete"),
            "openWorldHint": True,
        }
        TOOLS[name] = {
            "def": {
                "name": name,
                "description": desc,
                "inputSchema": {"type": "object", "properties": props,
                                "required": sorted(set(required)),
                                "additionalProperties": False},
                "annotations": annotations,
            },
            "method": method.upper(), "path": path, "path_p": path_p,
            "query_p": query_p, "header_p": header_p, "has_body": has_body,
        }

# ---------------------------------------------------------------- upstream auth
_token = {"value": None, "exp": 0.0}
_token_lock = asyncio.Lock()


async def get_token(client: httpx.AsyncClient, force=False):
    if not TOKEN_URL:
        return None
    async with _token_lock:
        if not force and _token["value"] and time.time() < _token["exp"] - 60:
            return _token["value"]
        data = {"grant_type": "client_credentials"}
        if SCOPE:
            data["scope"] = SCOPE
        if AUDIENCE:
            data["audience"] = AUDIENCE
        auth = None
        if CLIENT_AUTH == "basic":
            auth = (CLIENT_ID, CLIENT_SECRET)
        else:
            data["client_id"], data["client_secret"] = CLIENT_ID, CLIENT_SECRET
        r = await client.post(TOKEN_URL, data=data, auth=auth)
        r.raise_for_status()
        j = r.json()
        _token["value"] = j["access_token"]
        _token["exp"] = time.time() + float(j.get("expires_in", 3600))
        return _token["value"]


# ---------------------------------------------------------------- tool execution
def text_result(text, is_error=False):
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + (f"\n\n[Truncated at {MAX_CHARS} chars. "
                                   "Narrow the date range or use a more specific endpoint.]")
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


async def call_tool(name, args):
    t = TOOLS.get(name)
    if not t:
        return text_result(f"Unknown tool: {name}", True)
    if not BASE_URL:
        return text_result("Server misconfigured: CV_BASE_URL is not set.", True)
    args = dict(args or {})

    path = t["path"]
    for p in t["path_p"]:
        if p not in args:
            return text_result(f"Missing required path parameter: {p}", True)
        path = path.replace("{" + p + "}", quote(str(args[p]), safe=""))

    query = {q: args[q] for q in t["query_p"] if q in args and args[q] is not None}
    if "authorizationKey" in t["query_p"] and not query.get("authorizationKey") and DEFAULT_AUTH_KEY:
        query["authorizationKey"] = DEFAULT_AUTH_KEY
    query = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in query.items()}

    headers = {"Accept": "application/json", **EXTRA_HEADERS}
    for h in t["header_p"]:
        if h in args:
            headers[h] = str(args[h])

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for attempt in (0, 1):
            try:
                tok = await get_token(client, force=attempt == 1)
            except Exception as e:
                return text_result(f"OAuth token request failed: {e}", True)
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            kw = {"params": query, "headers": headers}
            if t["has_body"] and "body" in args:
                kw["json"] = args["body"]
            try:
                r = await client.request(t["method"], BASE_URL + path, **kw)
            except Exception as e:
                return text_result(f"Request to ClearView failed: {e}", True)
            if r.status_code == 401 and tok and attempt == 0:
                continue  # token may have been revoked; refresh once
            break

    try:
        body = json.dumps(r.json(), indent=1, ensure_ascii=False)
    except Exception:
        body = r.text or ""
    if r.status_code >= 400:
        return text_result(f"HTTP {r.status_code} from ClearView\n{body}", True)
    return text_result(body if body else f"HTTP {r.status_code} (no content)")


# ---------------------------------------------------------------- JSON-RPC / MCP
def rpc_result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def rpc_error(id_, code, msg):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": msg}}


async def handle_message(msg):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return rpc_error(None, -32600, "Invalid Request")
    method, id_, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if id_ is None:  # notification
        return None
    if method == "initialize":
        req = params.get("protocolVersion")
        ver = req if req in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return rpc_result(id_, {
            "protocolVersion": ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": (
                "Tools for the ClearView restaurant management API (employees, jobs and pay, "
                "store assignments, timecards, live POS sales, stores, organization). "
                "Start with GetOrganizationByIdIncludingStores to find store IDs and numbers. "
                "Live sales date params are UTC, format YYYY-MM-ddTHH:mm:ss. "
                "Any tool marked as writing live data changes payroll/HR records: "
                "always show the user exactly what will change and get explicit confirmation first."),
        })
    if method == "ping":
        return rpc_result(id_, {})
    if method == "tools/list":
        return rpc_result(id_, {"tools": [t["def"] for t in TOOLS.values()]})
    if method == "tools/call":
        return rpc_result(id_, await call_tool(params.get("name"), params.get("arguments")))
    if method in ("resources/list", "prompts/list"):
        return rpc_result(id_, {method.split("/")[0]: []})
    return rpc_error(id_, -32601, f"Method not found: {method}")


async def mcp_endpoint(request: Request):
    if PATH_SECRET and not hmac.compare_digest(request.path_params.get("secret", ""), PATH_SECRET):
        return PlainTextResponse("Not found", status_code=404)
    if request.method == "GET":
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})
    if request.method == "DELETE":
        return Response(status_code=200)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(rpc_error(None, -32700, "Parse error"), status_code=400)
    if isinstance(payload, list):
        out = [r for r in await asyncio.gather(*(handle_message(m) for m in payload)) if r]
        return JSONResponse(out) if out else Response(status_code=202)
    out = await handle_message(payload)
    return JSONResponse(out) if out else Response(status_code=202)


async def health(_):
    return JSONResponse({"ok": True, "tools": len(TOOLS), "base_url_set": bool(BASE_URL),
                         "oauth_set": bool(TOKEN_URL and CLIENT_ID)})


mcp_path = "/mcp/{secret}" if PATH_SECRET else "/mcp"
app = Starlette(routes=[
    Route("/health", health),
    Route(mcp_path, mcp_endpoint, methods=["GET", "POST", "DELETE"]),
])

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
