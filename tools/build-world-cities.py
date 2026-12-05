"""Build offline city index and compact globe labels from GeoNames cities500 dump.

Usage: python tools/build-world-cities.py SOURCE_DIR
Sources: https://download.geonames.org/export/dump/ (CC BY 4.0).
No network calls; input downloads are explicit, inspectable build artifacts.
"""

import hashlib
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.cities import normalize

root = Path(__file__).resolve().parents[1]
source = Path(sys.argv[1])
country, admin, county = {}, {}, {}
for line in (source / "countryInfo.txt").read_text().splitlines():
    if not line or line.startswith("#"):
        continue
    row = line.split("\t")
    country[row[0]] = (row[4], row[1])
for line in (source / "admin1CodesASCII.txt").read_text().splitlines():
    row = line.split("\t")
    admin[row[0]] = row[1]
for line in (source / "admin2Codes.txt").read_text().splitlines():
    row = line.split("\t")
    county[row[0]] = row[1]
target = root / "app/data/cities.sqlite"
target.parent.mkdir(exist_ok=True)
assert not target.exists(), "Refuse to replace catalog; move previous build aside explicitly."
db = sqlite3.connect(target)
db.executescript("""
PRAGMA journal_mode=OFF;
CREATE TABLE cities (id INTEGER PRIMARY KEY, name TEXT NOT NULL, label TEXT NOT NULL,
 lon REAL NOT NULL, lat REAL NOT NULL, population INTEGER NOT NULL, qualifiers TEXT NOT NULL);
CREATE TABLE names (name TEXT NOT NULL, city_id INTEGER NOT NULL, PRIMARY KEY(name,city_id)) WITHOUT ROWID;
""")
labels, districts, duplicate_labels = [], {}, {}
with zipfile.ZipFile(source / "cities500.zip") as archive:
    lines = archive.read("cities500.txt").decode().splitlines()
for line in lines:
    row = line.split("\t")
    ident, name, ascii_name, aliases = row[:4]
    lat, lon, cc, region_code, pop = float(row[4]), float(row[5]), row[8], row[10], int(row[14])
    if row[6] != "P" or row[7] in {"PPLH", "PPLQ", "PPLW"} or cc not in country:
        continue
    region = admin.get(cc + "." + region_code, "")
    nation, iso3 = country[cc]
    label = ", ".join(dict.fromkeys(filter(None, [name, region, nation])))
    if len(label) > 100:
        continue
    qualifiers = {normalize(x) for x in (region, nation, cc, iso3) if x}
    if cc in {"US", "CA", "CH", "AU"}:
        qualifiers.add(normalize(region_code))
    if cc == "GB":
        qualifiers.update(["uk", "great britain"])
    if cc == "US":
        qualifiers.add("united states of america")
    db.execute(
        "INSERT INTO cities VALUES(?,?,?,?,?,?,?)",
        (int(ident), name, label, lon, lat, pop, "|".join(sorted(qualifiers))),
    )
    districts[int(ident)] = county.get(".".join([cc, region_code, row[11]]), "")
    duplicate_labels.setdefault(normalize(label), []).append(int(ident))
    names = {normalize(x) for x in [name, ascii_name, *aliases.split(",")] if x and len(x) <= 100}
    db.executemany(
        "INSERT OR IGNORE INTO names VALUES(?,?)", [(n, int(ident)) for n in names if len(n) >= 2]
    )
    if pop >= 15000 or row[7] == "PPLC":
        labels.append([name, round(lon, 5), round(lat, 5), pop])
# Add county/district only where the city/region/country label would be ambiguous.
for ids in duplicate_labels.values():
    if len(ids) < 2:
        continue
    for ident in ids:
        district = districts[ident]
        if not district:
            continue
        current = db.execute(
            "SELECT name,label,qualifiers FROM cities WHERE id=?", (ident,)
        ).fetchone()
        label = current[0] + ", " + district + current[1][len(current[0]) :]
        if len(label) <= 100:
            db.execute(
                "UPDATE cities SET label=?, qualifiers=? WHERE id=?",
                (label, current[2] + "|" + normalize(district), ident),
            )
db.execute("CREATE INDEX city_labels ON cities(label)")
db.commit()
counts = {
    table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    for table in ("cities", "names")
}
db.execute("VACUUM")
db.close()
labels.sort(key=lambda row: (-row[3], row[0]))
geo = root / "app/static/geo/world-cities.json"
geo.write_text(
    json.dumps({"version": 1, "cities": labels}, ensure_ascii=False, separators=(",", ":"))
)
manifest = {
    "license": "CC BY 4.0",
    "source": "https://download.geonames.org/export/dump/",
    "counts": counts,
    "labels": len(labels),
    "inputs": {},
    "outputs": {},
}
for path in [
    source / "cities500.zip",
    source / "countryInfo.txt",
    source / "admin1CodesASCII.txt",
    source / "admin2Codes.txt",
]:
    manifest["inputs"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
for path in [target, geo]:
    manifest["outputs"][str(path.relative_to(root))] = {
        "bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
(root / "app/data/cities.sources.json").write_text(json.dumps(manifest, indent=2) + "\n")
print(json.dumps(manifest))
