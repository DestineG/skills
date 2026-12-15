import html
import re

from .errors import WosError, api_error


def plain(value: str | None) -> str | None:
    if value is None:
        return None
    return html.unescape(re.sub(r"<[^>]*>", "", value)).strip()


def localized(value: dict | None):
    if not value:
        return None
    return value.get("en") or next(iter(value.values()), None)


def title(record: dict, key: str) -> str | None:
    items = localized(record.get("titles", {}).get(key))
    return plain(items[0].get("title")) if items else None


def normalize_record(record: dict, origin: str) -> dict:
    authors = localized(record.get("names", {}).get("author")) or []
    abstract = localized(record.get("abstract", {}).get("basic")) or {}
    pub = record.get("pub_info") or {}
    uid = record.get("colluid") or record.get("ut")
    collection = str(record.get("coll") or "WOSCC").lower()
    if collection == "wos":
        collection = "woscc"
    if not re.fullmatch(r"[a-z0-9_-]+", collection):
        collection = "woscc"
    return {
        "wos_id": uid,
        "title": title(record, "item"),
        "doi": record.get("doi"),
        "authors": [
            {
                "name": a.get("wos_standard"),
                "first_name": a.get("first_name"),
                "last_name": a.get("last_name"),
            }
            for a in authors
            if a
        ],
        "journal": title(record, "source"),
        "year": pub.get("pubyear"),
        "publication": {
            k: pub.get(k)
            for k in (
                "pubdate",
                "coverdate",
                "vol",
                "issue",
                "page_no",
                "page_count",
                "early_access",
            )
        },
        "abstract": plain(abstract.get("abstract")),
        "document_types": record.get("doctypes"),
        "open_access": record.get("oa"),
        "citations": (record.get("citation_related") or {}).get("counts"),
        "reference_count": record.get("ref_count"),
        "url": f"{origin}/wos/{collection}/full-record/{uid}" if uid else None,
    }


def normalize_response(response: dict, *, total_fallback: int | None = None) -> dict:
    transport = response.get("transportError")
    if transport:
        messages = {
            "no_session": "No SID observed. Run a manual WoS search in Chrome first.",
            "wrong_page": "The target page is no longer a supported WoS page.",
            "timeout": "WoS API request timed out; no automatic retry was made.",
        }
        raise WosError(transport, messages.get(transport, "WoS API transport failed."))
    status = response.get("httpStatus")
    if status == 429:
        raise WosError("rate_limited", "WoS rate limit reached. Pause before trying again.")
    events = response.get("events")
    if not isinstance(events, list):
        raise WosError("invalid_response", "WoS did not return an event list.")
    for event in events:
        if event.get("key", "").lower() in ("error", "errors"):
            raise api_error(event.get("payload"))
    if status != 200:
        raise WosError("http_error", f"WoS API returned HTTP {status}.")
    info = {}
    records, analyze = {}, {}
    for event in events:
        key, payload = event.get("key"), event.get("payload")
        if key == "searchInfo" and isinstance(payload, dict):
            info.update(payload)
        elif key == "records" and isinstance(payload, dict):
            records.update(payload)
        elif key == "analyze" and isinstance(payload, dict):
            analyze.update(payload)
    total = info.get("RecordsFound", total_fallback)
    if total is None or not isinstance(total, int) or total < 0:
        raise WosError("incomplete_response", "WoS did not return a valid result count.")
    facets = []
    for name, facet in analyze.items():
        if not isinstance(facet, dict):
            continue
        index = facet.get("Name", name.split(".")[0])
        values = []
        for item in facet.get("Values", []):
            token = str(item.get("Key", ""))
            value = token.removeprefix(index + ".")
            values.append({"value": value, "count": item.get("Value"), "native_key": token})
        facets.append({"index": index, "values": values})
    return {
        "status": "ok",
        "query_id": info.get("QueryID"),
        "total": total,
        "records_available": info.get("RecordsAvailable"),
        "records": [normalize_record(r, response["origin"]) for r in records.values()],
        "facets": facets,
        "elapsed_seconds": response.get("elapsedSeconds"),
    }
