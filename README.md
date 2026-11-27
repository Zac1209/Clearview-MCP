# ClearView MCP server

Remote MCP server exposing all 54 ClearView Partner Connect API v2 operations
(generated from `swagger.json`) as tools for Claude. Streamable HTTP, stateless.

## Endpoints
- `POST /mcp/<MCP_PATH_SECRET>`  MCP endpoint (add this URL as a custom connector in Claude)
- `GET /health`  status check

## Config (environment variables)
See `.env.example`. Required: `CV_BASE_URL`, `MCP_PATH_SECRET`.
OAuth2 client credentials: `CV_TOKEN_URL`, `CV_CLIENT_ID`, `CV_CLIENT_SECRET`, optional `CV_SCOPE`, `CV_AUDIENCE`.
Token is cached and refreshed automatically, with one retry on 401.
`CV_AUTHORIZATION_KEY` is the default org key; any tool call can override it.

## Deploy on Render (doable from iPhone)
1. Create a private GitHub repo and upload these files (github.com in Safari, "Add file" then "Upload files").
2. Render: New, Blueprint, pick the repo. It reads `render.yaml`.
3. Fill the env vars. `MCP_PATH_SECRET` is generated; copy it from the Environment tab.
4. Check `https://<your-app>.onrender.com/health` shows `base_url_set: true` and `oauth_set: true`.
5. Claude: Settings, Connectors, Add custom connector, URL
   `https://<your-app>.onrender.com/mcp/<MCP_PATH_SECRET>`.

## Security notes
- The secret path is the only gate on the MCP endpoint. Treat the full URL like a password.
- Write tools (POST/PUT/PATCH/DELETE, terminate, rehire, pay) are flagged `destructiveHint`
  so Claude asks before calling them.
- Use a paid instance (no cold starts) and keep the repo private.

## Local run
```
pip install -r requirements.txt
export $(cat .env | xargs) && python server.py
```
