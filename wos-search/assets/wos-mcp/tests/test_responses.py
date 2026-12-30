import json
from pathlib import Path

import pytest

from wos_mcp.browser import parse_evaluation, wos_url
from wos_mcp.errors import WosError
from wos_mcp.responses import normalize_response


@pytest.fixture
def response():
    return json.loads((Path(__file__).parent / "fixtures/search.json").read_text())


def test_normalizes_real_shapes_and_preserves_missing_values(response):
    result = normalize_response(response)
    assert result["total"] == 1
    assert result["records"][0]["abstract"] == "A public bibliographic fixture & example."
    assert result["records"][0]["citations"]["WOSCC"] == 202
    assert result["records"][0]["open_access"] is None
    assert result["facets"][0]["values"][0]["value"] == "ARTICLE"
    assert result["records"][0]["url"].endswith("/wos/woscc/full-record/WOS:000961107300016")


def test_http_200_verification_error_is_not_empty_success(response):
    response["events"] = [{"key": "error", "payload": ["Server.passiveVerificationRequired"]}]
    with pytest.raises(WosError, match="manual verification") as exc:
        normalize_response(response)
    assert exc.value.code == "verification_required"


def test_missing_count_is_not_zero_results(response):
    response["events"] = []
    with pytest.raises(WosError) as exc:
        normalize_response(response)
    assert exc.value.code == "incomplete_response"


def test_get_records_can_use_parent_total(response):
    response["events"] = [e for e in response["events"] if e["key"] != "searchInfo"]
    assert normalize_response(response, total_fallback=1)["total"] == 1


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://webofscience.clarivate.cn/wos/woscc/summary/123", True),
        ("https://www.webofscience.com/wos/", True),
        ("https://www.webofscience.com.evil.test/", False),
        ("https://www.webofscience.com" + "@evil.test/", False),
        ("http://www.webofscience.com/", False),
    ],
)
def test_browser_request_origin_allowlist(url, expected):
    assert wos_url(url) == expected


def test_chrome_json_wrapper():
    assert parse_evaluation('Script ran:\n```json\n{"status":"ok"}\n```') == {"status": "ok"}
