"""Catalog bridge: read-only snapshot CLI (mock paginated Shopify transport) and the
form's matching/CSV rules in tools/inventory-form/catalog.js. No database, no network."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from scripts import catalog_snapshot

ROOT = Path(__file__).resolve().parents[1]
CATALOG_JS = Path(os.environ.get("CATALOG_JS", ROOT / "tools/inventory-form/catalog.js")).resolve()
SHOP = "rei-fixture.myshopify.com"
TOKEN = "shpat_synthetic_secret_value_0123456789"


def settings(shop=SHOP):
    return Settings(
        _env_file=None,
        app_secret="s" * 40,
        database_url="postgresql+psycopg://nobody@127.0.0.1:1/never_connected",
        shopify_shop_domain=shop,
        shopify_webhook_secret="synthetic-webhook-secret",
        shopify_admin_token=TOKEN,
    )


def product(pid, handle, status="DRAFT", title=None, options=("Color",)):
    return {
        "id": f"gid://shopify/Product/{pid}",
        "handle": handle,
        "title": title or handle.replace("-", " ").title(),
        "status": status,
        "options": [{"name": n, "position": i + 1} for i, n in enumerate(options)],
    }


def variant(vid, prod, value, price="48.00", sku="", extra=()):
    return {
        "id": f"gid://shopify/ProductVariant/{vid}",
        "sku": sku,
        "price": price,
        "selectedOptions": [{"name": prod["options"][0]["name"], "value": value}, *extra],
        "product": prod,
    }


def catalog_pages():
    """Three pages of synthetic variants; vessel-no-2 spans pages 1 and 2."""
    vessel = product(8123456789012, "vessel-no-2")
    ink = product(8123456789013, "vessel-no-3", status="ACTIVE", title="Vessel no. 3")
    twin = product(8123456789014, "twin-style", status="ACTIVE", options=("Color", "Size"))
    big = product(9007199254740990, "big-id-style", status="ACTIVE")
    return [
        [variant(45000000000123, vessel, "Ember Orange", sku="VES2-EMBER")],
        [
            variant(45000000000124, vessel, "Moss"),
            variant(45000000000200, ink, "Ink", price="52.00"),
        ],
        [
            variant(45000000000300, twin, "Twin", extra=[{"name": "Size", "value": "S"}]),
            variant(45000000000301, twin, "Twin", extra=[{"name": "Size", "value": "M"}]),
            variant(9007199254740991, big, "Exact", price="10.00"),
            variant(45000000000400, big, "Free sample", price="0.00"),
        ],
    ]


def transport(pages, shop=SHOP, currency="USD", calls=None, mutate=None):
    """Mock Admin GraphQL: pages selected by the `after` cursor the CLI sends."""

    def handler(request):
        body = json.loads(request.content)
        assert request.headers["X-Shopify-Access-Token"] == TOKEN
        assert "mutation" not in body["query"]
        after = body["variables"]["after"]
        index = 0 if after is None else int(after.removeprefix("cursor-"))
        if calls is not None:
            calls.append(after)
        data = {
            "shop": {"myshopifyDomain": shop, "currencyCode": currency},
            "productVariants": {
                "pageInfo": {
                    "hasNextPage": index + 1 < len(pages),
                    "endCursor": f"cursor-{index + 1}",
                },
                "nodes": pages[index],
            },
        }
        status, payload = 200, {"data": data}
        if mutate:
            status, payload = mutate(index, payload)
        return httpx.Response(status, json=payload, headers={"X-Shopify-API-Version": "2026-07"})

    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def run_cli(tmp_path, capsys, factory, shop=SHOP, name="snapshot.json"):
    out = tmp_path / name
    code = 0
    try:
        catalog_snapshot.main(
            ["--output", str(out)], settings=settings(shop), client_factory=factory
        )
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, out, captured.out + captured.err


def test_query_is_flat_variant_pagination_under_single_query_cost():
    query = catalog_snapshot.SNAPSHOT_QUERY
    assert f"productVariants(first: {catalog_snapshot.PAGE_SIZE}" in query
    assert "variants(" not in query and "products(" not in query and "mutation" not in query
    # Shopify cost defaults: object 1, connection sized by `first`; products have at most
    # 3 options, so each node is variant + product + 3 options + 3 selected options.
    per_node = 1 + 1 + 3 + 3
    assert 1 + 2 + catalog_snapshot.PAGE_SIZE * per_node < 1000


def test_complete_paginated_snapshot_has_exact_gids_and_no_credentials(tmp_path, capsys):
    calls = []
    code, out, output = run_cli(tmp_path, capsys, transport(catalog_pages(), calls=calls))
    assert code == 0
    assert calls == [None, "cursor-1", "cursor-2"]
    text = out.read_text()
    doc = json.loads(text)
    assert doc["kind"] == "rei-shopify-catalog-snapshot" and doc["schema_version"] == 1
    assert doc["complete"] is True and doc["shop"] == SHOP and doc["currency"] == "USD"
    assert doc["product_count"] == 4 and doc["variant_count"] == 7
    vessel = next(p for p in doc["products"] if p["handle"] == "vessel-no-2")
    assert vessel["status"] == "DRAFT" and [v["id"] for v in vessel["variants"]] == [
        "gid://shopify/ProductVariant/45000000000123",
        "gid://shopify/ProductVariant/45000000000124",
    ]
    assert vessel["variants"][0]["sku"] == "VES2-EMBER"
    assert vessel["variants"][1]["selected_options"] == [{"name": "Color", "value": "Moss"}]
    big = next(p for p in doc["products"] if p["handle"] == "big-id-style")
    assert big["variants"][0]["id"] == "gid://shopify/ProductVariant/9007199254740991"
    assert '"gid://shopify/ProductVariant/9007199254740991"' in text  # string, never a number
    assert json.loads(output)["status"] == "complete"
    for blob in (text, output):
        assert TOKEN not in blob and "synthetic-webhook-secret" not in blob
    assert oct(out.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    "case",
    [
        "http_500",
        "graphql_errors",
        "repeated_cursor",
        "bad_gid",
        "shop_mismatch",
        "truncated",
        "has_next_none",
        "has_next_string",
        "nodes_null",
    ],
)
def test_failures_write_nothing_and_print_no_credentials(tmp_path, capsys, case):
    pages = catalog_pages()

    def mutate(index, payload):
        if index != 1:
            return 200, payload
        if case == "http_500":
            return 500, {"errors": "boom " + TOKEN}
        if case == "graphql_errors":
            return 200, {"errors": [{"message": "THROTTLED"}], "data": None}
        if case == "repeated_cursor":
            payload["data"]["productVariants"]["pageInfo"]["endCursor"] = "cursor-1"
        if case == "bad_gid":
            payload["data"]["productVariants"]["nodes"][0]["id"] = 45000000000124
        if case == "shop_mismatch":
            payload["data"]["shop"]["myshopifyDomain"] = "other-shop.myshopify.com"
        if case == "truncated":
            del payload["data"]["productVariants"]["pageInfo"]
        if case == "has_next_none":
            payload["data"]["productVariants"]["pageInfo"]["hasNextPage"] = None
        if case == "has_next_string":
            payload["data"]["productVariants"]["pageInfo"]["hasNextPage"] = "false"
        if case == "nodes_null":
            payload["data"]["productVariants"]["nodes"] = None
        return 200, payload

    code, out, output = run_cli(tmp_path, capsys, transport(pages, mutate=mutate))
    assert code == 1
    assert not out.exists() and list(tmp_path.iterdir()) == []
    assert "no snapshot file was written" in output
    assert TOKEN not in output and "boom" not in output


def test_product_fields_changing_between_pages_fails(tmp_path, capsys):
    pages = catalog_pages()
    pages[1][0] = {**pages[1][0], "product": {**pages[1][0]["product"], "status": "ACTIVE"}}
    code, out, _ = run_cli(tmp_path, capsys, transport(pages))
    assert code == 1 and not out.exists()


def test_page_budget_exhaustion_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(catalog_snapshot, "MAX_PAGES", 2)
    code, out, _ = run_cli(tmp_path, capsys, transport(catalog_pages()))
    assert code == 1 and not out.exists()


def test_existing_output_is_never_overwritten(tmp_path, capsys):
    calls = []
    (tmp_path / "snapshot.json").write_text("keep")
    code, out, _ = run_cli(tmp_path, capsys, transport(catalog_pages(), calls=calls))
    assert code == 1 and out.read_text() == "keep" and calls == []


def test_real_cli_process_without_credentials_fails_closed(tmp_path):
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(ROOT),
        "APP_SECRET": "s" * 40,
        "DATABASE_URL": "postgresql+psycopg://nobody@127.0.0.1:1/never_connected",
    }
    out = tmp_path / "snap.json"
    result = subprocess.run(
        [sys.executable, "-m", "scripts.catalog_snapshot", "--output", str(out)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "no snapshot file was written" in result.stderr
    assert not out.exists()


# ---------- form rules (catalog.js, run under node) ----------

NODE_CASES = r"""
const C = require(process.argv[1]);
const snap = JSON.parse(require("fs").readFileSync(0, "utf8"));
const parsed = C.parseSnapshot(JSON.stringify(snap));
if (parsed.error) throw new Error(parsed.error);
const S = parsed.snapshot;
const base = { shop: "", handle: "vessel-no-2", option_name: "Color", option_value: "Ember Orange",
  sku: "", price_cents: 4800 };
const m = (e) => C.matchEntry(S, { ...base, ...e });
const tamper = (f) => { const d = JSON.parse(JSON.stringify(snap)); f(d); return C.parseSnapshot(JSON.stringify(d)); };
const entry = (o) => ({ label: o.option_value, title: "Vessel no. 2", handle: "vessel-no-2",
  option_name: "Color", sku: "", price_cents: 4800, image_url: "", ...o });
const T = 'Vessel "no. 2", big';
const csv = C.buildCsv([entry({ option_value: "Ember Orange", title: T }),
  entry({ option_value: 'Moss "green", dark', title: T })]);
const out = {
  ember: m({}), moss: m({ option_value: "Moss" }), sku_ok: m({ sku: "VES2-EMBER" }),
  sku_wrong: m({ sku: "OTHER" }), missing_product: m({ handle: "nope" }),
  missing_variant: m({ option_value: "Ember orange" }), wrong_shop: m({ shop: "other-shop.myshopify.com" }),
  price: m({ price_cents: 4900 }), ambiguous: m({ handle: "twin-style", option_value: "Twin" }),
  big: m({ handle: "big-id-style", option_value: "Exact", price_cents: 1000 }),
  free: m({ handle: "big-id-style", option_value: "Free sample", price_cents: 100 }),
  cad: C.matchEntry({ ...S, currency: "CAD" }, base),
  dup_handle: C.matchEntry({ ...S, products: [...S.products, { ...S.products[0], id: "gid://shopify/Product/1" }] }, base),
  incomplete: tamper((d) => { d.complete = false; }), version: tamper((d) => { d.schema_version = 2; }),
  numeric_id: tamper((d) => { d.products[0].variants[0].id = 45000000000123; }),
  count: tamper((d) => { d.variant_count += 1; }),
  key_changes: [C.determiningKey(base) === C.determiningKey({ ...base }),
    C.determiningKey(base) === C.determiningKey({ ...base, price_cents: 4900 })],
  csv,
  csv_formula: C.buildCsv([entry({ option_value: "Ember", title: '=HYPERLINK("x")' })]),
  csv_dup: C.buildCsv([entry({ option_value: "Ember Orange" }), entry({ option_value: "Ember Orange" })]),
  csv_existing: C.buildCsv([entry({ option_value: "Ember Orange" })], { existing: new Map([["vessel-no-2", "DRAFT"]]) }),
  csv_history_same: C.buildCsv([entry({ option_value: "Ember Orange", title: T }),
    entry({ option_value: 'Moss "green", dark', title: T })], { history: csv.fingerprints }),
  csv_history_diff: C.buildCsv([entry({ option_value: "Ember Orange" })], { history: { "vessel-no-2": "old" } }),
  hazards: ["=1+1", "+x", "-x", "@x", "a\nb", "Ember"].map(C.textHazard),
  urls: ["https://cdn.example.com/a.jpg", "http://cdn.example.com/a.jpg", "https://localhost/a.jpg",
    "https://10.0.0.1/a.jpg", "https://u:p@cdn.example.com/a.jpg", ""].map(C.imageUrlError),
};
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def js(tmp_path_factory):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    tmp = tmp_path_factory.mktemp("snap")
    out = tmp / "s.json"
    catalog_snapshot.main(
        ["--output", str(out)], settings=settings(), client_factory=transport(catalog_pages())
    )
    result = subprocess.run(
        ["node", "-e", NODE_CASES, str(CATALOG_JS)],
        input=out.read_text(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)


def test_js_unique_strict_match_returns_exact_ids(js):
    ember = js["ember"]["mapping"]
    assert js["ember"]["ok"] and ember["product_id"] == "8123456789012"
    assert ember["variant_id"] == "45000000000123" and ember["product_status"] == "DRAFT"
    assert (
        ember["shop"] == SHOP
        and ember["variant_gid"] == "gid://shopify/ProductVariant/45000000000123"
    )
    assert js["moss"]["mapping"]["variant_id"] == "45000000000124"
    assert js["sku_ok"]["ok"] and js["big"]["mapping"]["variant_id"] == "9007199254740991"


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("sku_wrong", "missing_variant"),
        ("missing_product", "missing_product"),
        ("missing_variant", "missing_variant"),
        ("wrong_shop", "wrong_shop"),
        ("price", "price_mismatch"),
        ("ambiguous", "ambiguous_variant"),
        ("cad", "currency"),
        ("dup_handle", "ambiguous_product"),
        ("free", "price_mismatch"),
    ],
)
def test_js_refuses_without_guessing(js, case, code):
    assert js[case]["ok"] is False and js[case]["code"] == code


def test_js_rejects_untrusted_snapshots_and_tracks_determining_fields(js):
    assert "incomplete" in js["incomplete"]["error"]
    assert "schema version" in js["version"]["error"]
    assert "malformed" in js["numeric_id"]["error"]
    assert "counts" in js["count"]["error"]
    assert js["key_changes"] == [True, False]


def test_js_csv_is_quoted_grouped_and_refuses_sibling_overwrites(js):
    lines = js["csv"]["csv"].split("\r\n")
    assert lines[0] == (
        '"Title","URL handle","Option1 name","Option1 value","SKU","Price","Status",'
        '"Published on online store","Inventory tracker","Continue selling when out of stock",'
        '"Variant image URL"'
    )
    assert lines[1] == (
        '"Vessel ""no. 2"", big","vessel-no-2","Color","Ember Orange","","48.00","draft","false","shopify","deny",""'
    )
    assert (
        lines[2]
        == '"","vessel-no-2","","Moss ""green"", dark","","48.00","","","shopify","deny",""'
    )
    assert lines[3] == "" and len(lines) == 4
    assert js["csv"]["products"] == 1 and js["csv"]["variants"] == 2
    assert "formula" in js["csv_formula"]["errors"][0] and "csv" not in js["csv_formula"]
    assert "listed twice" in js["csv_dup"]["errors"][0]
    assert "already exists in Shopify" in js["csv_existing"]["errors"][0]
    assert (
        js["csv_history_same"]["errors"] == [] or "different" in js["csv_history_same"]["errors"][0]
    )
    assert "different colorways" in js["csv_history_diff"]["errors"][0]


def test_js_formula_and_photo_url_guards(js):
    assert all(js["hazards"][:5]) and js["hazards"][5] is None
    assert js["urls"][0] is None and js["urls"][5] is None
    assert all(js["urls"][1:5])
