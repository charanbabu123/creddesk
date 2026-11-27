# CredDesk MCP server

CredDesk exposes its **read-only** support tools over the Model Context Protocol (SPEC §12), using
the official MCP Python SDK v2 (`MCPServer`, formerly FastMCP;
https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/migration.md).

Transport: **stdio only** (local by construction). Streamable HTTP is on the cut list and is not
enabled.

## Tools

| tool | what it returns | authorization |
|---|---|---|
| `search_kb(query, k=6)` | approved KB chunks with citations | operator role: external + internal SOPs |
| `explain_status(status)` | plain-language meaning and next steps | none (no personal data) |
| `verify_requester(requester_email, npi?, application_id?, name?)` | verified / unverified / ambiguous | SPEC §14 rules |
| `get_application_status(requester_email, npi?, application_id?, name?)` | applications and per-plan statuses | the requester must verify in the same call |
| `list_missing_items(requester_email, application_id, npi?, name?)` | open missing items (types; descriptions need a strong identity) | as above |
| `get_customer_context(requester_email)` | org, tier, account owner (CRM) | domain lookup only |
| `summarize_queue(since="today")` | tickets, modes, priorities and escalations since `today`, `24h`, `7d` or an ISO time | local operator |
| `draft_reply(ticket_key)` | CredDesk's reply text, mode and citations | **never posts** to JSM |

Every tool is annotated `readOnlyHint: true`. Nothing changes provider records, posts comments or
writes fields. Unverified lookups return `not_verified` whether or not the practitioner exists.
Every call is audited in `metric_events` (`mcp_tool_call`: tool name and outcome only, never the
arguments). All data is synthetic.

## Claude Code

The repository's `.mcp.json` registers the server; open Claude Code in the repo folder, approve the
`creddesk` server, then ask for example: "use creddesk to summarize today's escalations".

## Claude Desktop

Add to `claude_desktop_config.json` (use the absolute path of your checkout):

```json
{
  "mcpServers": {
    "creddesk": {
      "command": "uv",
      "args": ["--directory", "C:/path/to/creddesk", "run", "python", "-m", "app.mcp_server"]
    }
  }
}
```

The server reads `.env` from the repository like every other CredDesk entry point and needs the
local Postgres (`docker compose up -d`). It never prints secrets or the gateway hostname; logs go to
stderr because stdout carries the protocol.
