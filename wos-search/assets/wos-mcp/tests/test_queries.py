import pytest
from pydantic import ValidationError

from wos_mcp.models import QueryRow, SearchRequest


def test_native_advanced_syntax_is_not_rewritten():
    query = 'TS=("remote sensing" NEAR/3 vision*) NOT TI=(medical)'
    body = SearchRequest(query=query, page=3, page_size=10).body()
    assert body["search"]["query"] == [{"rowText": query}]
    assert body["retrieve"]["first"] == 21
    assert body["search"]["options"]["lemmatize"] == "On"


def test_year_constraint_preserves_or_precedence():
    request = SearchRequest(
        rows=[QueryRow(field="TI", text="alpha"), QueryRow(field="TI", text="beta", boolean="OR")],
        year_start=2022,
        year_end=2026,
        exact_search=True,
    )
    assert request.native_rows() == [{"rowText": "(TI=(alpha) OR TI=(beta)) AND PY=(2022-2026)"}]
    assert request.body()["search"]["options"]["lemmatize"] == "Off"


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"query": "x", "rows": [{"field": "TS", "text": "y"}]},
        {"query": "x", "page_size": 51},
        {"query": "x", "year_start": 2024},
        {"query": "x", "year_start": 2024, "year_end": 2022},
        {"query": "x", "database": "ALLDB", "editions": ["WOS.SCI"]},
        {"query": "x", "unknown_setting": True},
        {"rows": [{"field": "TS", "text": "x", "boolean": "NOT"}]},
    ],
)
def test_invalid_settings_are_not_silently_ignored(params):
    with pytest.raises(ValidationError):
        SearchRequest(**params)
