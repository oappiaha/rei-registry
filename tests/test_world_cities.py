"""Real offline geography, qualified selection, and profile/claim isolation."""

import pytest
from test_atlas import save, token

from app.atlas import CITIES, city_key, city_location, public_markers
from app.cities import candidates, suggestions
from app.models import Person

pytest_plugins = ["test_atlas"]


@pytest.mark.parametrize(
    "query, expected, lon, lat",
    [
        ("Kumasi, Ghana", "Kumasi, Ashanti, Ghana", -1.62, 6.69),
        ("京都市", "Kyoto, Japan", 135.75, 35.02),
        ("İstanbul", "Istanbul, Turkey", 28.95, 41.01),
        ("Saint-Louis, Sénégal", "Saint-Louis, Senegal", -16.49, 16.02),
        ("Paris, Texas", "Paris, Texas, United States", -95.56, 33.66),
        ("Springfield, Illinois, US", "Springfield, Illinois, United States", -89.64, 39.8),
    ],
)
def test_offline_lookup(query, expected, lon, lat):
    label, actual_lon, actual_lat = city_location(city_key(query))
    assert label == expected
    assert abs(actual_lon - lon) < 0.02 and abs(actual_lat - lat) < 0.02


@pytest.mark.parametrize(
    "query",
    [
        "Springfield",
        "Jamaica",
        "Not A Real City",
        "352 Troutman St, Brooklyn, NY 11237",
        "gn:2298890",
        "' OR 1=1 --",
    ],
)
def test_no_ambiguous_or_untrusted_coordinates(query):
    assert city_key(query) is None


def test_curated_anchor_does_not_split_when_qualified():
    for query, key in [
        ("Brooklyn, NY, US", "brooklyn"),
        ("Paris, France", "paris"),
        ("Tokyo, Japan", "tokyo"),
        ("Manhattan, New York, US", "manhattan"),
    ]:
        assert city_key(query) == key
        assert city_location(key) == CITIES[key]


@pytest.mark.parametrize("route", ["/you/profile", "/you/atlas"])
def test_selected_world_city_public_readback_and_optout(atlas, route):
    client, factory, ids, _, _ = atlas
    response = client.get("/cities", params={"q": "Kum"})
    assert response.status_code == 200
    label = "Kumasi, Ashanti, Ghana"
    assert {"label": label} in response.json()["cities"]
    assert len(response.json()["cities"]) <= 8
    result = client.post(
        route, data={"csrf": token(client), "city": label, "visible": "yes"}, follow_redirects=False
    )
    assert result.status_code == 303
    with factory() as db:
        p = db.get(Person, ids[0])
        assert p.atlas_city == "gn:2298890" and p.city == label
        assert not p.room_emails
        assert len(public_markers(db)) == 4
        for m in public_markers(db)[2:]:
            assert m["city"] == label
            assert abs(m["lon"] + 1.62443) < 0.001 and abs(m["lat"] - 6.68848) < 0.001
    html = client.get("/you").text
    assert 'value="Kumasi, Ashanti, Ghana"' in html
    assert "City saved. Not on the map yet." not in html
    assert save(client, city=label, visible="no").status_code == 303
    with factory() as db:
        assert len(public_markers(db)) == 2
    assert save(client, city="Springfield").status_code == 303
    with factory() as db:
        assert db.get(Person, ids[0]).atlas_city is None
        assert len(public_markers(db)) == 2


def test_public_lookup_has_no_account_data_and_bounded_input(atlas):
    client, _, _, _, _ = atlas
    client.cookies.clear()
    assert client.get("/cities", params={"q": "x" * 101}).status_code == 422
    assert client.get("/cities", params={"q": "a\ncity"}).status_code == 422
    assert client.get("/cities", params={"q": ""}).json() == {"cities": []}
    response = client.get("/cities", params={"q": "Springfield"})
    assert len(response.json()["cities"]) == 8
    assert all(set(row) == {"label"} for row in response.json()["cities"])
    assert "Private" not in response.text and "example.com" not in response.text


def test_source_contains_worldwide_places_and_limits_results():
    for place in ["Nairobi", "Lima", "Auckland", "Oslo", "Kumasi", "Vancouver", "Mumbai"]:
        assert candidates(place)
    assert len(suggestions("sa")) <= 8
    assert city_location("gn:999999999999") is None
    assert city_location("../../etc/passwd") is None


def test_suggestions_disambiguate_same_region_and_roundtrip():
    rows = suggestions("Sungai Raya")
    assert len(rows) >= 3
    assert all(city_key(row["label"]) for row in rows)
    assert len({city_key(row["label"]) for row in rows}) == len(rows)
    assert any("Kabupaten Bengkayang" in row["label"] for row in rows)


def test_short_prefix_does_not_scan_large_alias_ranges():
    assert candidates("sa", prefix=True) == []
    assert candidates("上海", prefix=True)
