"""Build the static NYC layer from downloaded official source files.

Run with Shapely installed in a separate build environment (not the web app):
python tools/build-atlas-nyc.py SOURCE_DIR OUTPUT_FILE
SOURCE_DIR: shore.json, water.json (DCP 26D GeoJSON), nta.json (Socrata rows),
earth.json (Natural Earth 10m land GeoJSON), nj.json (coast-clipped municipalities),
nj-water.json (NJ state boundary). URLs/attribution live beside the asset.
"""

import hashlib
import json
import sys
from pathlib import Path

from shapely import STRtree, make_valid
from shapely.geometry import box, mapping, shape
from shapely.ops import unary_union

source, output = map(Path, sys.argv[1:])
data = {
    n: json.loads((source / f"{n}.json").read_text())
    for n in ("shore", "water", "nta", "earth", "nj", "nj-water")
}
bounds = [-75.0, 40.0, -73.0, 41.5]
window = box(*bounds)
boroughs = [
    (f["properties"]["BoroName"], shape(f["geometry"]).simplify(0.00006))
    for f in data["shore"]["features"]
]
water = unary_union([shape(f["geometry"]) for f in data["water"]["features"]])
land = unary_union([shape(f["geometry"]).intersection(window) for f in data["earth"]["features"]])
# Remove the coarse NYC coast (including its waterways), then use DCP shorelines.
nj_mask = unary_union([shape(f["geometry"]) for f in data["nj-water"]["features"]])
nj_land = (
    unary_union([make_valid(shape(f["geometry"])) for f in data["nj"]["features"]])
    .intersection(window)
    .simplify(0.00006)
)
land = unary_union(
    [land.difference(water.union(nj_mask)).simplify(0.00015), *(s for _, s in boroughs), nj_land]
)


def polygons(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [mapping(geom)["coordinates"]]
    if not hasattr(geom, "geoms"):
        return []  # Repairing source self-intersections can produce zero-area fragments.
    return [p for g in geom.geoms for p in polygons(g)]


def lines(geom):
    if geom.is_empty:
        return []
    if geom.geom_type in ("LineString", "LinearRing"):
        return [[list(geom.coords)]]  # One open ring, same prepared-feature structure.
    if not hasattr(geom, "geoms"):
        return []
    return [line for g in geom.geoms for line in lines(g)]


# Small pieces let the canvas reject offscreen coast before projecting its vertices.
# Separate original shorelines from fill tiles so artificial tile borders never show.
tiled_land, tiled_coast, tiled_boroughs = [], [], []
land_parts = [shape({"type": "Polygon", "coordinates": p}) for p in polygons(land)]
land_tree = STRtree(land_parts)
coast_tree = STRtree([p.boundary for p in land_parts])
borough_tree = STRtree([g.boundary for _, g in boroughs])
for ix in range(20):
    for iy in range(15):
        x, y = bounds[0] + ix / 10, bounds[1] + iy / 10
        tile = box(x, y, x + 0.1, y + 0.1)
        for tree, dest, extract in [
            (land_tree, tiled_land, polygons),
            (coast_tree, tiled_coast, lines),
            (borough_tree, tiled_boroughs, lines),
        ]:
            for index in tree.query(tile):
                dest.extend(extract(tree.geometries[index].intersection(tile)))


def simplified_polygons(polys):
    return [
        p
        for coords in polys
        for p in polygons(shape({"type": "Polygon", "coordinates": coords}).simplify(0.0006))
    ]


def simplified_lines(features):
    return [
        line
        for rings in features
        for ring in rings
        for line in lines(shape({"type": "LineString", "coordinates": ring}).simplify(0.0006))
    ]


labels = []
for name, geom in boroughs:
    point = geom.representative_point()
    labels.append({"name": name, "lon": point.x, "lat": point.y, "level": 1})
for name, lon, lat in [
    ("Newark", -74.1724, 40.7357),
    ("Jersey City", -74.0776, 40.7282),
    ("Hoboken", -74.0324, 40.744),
    ("Yonkers", -73.8987, 40.9312),
]:
    labels.append({"name": name, "lon": lon, "lat": lat, "level": 1})
for row in data["nta"]:
    if row["ntatype"] != "0":
        continue  # Parks, airports and cemeteries aren't residential neighborhoods.
    point = shape(row["the_geom"]).representative_point()
    labels.append({"name": row["ntaname"], "lon": point.x, "lat": point.y, "level": 2})


def rounded(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, (list, tuple)):
        return [rounded(v) for v in value]
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    return value


result = rounded(
    {
        "bounds": bounds,
        "land": tiled_land,
        "coast": tiled_coast,
        "boroughs": tiled_boroughs,
        "overview": {
            "land": simplified_polygons(tiled_land),
            "coast": simplified_lines(tiled_coast),
            "boroughs": simplified_lines(tiled_boroughs),
        },
        "labels": labels,
    }
)
output.write_text(json.dumps(result, separators=(",", ":")) + "\n")
print(
    json.dumps(
        {
            "bytes": output.stat().st_size,
            "labels": len(labels),
            "source_sha256": {
                n: hashlib.sha256((source / f"{n}.json").read_bytes()).hexdigest() for n in data
            },
            "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        },
        indent=2,
    )
)
