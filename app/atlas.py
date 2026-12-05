"""City-only sharing of actual claimed units. Offline city centres; no public identity."""

import re

from sqlalchemy import select

from app import cities
from app.models import Colorway, Ownership, Person, Vessel

# Hand-curated city centres: (display label, longitude, latitude). Exact profile city
# labels may initialize a preference; never use addresses or guessed coordinates.
CITIES = {
    "new-york": ("New York City", -74.0060, 40.7128),
    "brooklyn": ("Brooklyn", -73.9442, 40.6782),
    "manhattan": ("Manhattan", -73.9712, 40.7831),
    "queens": ("Queens", -73.7949, 40.7282),
    "bronx": ("The Bronx", -73.8648, 40.8448),
    "staten-island": ("Staten Island", -74.1502, 40.5795),
    "los-angeles": ("Los Angeles", -118.2437, 34.0522),
    "paris": ("Paris", 2.3522, 48.8566),
    "london": ("London", -0.1276, 51.5072),
    "accra": ("Accra", -0.1870, 5.6037),
    "lagos": ("Lagos", 3.3792, 6.5244),
    "tokyo": ("Tokyo", 139.6917, 35.6895),
    "seoul": ("Seoul", 126.9780, 37.5665),
    "sydney": ("Sydney", 151.2093, -33.8688),
    "toronto": ("Toronto", -79.3832, 43.6532),
    "mexico-city": ("Mexico City", -99.1332, 19.4326),
    "sao-paulo": ("São Paulo", -46.6333, -23.5505),
    "berlin": ("Berlin", 13.4050, 52.5200),
    "chicago": ("Chicago", -87.6298, 41.8781),
}


# Preserve existing anchors when a user chooses a qualified worldwide suggestion.
GEONAMES_CURATED = {
    5128581: "new-york",
    5110302: "brooklyn",
    5125771: "manhattan",
    5133273: "queens",
    5110266: "bronx",
    5139568: "staten-island",
    5368361: "los-angeles",
    2988507: "paris",
    2643743: "london",
    2306104: "accra",
    2332459: "lagos",
    1850147: "tokyo",
    1835848: "seoul",
    2147714: "sydney",
    6167865: "toronto",
    3530597: "mexico-city",
    3448439: "sao-paulo",
    2950159: "berlin",
    4887398: "chicago",
}

# Deliberately narrow. "NY", neighbourhoods and addresses remain unlocated.
CITY_ALIASES = {
    "nyc": "new-york",
    "new york": "new-york",
    "new york ny": "new-york",
    "brooklyn ny": "brooklyn",
    "bk": "brooklyn",
    "queens ny": "queens",
    "bronx": "bronx",
    "manhattan ny": "manhattan",
    "los angeles ca": "los-angeles",
    "la": "los-angeles",
}


def city_key(value):
    """Curated anchors, then exact unambiguous worldwide names; never fuzzy guesses."""
    normalized = re.sub(r"[\s,-]+", " ", (value or "").strip().casefold())
    for key, (label, _, _) in CITIES.items():
        if normalized in {key.replace("-", " "), label.casefold()}:
            return key
    if normalized in CITY_ALIASES:
        return CITY_ALIASES[normalized]
    key = cities.resolve(value or "")
    return GEONAMES_CURATED.get(int(key[3:]), key) if key else None


def city_location(key):
    return CITIES.get(key) or cities.location(key)


def city_suggestions(value):
    result = []
    normalized = cities.normalize(value)
    if len(normalized) < 2:
        return result
    for key, (label, _, _) in CITIES.items():
        if cities.normalize(label).startswith(normalized) or key == CITY_ALIASES.get(normalized):
            result.append({"label": label})
    return (result + cities.suggestions(value))[:8]


def initialize_sharing(person):
    """Application default for NEW profiles only. Never reset a saved preference."""
    person.atlas_visible = True
    person.atlas_city = city_key(person.city)


def public_markers(db):
    rows = db.execute(
        select(Vessel, Person.atlas_city)
        .join(Colorway, Colorway.id == Vessel.colorway_id)
        .join(Ownership, Ownership.vessel_id == Vessel.id)
        .join(Person, Person.id == Ownership.person_id)
        .where(
            Person.atlas_visible.is_(True),
            Person.erased_at.is_(None),
            Person.email_proven_at.is_not(None),
            Vessel.state == "claimed",
            # Rehearsal purchases remain claimable but are never public map records.
            Vessel.season != "Rehearsal",
            ~Colorway.slug.startswith("payment-rehearsal-"),
        )
        .order_by(Person.atlas_city, Vessel.id)
    )
    # Owner-requested presentation markers; never create people, units or ownership.
    markers = [
        {
            "city": "Los Angeles",
            "lon": -118.2437,
            "lat": 34.0522,
            "name": "Avocado",
            "style": "Bellypack",
            "photo": "/static/aw26/image-01.png",
            "color": "#78864b",
        },
        {
            "city": "Paris",
            "lon": 2.3522,
            "lat": 48.8566,
            "name": "Clementine",
            "style": "Arched Duffle",
            "photo": "/static/aw26/image-06.png",
            "color": "#d48435",
        },
    ]
    for vessel, key in rows:
        location = city_location(key)
        if not location:
            continue
        city, lon, lat = location
        color = vessel.colorway
        markers.append(
            {
                "city": city,
                "lon": lon,
                "lat": lat,
                "name": color.name,
                "style": color.style.name,
                "photo": color.photo_path,
                "color": color.hex,
            }
        )
    return markers
