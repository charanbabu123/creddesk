"""`uv run python -m app.mcp_server` starts the stdio MCP server."""

from app.mcp_server.server import main

raise SystemExit(main())
