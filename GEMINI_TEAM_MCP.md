# Gemini Team custom MCP server setup

This guide covers connecting JOM Agency OS MCP servers to **Gemini Admin Console → Library → Add MCP server**.

Pilot order:

1. Meta OS (`meta-mcp-prod`)
2. JOM Agency OS
3. BrioStack

Gemini Team requires a public HTTPS Streamable HTTP MCP endpoint and OAuth 2.0 authorization-code flow with a **confidential client** (Client ID + Client Secret). PKCE-only public clients are not sufficient. Gemini verification also requires a **refresh token**.

Official docs: [Set up a custom MCP server connection](https://docs.cloud.google.com/gemini-enterprise/client/team/admin/custom-mcp-server)

## Required secrets and environment variables

Inject these on Cloud Run from GCP Secret Manager. Do not hardcode values in source, images, or Gemini screenshots.

| Variable | Source | Purpose |
| --- | --- | --- |
| `MCP_API_KEY` | Secret Manager (existing MCP key) | Static Bearer auth for Claude Desktop, Cursor, and other existing connectors. Also accepted as the OAuth access token. |
| `OAUTH_CLIENT_ID` | Secret Manager | Confidential OAuth client id entered in Gemini Admin Console. |
| `OAUTH_CLIENT_SECRET` | Secret Manager | Confidential OAuth client secret entered in Gemini Admin Console. |
| `MCP_SERVER_BASE_URL` | Cloud Run env | Public HTTPS origin, for example `https://meta-mcp-prod-<hash>.us-central1.run.app`. Discovery metadata advertises this origin. |
| `OAUTH_ALLOWED_REDIRECT_ORIGINS` | Optional Cloud Run env | Extra redirect hosts. Gemini (`vertexaisearch.cloud.google.com`) and Claude.ai are allowed by default. |
| `OAUTH_TOKEN_SIGNING_KEY` | Optional Secret Manager | HMAC key for signed authorization codes and refresh tokens. When unset, the signer is derived from `OAUTH_CLIENT_SECRET` and the MCP API key so tokens survive Cloud Run instance replacement. |
| `OAUTH_DYNAMODB_TABLE` | Cloud Run env | DynamoDB table (partition key `code`, type S) used as the shared single-use store for authorization codes. **Required for the confidential Gemini client**: signed codes verify on any Cloud Run instance, so without shared single-use state a code could be replayed on another instance. Confidential code exchange fails closed when this is unset. Enable TTL on the `expires` attribute to purge claimed codes. |
| `SECRET_PATH` | Cloud Run env | Existing GCP secret path used to load the MCP API key when `MCP_API_KEY` is not injected directly. |

Example Secret Manager entries (names are illustrative):

```bash
# Generate a confidential client pair once per MCP server / tenant.
# Store the values in Secret Manager; never commit them.
python3 - <<'PY'
import secrets
print("OAUTH_CLIENT_ID=" + secrets.token_urlsafe(24))
print("OAUTH_CLIENT_SECRET=" + secrets.token_urlsafe(48))
PY

gcloud secrets create meta-mcp-oauth-client-id --replication-policy=automatic
gcloud secrets create meta-mcp-oauth-client-secret --replication-policy=automatic
# then add versions from a local file or stdin, and grant the Cloud Run SA secretAccessor
```

Cloud Run injection example:

```bash
gcloud run services update meta-mcp-prod \
  --region=us-central1 \
  --update-secrets=MCP_API_KEY=pestpro-integrations-mcp-api-key:latest,OAUTH_CLIENT_ID=meta-mcp-oauth-client-id:latest,OAUTH_CLIENT_SECRET=meta-mcp-oauth-client-secret:latest \
  --update-env-vars=MCP_SERVER_BASE_URL=https://<meta-mcp-prod-cloud-run-host>
```

Gemini registers this redirect URI on the IdP / MCP authorization server:

```
https://vertexaisearch.cloud.google.com/oauth-redirect
```

That host is allowed by default. Existing Claude.ai callbacks continue to work.

## Gemini Admin Console values

Open **Gemini Admin Console → Library → Connectors → Add MCP Server**.

Use the public HTTPS origin of the target Cloud Run service. For the Meta OS pilot, that is the `meta-mcp-prod` URL (custom domain or `*.run.app`).

| Field | Value |
| --- | --- |
| Name | `Meta OS` (pilot). Later: `JOM Agency OS`, `BrioStack`. |
| Server URL | `https://<server-host>/mcp` |
| Authentication | OAuth 2.0 |
| Client ID | Value of `OAUTH_CLIENT_ID` |
| Client secret | Value of `OAUTH_CLIENT_SECRET` |
| Authorization URL | `https://<server-host>/authorize` |
| Authorization URL Parameters | `&access_type=offline&prompt=consent` |
| Token URL | `https://<server-host>/token` |
| Scopes | `offline_access` |
| Enable PKCE Support | Optional. Leave unchecked unless you want Gemini to send PKCE in addition to the client secret. |
| Use HTTP Basic Authentication | Optional. Checked sends `client_secret_basic`; unchecked sends `client_secret_post`. Both are supported. |

Authorization URL and Token URL must use `https://` with no query string or fragment. Gemini appends `response_type`, `client_id`, `redirect_uri`, `state`, and `scope`.

Click **Verify**, complete the MCP API key form, and wait for **Verified** before **Create**. Verification fails unless `/token` returns a refresh token.

## Discovery and auth behavior

Public (no Bearer token required):

- `GET /.well-known/oauth-authorization-server`
- `GET /.well-known/oauth-protected-resource`
- `GET|POST /authorize`
- `POST /token`

Protected:

- `/mcp` continues to accept `Authorization: Bearer <MCP_API_KEY>` exactly as before.

`/token` supports:

- `grant_type=authorization_code`
- `grant_type=refresh_token`
- `client_secret_basic` and `client_secret_post`
- PKCE `S256` for Claude.ai and other public clients

## Rollback

This change touches auth middleware. If a revision fails after deploy, route 100% of Cloud Run traffic back to the prior revision. For the Meta OS pilot:

```bash
gcloud run services update-traffic meta-mcp-prod \
  --region=us-central1 \
  --to-revisions=meta-mcp-prod-00022-zuy=100
```

Confirm the previous revision name with `gcloud run revisions list --service=meta-mcp-prod --region=us-central1` before rolling back a later service.
