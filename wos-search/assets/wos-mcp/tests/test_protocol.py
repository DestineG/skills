import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def test_stdio_discovery_validation_and_unavailable_browser():
    env = {**os.environ, "WOS_CHROME_COMMAND": "wos-test-nonexistent-executable"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "wos_mcp"], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert len(tools.tools) == 5
        capability = await session.call_tool("wos_search_capabilities", {})
        assert not capability.isError
        invalid = await session.call_tool("wos_search", {"request": {"query": "TS=x", "oops": 1}})
        assert invalid.isError
        unavailable = await session.call_tool("wos_session_status", {})
        data = unavailable.structuredContent or json.loads(unavailable.content[0].text)
        assert data["error"]["code"] == "chrome_unavailable"
