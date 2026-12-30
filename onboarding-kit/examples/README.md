# Framework examples

OnChain is testnet only (Base Sepolia) and pays in MockUSDC, a mock token with no value. The MCP server never signs, never sends, and never holds a key. Not audited.

The examples in the reviewed bundle used a local practice chain. For Base Sepolia, start the server with `ONCHAIN_MCP_NETWORK=base-sepolia` and call tools over stdio or streamable HTTP. See [../TESTNET-START.md](../TESTNET-START.md).

A short Python sketch using the official MCP SDK:

```python
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    params = StdioServerParameters(
        command="python3",
        args=["-m", "onchain_mcp.server"],
        cwd="/path/to/onchain-agents/mcp-server",
        env={"ONCHAIN_MCP_NETWORK": "base-sepolia"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print(await session.call_tool("list_templates", {}))

asyncio.run(main())
```
