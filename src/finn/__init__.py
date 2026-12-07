"""W13 Operator Tools (design.md v2.0 5.3 W13; Blueprints/docs/workstation/operator-tools.md): the program `finn`.

The only way the Operator reaches the Server and the personal Registrar. Standard library only (the MCP server imports httpx and mcp
lazily, like `analysts mcp`). It holds no politics, decides nothing and never places an order (WR7).
"""
