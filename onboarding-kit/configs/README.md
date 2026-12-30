# Client configs for the OnChain prepare-only MCP server

OnChain is testnet only (Base Sepolia). It pays in MockUSDC, a mock token with no value. The server never signs, never sends, and never holds a key. Your own wallet signs. Not audited.

Replace `/path/to/onchain-agents` with the checkout path. Each file starts the server over stdio in Base Sepolia mode.

| Client | File | Where it goes |
|---|---|---|
| Claude Desktop | claude-desktop.claude_desktop_config.json | claude_desktop_config.json |
| Claude Code | claude-code.mcp.json | .mcp.json in the project folder |
| Cursor | cursor.mcp.json | .cursor/mcp.json |
| VS Code | vscode.mcp.json | .vscode/mcp.json |
| VS Code | vscode.dot-mcp.json | .mcp.json in the workspace root |
| Codex | codex.config.toml | ~/.codex/config.toml |
