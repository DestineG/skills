"""Test the bundled MCP, optionally one live search using the user's Chrome session."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _bundle_root():
    here = Path(__file__).resolve()
    for candidate in (here.parents[3], here.parents[1]):
        if (candidate / "assets" / "wos-mcp").is_dir():
            return candidate
    return here.parents[1]


async def run(live=False, query="DO=(10.1109/TGRS.2023.3250471)"):
    bundle = _bundle_root()
    venv_py = bundle / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if venv_py.is_file():
        params = StdioServerParameters(command=str(venv_py), args=["-B", "-m", "wos_mcp"])
    else:
        connector = bundle / "assets" / "wos-mcp"
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("uv or built bundle .venv is required")
        params = StdioServerParameters(command=uv, args=["--directory", str(connector), "run", "wos-mcp"])
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        names = sorted(tool.name for tool in (await session.list_tools()).tools)
        expected = {"wos_search_capabilities", "wos_session_status", "wos_search", "wos_get_search_page", "wos_refine_search"}
        if set(names) != expected:
            raise ValueError("Unexpected MCP tool catalogue")
        print(json.dumps(dict(protocol="ok", tools=names), ensure_ascii=False), flush=True)

        async def call(name, args):
            result = await session.call_tool(name, args)
            data = result.structuredContent
            if data is None:
                data = json.loads(next(c.text for c in result.content if c.type == "text"))
            if result.isError or data.get("status") == "error":
                print(json.dumps(dict(stage=name, result=data), ensure_ascii=False), flush=True)
                return None
            return data

        caps = await call("wos_search_capabilities", {})
        if caps is None:
            return 1
        print("Capabilities available; no browser opened by protocol-only test.", flush=True)
        if not live:
            return 0
        status = await call("wos_session_status", {})
        if status is None:
            return 1
        print(json.dumps(dict(session_status=status.get("status")), ensure_ascii=False), flush=True)
        result = await call("wos_search", dict(request={"query": query, "page_size": 2}, refresh=True))
        if result is None:
            return 1
        print(
            json.dumps(
                dict(
                    live="ok",
                    query=query,
                    total=result.get("total"),
                    records=[{k: r.get(k) for k in ("title", "doi", "wos_id")} for r in result.get("records", [])[:2]],
                ),
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true")
    p.add_argument("--query", default="DO=(10.1109/TGRS.2023.3250471)")
    a = p.parse_args()
    raise SystemExit(asyncio.run(run(a.live, a.query)))
