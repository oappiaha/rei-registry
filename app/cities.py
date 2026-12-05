"""Offline GeoNames city lookup. Never sends profile text to another service."""

import re
import sqlite3
import unicodedata
from contextlib import closing
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).parent / "data" / "cities.sqlite"


def normalize(value):
    text = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        "".join(c if c.isalnum() else " " for c in text if not unicodedata.combining(c)).split()
    )


def connect():
    connection = sqlite3.connect(f"file:{DATA}?mode=ro&immutable=1", uri=True, timeout=1)
    connection.row_factory = sqlite3.Row
    return connection


@lru_cache(maxsize=1024)
def location(key):
    if not key or not re.fullmatch(r"gn:[0-9]{1,12}", key):
        return None
    with closing(connect()) as db:
        row = db.execute(
            "SELECT label, lon, lat FROM cities WHERE id=?", (int(key[3:]),)
        ).fetchone()
    return tuple(row) if row else None


def candidates(value, prefix=False):
    """Bounded index reads; comma-separated region/country disambiguates names."""
    if not isinstance(value, str) or len(value) > 100 or not value.isprintable():
        return []
    parts = [normalize(part) for part in value.split(",")]
    query, qualifiers = parts[0], [part for part in parts[1:] if part]
    if len(query) < 2 or (prefix and query.isascii() and len(query) < 3):
        # Two Latin letters can match tens of thousands of transliterations.
        # Still allow exact short names and two-character non-Latin city names.
        return []
    condition = "n.name >= ? AND n.name < ?" if prefix else "n.name = ?"
    params = (query, query + "\U0010ffff") if prefix else (query,)
    with closing(connect()) as db:
        rows = db.execute(
            f"SELECT DISTINCT c.* FROM cities c JOIN names n ON n.city_id=c.id WHERE {condition} "
            "ORDER BY c.population DESC, c.id LIMIT 1000",
            params,
        ).fetchall()
    return [dict(row) for row in rows if all(q in row["qualifiers"].split("|") for q in qualifiers)]


def resolve(value):
    # Multiple exact names require a user's region/country choice, not a popularity guess.
    if isinstance(value, str) and "," in value and len(value) <= 100:
        with closing(connect()) as db:
            exact = db.execute(
                "SELECT id FROM cities WHERE label=? LIMIT 2", (value.strip(),)
            ).fetchall()
        if len(exact) == 1:
            return "gn:" + str(exact[0]["id"])
    rows = candidates(value)
    query = normalize((value or "").split(",")[0])
    primary = [row for row in rows if normalize(row["name"]) == query]
    rows = primary or rows
    return "gn:" + str(rows[0]["id"]) if len(rows) == 1 else None


def suggestions(value):
    exact = candidates(value)
    rows = exact + candidates(value, prefix=True)
    seen, result = set(), []
    for row in rows:
        if row["id"] not in seen and resolve(row["label"]) == "gn:" + str(row["id"]):
            seen.add(row["id"])
            result.append({"label": row["label"]})
        if len(result) == 8:
            break
    return result
