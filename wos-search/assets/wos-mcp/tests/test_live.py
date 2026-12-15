"""Run explicitly: $env:WOS_RUN_LIVE='1'; uv run pytest -q -s tests/test_live.py.

Uses the real MCP stdio protocol; no user profile data or credentials are stored.
"""

import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("WOS_RUN_LIVE") != "1",
        reason="requires explicit WOS_RUN_LIVE=1",
    ),
]


async def test_end_to_end_native_search_refine_paging():
    env = dict(os.environ)
    env["WOS_MIN_INTERVAL_SECONDS"] = "1.1"
    params = StdioServerParameters(command=sys.executable, args=["-m", "wos_mcp"], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        names = {t.name for t in (await session.list_tools()).tools}
        assert names == {
            "wos_search_capabilities",
            "wos_session_status",
            "wos_search",
            "wos_get_search_page",
            "wos_refine_search",
        }

        async def call(name, args):
            result = await session.call_tool(name, args)
            assert not result.isError, result
            data = result.structuredContent
            if data is None:
                data = json.loads(next(c.text for c in result.content if c.type == "text"))
            assert data.get("status") != "error", data
            return data

        status = await call("wos_session_status", {})
        assert status["status"] == "session_detected"
        doi = "10.1109/TGRS.2023.3250471"
        first = await call(
            "wos_search",
            {"request": {"rows": [{"field": "DO", "text": doi}], "page_size": 2}, "refresh": True},
        )
        assert first["total"] == 1
        assert first["records"][0]["wos_id"] == "WOS:000961107300016"
        assert first["records"][0]["doi"].lower() == doi.lower()
        native = await call(
            "wos_search",
            {"request": {"query": f"DO=({doi}) AND PY=(2023)", "page_size": 2}, "refresh": True},
        )
        assert native["total"] == first["total"]
        assert native["records"][0]["wos_id"] == first["records"][0]["wos_id"]
        refined = await call(
            "wos_refine_search",
            {"search_id": native["search_id"], "filters": [{"index": "DT", "values": ["ARTICLE"]}]},
        )
        assert refined["total"] == 1
        page = await call(
            "wos_get_search_page",
            {"search_id": refined["search_id"], "sort": "times-cited-descending", "page_size": 1},
        )
        assert page["records"][0]["wos_id"] == first["records"][0]["wos_id"]
        excluded = await call(
            "wos_refine_search",
            {
                "search_id": native["search_id"],
                "filters": [{"index": "DT", "values": ["ARTICLE"], "exclude": True}],
            },
        )
        assert excluded["total"] == 0 and excluded["records"] == []
        topic = await call(
            "wos_search",
            {
                "request": {
                    "rows": [
                        {"field": "TS", "text": "remote sensing"},
                        {"field": "TI", "text": "vision OR language", "boolean": "AND"},
                    ],
                    "year_start": 2023,
                    "year_end": 2025,
                    "editions": ["WOS.SCI"],
                    "exact_search": True,
                    "sort": "times-cited-descending",
                    "page_size": 2,
                },
                "refresh": True,
            },
        )
        assert topic["total"] > 4, topic
        page2 = await call(
            "wos_get_search_page", {"search_id": topic["search_id"], "page": 2, "page_size": 2}
        )
        ids1 = {r["wos_id"] for r in topic["records"]}
        ids2 = {r["wos_id"] for r in page2["records"]}
        assert len(ids1) == len(ids2) == 2 and ids1.isdisjoint(ids2)
        assert page2["total"] == topic["total"]
        citations = [r["citations"]["WOSCC"] for r in topic["records"] + page2["records"]]
        assert citations == sorted(citations, reverse=True)
        assert all(2023 <= int(r["year"]) <= 2025 for r in topic["records"] + page2["records"])
        direct = await call(
            "wos_search",
            {
                "request": {
                    "query": "(TS=(remote sensing) AND TI=(vision OR language)) AND PY=(2023-2025)",
                    "editions": ["WOS.SCI"],
                    "exact_search": True,
                    "sort": "times-cited-descending",
                    "page_size": 2,
                },
                "refresh": True,
            },
        )
        assert direct["total"] == topic["total"]
        assert [r["wos_id"] for r in direct["records"]] == [r["wos_id"] for r in topic["records"]]
        fielded = await call(
            "wos_search",
            {
                "request": {
                    "rows": [
                        {"field": "TS", "text": "remote sensing"},
                        {"field": "TI", "text": "vision OR language", "boolean": "AND"},
                        {"field": "PY", "text": "2023-2025", "boolean": "AND"},
                    ],
                    "editions": ["WOS.SCI"],
                    "exact_search": True,
                    "sort": "times-cited-descending",
                    "page_size": 2,
                },
                "refresh": True,
            },
        )
        assert fielded["total"] == topic["total"]
        assert [r["wos_id"] for r in fielded["records"]] == [r["wos_id"] for r in topic["records"]]
        within = await call(
            "wos_refine_search",
            {
                "search_id": first["search_id"],
                "filters": [{"index": "ALL", "values": ["grounding"]}],
            },
        )
        assert within["total"] == 1
        print(
            json.dumps(
                {
                    "doi": doi,
                    "total": first["total"],
                    "elapsed_seconds": first["elapsed_seconds"],
                    "tools": sorted(names),
                    "topic_total": topic["total"],
                    "page1_ids": sorted(ids1),
                    "page2_ids": sorted(ids2),
                    "checks": [
                        "DOI",
                        "advanced/PY",
                        "refine",
                        "exclude",
                        "sort/get-records",
                        "multi-field",
                        "SCI",
                        "exact",
                        "real-page-2",
                    ],
                }
            )
        )
