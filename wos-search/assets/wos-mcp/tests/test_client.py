import copy
import json
from pathlib import Path

import pytest

from wos_mcp.client import WosClient
from wos_mcp.config import Settings
from wos_mcp.errors import WosError
from wos_mcp.models import RefineFilter, SearchRequest


class Bridge:
    def __init__(self):
        self.calls = []
        self.response = json.loads((Path(__file__).parent / "fixtures/search.json").read_text())

    async def page(self):
        return 15

    async def request(self, endpoint, body, expected_page=None):
        self.calls.append((endpoint, body, expected_page))
        return 15, copy.deepcopy(self.response)


async def test_refined_pagination_keeps_native_qid():
    bridge = Bridge()
    client = WosClient(bridge, Settings(min_interval_seconds=0))
    parent = await client.search(SearchRequest(query="TS=(remote sensing)"))
    refined = await client.refine(
        parent["search_id"], [RefineFilter(index="DT", values=["ARTICLE"])], None, 20, []
    )
    assert parent["search_id"] != refined["search_id"]
    await client.page(refined["search_id"], 2, 20, "times-cited-descending", [])
    endpoint, body, page = bridge.calls[-1]
    assert endpoint == "runQueryGetRecordsStream"
    assert body["qid"] == "fixture-query"
    assert body["retrieve"]["first"] == 21
    assert page == 15


async def test_cache_refresh_and_copy_isolation():
    bridge = Bridge()
    client = WosClient(bridge, Settings(min_interval_seconds=0))
    req = SearchRequest(query="TS=(remote sensing)")
    first = await client.search(req)
    first["records"].clear()
    second = await client.search(req)
    assert second["cached"] and len(second["records"]) == 1 and len(bridge.calls) == 1
    await client.search(req, refresh=True)
    assert len(bridge.calls) == 2


async def test_missing_context_never_replays_query():
    bridge = Bridge()
    client = WosClient(bridge, Settings(min_interval_seconds=0))
    with pytest.raises(WosError) as exc:
        await client.page("unknown", 1, 20, None, [])
    assert exc.value.code == "search_expired" and bridge.calls == []


async def test_native_exclusion_payload():
    bridge = Bridge()
    client = WosClient(bridge, Settings(min_interval_seconds=0))
    first = await client.search(SearchRequest(query="TS=(remote sensing)"))
    await client.refine(
        first["search_id"],
        [RefineFilter(index="DT", values=["ARTICLE"], exclude=True)],
        None,
        20,
        [],
    )
    assert bridge.calls[-1][1]["refines"] == [
        {"index": "DT", "value": ["ARTICLE"], "exclude": True}
    ]
