"""Чистый разбор каталога и безопасные ограниченные запросы."""

from dataclasses import replace

import pytest

from leadhunter.config import Settings
from leadhunter.sources.overpass import AreaError, OverpassSource, boundary_query, parse_businesses, resolve_area, search_query
from leadhunter.utils.http import DownloadError

CHECKED = "2026-10-18T10:00:00+00:00"


@pytest.fixture
def osm_payload() -> dict:
    return {"elements": [
        {"type": "node", "id": 1, "lat": 43.24, "lon": 76.91, "tags": {
            "shop": "beauty", "name": "Салон", "contact:website": "salon.example.org",
            "contact:phone": "+7 (727) 123-45-67", "contact:email": "hello@example.org",
            "addr:street": "Абая", "addr:housenumber": "10", "contact:telegram": "https://t.me/salon",
            "operator:phone": "+70000000000", "note": "unneeded private detail",
        }},
        {"type": "way", "id": 1, "center": {"lat": 43.25, "lon": 76.92}, "tags": {
            "shop": "hairdresser", "name:ru": "Парикмахерская", "website": "salon.example.org",
            "phone": "+7 (727) 123-45-67", "addr:full": "Алматы, Абая, 12",
        }},
        {"type": "relation", "id": 1, "center": {"lat": 43.26, "lon": 76.93}, "tags": {"shop": "beauty"}},
    ]}


def test_all_osm_types_original_contacts_and_missing_name(osm_payload: dict) -> None:
    result = parse_businesses(osm_payload, "Алматы", "beauty", 100, CHECKED)
    assert (result.found, result.errors, result.skipped, result.truncated) == (3, 0, 0, False)
    node, way, relation = result.businesses
    assert [b.osm_type for b in result.businesses] == ["node", "way", "relation"]
    assert node.phone == "+7 (727) 123-45-67"
    assert node.website == "salon.example.org"
    assert node.address == "Абая, 10"
    assert node.source_url == "https://www.openstreetmap.org/node/1"
    assert node.checked_at == CHECKED
    assert "operator:phone" not in node.tags and "note" not in node.tags
    assert "https://t.me/salon" in node.social_links
    assert way.latitude == 43.25
    assert way.address == "Алматы, Абая, 12"
    assert relation.name is None


@pytest.mark.parametrize("coords", [{}, {"lat": 200, "lon": 76}, {"lat": True, "lon": 76}, {"lat": float("nan"), "lon": 76}, {"lat": "43", "lon": "76"}])
def test_bad_coordinates_are_unknown(coords: dict) -> None:
    payload = {"elements": [{"type": "way", "id": 20, "center": coords, "tags": {"shop": "beauty"}}]}
    result = parse_businesses(payload, "Алматы", "beauty", 100, CHECKED)
    assert len(result.businesses) == 1
    assert result.businesses[0].latitude is None
    assert result.businesses[0].longitude is None


def test_bad_records_duplicates_and_unrelated_categories(osm_payload: dict) -> None:
    payload = {"elements": [
        *osm_payload["elements"], osm_payload["elements"][0], None,
        {"type": "node", "id": True, "tags": {"shop": "beauty"}},
        {"type": "node", "id": 99, "tags": {"shop": "beauty", "name": []}},
        {"type": "node", "id": 100, "tags": {"shop": "bakery"}},
        {"type": "area", "id": 100, "tags": {}},
    ]}
    result = parse_businesses(payload, "Алматы", "beauty", 100, CHECKED)
    assert (result.found, len(result.businesses), result.skipped, result.errors) == (9, 3, 3, 3)
    assert result.found == len(result.businesses) + result.skipped + result.errors


def test_truncation_and_empty_result(osm_payload: dict) -> None:
    result = parse_businesses(osm_payload, "Алматы", "beauty", 2, CHECKED)
    assert result.truncated and result.found == 2 and len(result.businesses) == 2
    assert parse_businesses({"elements": []}, "Алматы", "beauty", 100, CHECKED).found == 0


@pytest.mark.parametrize("payload", [{}, {"elements": None}, {"elements": [], "remark": "runtime timeout"}])
def test_partial_or_invalid_response_rejected(payload: dict) -> None:
    with pytest.raises(DownloadError):
        parse_businesses(payload, "Алматы", "beauty", 100, CHECKED)


@pytest.mark.parametrize("elements", [[], [{"type": "area", "id": 1}, {"type": "area", "id": 2}], [{"type": "relation", "id": 1}], [None], [{"type": "area", "id": True}]])
def test_area_errors_differ_from_no_businesses(elements: list) -> None:
    with pytest.raises(AreaError):
        resolve_area({"elements": elements})


def test_queries_are_bounded_and_support_all_types() -> None:
    settings = Settings()
    query = search_query("beauty", 30, settings)
    assert 'nwr["shop"~"^(beauty|hairdresser)$"]' in query
    assert "out center 31;" in query
    assert "(area.city)" in query
    assert "[timeout:45]" in query and "[maxsize:67108864]" in query
    assert "42,76,44,78" in boundary_query(settings)
    assert "out tags 2;" in boundary_query(settings)
    for category, limit in [("injection", 10), ("beauty", 0), ("beauty", 501)]:
        with pytest.raises(ValueError):
            search_query(category, limit, settings)


def test_source_single_query_no_website_fetch(monkeypatch: pytest.MonkeyPatch, osm_payload: dict) -> None:
    source = OverpassSource(replace(Settings(), max_retries=0))
    queries = []

    def post(query: str) -> dict:
        queries.append(query)
        return {"elements": [{"type": "area", "id": 3600000001}, *osm_payload["elements"]]}

    monkeypatch.setattr(source.http, "post_json", post)
    try:
        area, result = source.search("Алматы", "beauty", 100)
        assert area == 3600000001 and len(result.businesses) == 3
        assert len(queries) == 1
        assert "map_to_area->.city" in queries[0]
        assert ".city out tags 2;" in queries[0]
        assert "salon.example.org" not in "".join(queries)
        with pytest.raises(ValueError):
            source.search("Астана", "beauty", 100)
    finally:
        source.close()


@pytest.mark.parametrize("elements", [[], [{"type": "node", "id": 1, "tags": {"shop": "beauty"}}]])
def test_source_missing_area_is_error_even_with_http_200(monkeypatch: pytest.MonkeyPatch, elements: list) -> None:
    source = OverpassSource(Settings())
    monkeypatch.setattr(source.http, "post_json", lambda query: {"elements": elements})
    try:
        with pytest.raises(AreaError):
            source.search("Алматы", "beauty", 30)
    finally:
        source.close()


def test_source_empty_businesses_requires_area_in_same_response(monkeypatch: pytest.MonkeyPatch) -> None:
    source = OverpassSource(Settings())
    monkeypatch.setattr(source.http, "post_json", lambda query: {"elements": [{"type": "area", "id": 3600000001}]})
    try:
        area_id, result = source.search("Алматы", "beauty", 30)
        assert area_id == 3600000001 and result.found == 0
    finally:
        source.close()
