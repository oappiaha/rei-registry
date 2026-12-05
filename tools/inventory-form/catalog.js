/* rei catalog bridge: Shopify new-product CSV and read-only snapshot ID matching.
   Pure functions shared by form.js and tests; no network, no storage. */
(function (root) {
  "use strict";

  const SNAPSHOT_KIND = "rei-shopify-catalog-snapshot";
  const SCHEMA_VERSION = 1;
  const SAFE_MAX = BigInt(Number.MAX_SAFE_INTEGER); // 9007199254740991
  const STATUSES = new Set(["ACTIVE", "DRAFT", "ARCHIVED"]);
  // Header names exactly as in Shopify's product CSV template (case-sensitive). Every variant
  // is tracked by Shopify and can't oversell; no quantity column, so new stock starts at 0.
  const CSV_HEADERS = [
    "Title", "URL handle", "Option1 name", "Option1 value", "SKU", "Price", "Status",
    "Published on online store", "Inventory tracker", "Continue selling when out of stock", "Variant image URL",
  ];
  const RE = {
    shop: /^[a-z0-9][a-z0-9-]*\.myshopify\.com$/,
    handle: /^[a-z0-9]+(?:-[a-z0-9]+)*$/,
    price: /^\d+(?:\.\d{1,2})?$/,
    product: /^gid:\/\/shopify\/Product\/([1-9]\d*)$/,
    variant: /^gid:\/\/shopify\/ProductVariant\/([1-9]\d*)$/,
    currency: /^[A-Z]{3}$/,
  };
  const chars = (s) => [...s].length;

  function centsFromPrice(raw) {
    const s = String(raw).trim();
    if (!RE.price.test(s)) return null;
    const [whole, frac = ""] = s.split(".");
    const cents = BigInt(whole) * 100n + BigInt((frac + "00").slice(0, 2));
    return cents > 0n && cents <= 2147483647n ? Number(cents) : null;
  }
  function priceFromCents(cents) {
    return `${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, "0")}`;
  }
  // Exact digits from a GID string; never passes through a lossy Number above 2^53.
  function gidDigits(gid, kind) {
    const m = typeof gid === "string" && gid.match(kind === "Product" ? RE.product : RE.variant);
    if (!m || BigInt(m[1]) > SAFE_MAX) return null;
    return m[1];
  }

  // Spreadsheet apps run cells starting with these as formulas; Shopify text never needs them.
  function textHazard(value) {
    if (/[\r\n\t]/.test(value)) return "can't contain line breaks or tabs";
    if (/^[=+\-@]/.test(value)) return "can't start with = + - or @ (spreadsheet formula risk)";
    return null;
  }

  function imageUrlError(raw) {
    const s = raw.trim();
    if (!s) return null;
    if (s.length > 2000) return "is too long";
    let url;
    try { url = new URL(s); } catch { return "must be a full https:// address"; }
    if (url.protocol !== "https:") return "must start with https:// (Shopify downloads it from the public web)";
    if (url.username || url.password) return "must not contain a login";
    const host = url.hostname.toLowerCase();
    if (!host.includes(".") || host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local") ||
        host.endsWith(".internal") || /^[\d.]+$/.test(host) || host.startsWith("[")) {
      return "must be a public web address, not a local or IP address";
    }
    if (/["\s]/.test(s)) return "must not contain spaces or quotes";
    return null;
  }

  // ---------- snapshot ----------
  function parseSnapshot(text) {
    let doc;
    try { doc = JSON.parse(text); } catch { return { error: "is not readable JSON" }; }
    if (!doc || typeof doc !== "object" || doc.kind !== SNAPSHOT_KIND) {
      return { error: "is not a rei catalog snapshot (run scripts.catalog_snapshot)" };
    }
    if (doc.schema_version !== SCHEMA_VERSION) {
      return { error: `has schema version ${JSON.stringify(doc.schema_version)}; this form reads version ${SCHEMA_VERSION}` };
    }
    if (doc.complete !== true) return { error: "is marked incomplete; fetch a new complete snapshot" };
    if (typeof doc.shop !== "string" || !RE.shop.test(doc.shop)) return { error: "has no valid shop domain" };
    if (typeof doc.currency !== "string" || !RE.currency.test(doc.currency)) return { error: "has no valid currency" };
    if (!Array.isArray(doc.products)) return { error: "has no product list" };
    const products = [];
    const productIds = new Set();
    const variantIds = new Set();
    for (const p of doc.products) {
      if (!p || typeof p !== "object" || !gidDigits(p.id, "Product") || productIds.has(p.id) ||
          typeof p.handle !== "string" || !STATUSES.has(p.status) || !Array.isArray(p.variants)) {
        return { error: "has a malformed or repeated product; fetch a new snapshot" };
      }
      productIds.add(p.id);
      const variants = [];
      for (const v of p.variants) {
        if (!v || typeof v !== "object" || !gidDigits(v.id, "ProductVariant") || variantIds.has(v.id) ||
            typeof v.price !== "string" || !RE.price.test(v.price) || typeof v.sku !== "string" ||
            !Array.isArray(v.selected_options) ||
            v.selected_options.some((o) => !o || typeof o.name !== "string" || typeof o.value !== "string")) {
          return { error: "has a malformed or repeated variant; fetch a new snapshot" };
        }
        variantIds.add(v.id);
        variants.push({ id: v.id, sku: v.sku, price: v.price, selected_options: v.selected_options.map((o) => ({ name: o.name, value: o.value })) });
      }
      products.push({ id: p.id, handle: p.handle, title: typeof p.title === "string" ? p.title : "", status: p.status, variants });
    }
    if (doc.product_count !== products.length || doc.variant_count !== variantIds.size) {
      return { error: "counts don't match its contents; fetch a new snapshot" };
    }
    return {
      snapshot: {
        shop: doc.shop, currency: doc.currency, fetched_at: typeof doc.fetched_at === "string" ? doc.fetched_at : "",
        product_count: products.length, variant_count: variantIds.size, products,
      },
    };
  }

  // Fields that decide which Shopify variant an entry is. Changing any of them voids a match.
  function determiningKey(e) {
    return JSON.stringify([e.shop, e.handle, e.option_name, e.option_value, e.sku, e.price_cents]);
  }

  // Strict: same shop, exact handle, exact option name/value (and SKU when given), one result only.
  function matchEntry(snapshot, entry) {
    const no = (code, msg) => ({ ok: false, code, msg });
    if (snapshot.currency !== "USD") return no("currency", `snapshot currency is ${snapshot.currency}; the registry only imports USD`);
    if (entry.shop && entry.shop !== snapshot.shop) return no("wrong_shop", `snapshot is for ${snapshot.shop}, but this colorway is for ${entry.shop}`);
    const products = snapshot.products.filter((p) => p.handle === entry.handle);
    if (!products.length) return no("missing_product", `no Shopify product with URL handle "${entry.handle}" — import the CSV first, then fetch a new snapshot`);
    if (products.length > 1) return no("ambiguous_product", `${products.length} products share URL handle "${entry.handle}"; not guessing`);
    const product = products[0];
    if (product.status === "ARCHIVED") return no("archived", `product "${entry.handle}" is archived in Shopify`);
    let variants = product.variants.filter((v) => v.selected_options.some((o) => o.name === entry.option_name && o.value === entry.option_value));
    if (entry.sku) variants = variants.filter((v) => v.sku === entry.sku);
    const what = `${entry.option_name} "${entry.option_value}"${entry.sku ? ` with SKU "${entry.sku}"` : ""}`;
    if (!variants.length) return no("missing_variant", `product "${entry.handle}" has no variant ${what}`);
    if (variants.length > 1) return no("ambiguous_variant", `product "${entry.handle}" has ${variants.length} variants ${what}; add a SKU to tell them apart`);
    const variant = variants[0];
    const cents = centsFromPrice(variant.price); // null for 0.00: never matches a registry price
    if (cents !== entry.price_cents) {
      return no("price_mismatch", `Shopify price is $${variant.price}, form price is $${priceFromCents(entry.price_cents)}; make them equal`);
    }
    const product_id = gidDigits(product.id, "Product");
    const variant_id = gidDigits(variant.id, "ProductVariant");
    if (!product_id || !variant_id) return no("unsafe_id", "Shopify ID is too large to export exactly");
    return {
      ok: true,
      mapping: {
        source: "snapshot", shop: snapshot.shop, product_gid: product.id, variant_gid: variant.id,
        product_id, variant_id, product_status: product.status, snapshot_fetched_at: snapshot.fetched_at,
        key: determiningKey({ ...entry, shop: snapshot.shop }),
      },
    };
  }

  // ---------- CSV ----------
  const cell = (v) => `"${String(v).replace(/"/g, '""')}"`;

  // entries: [{label, title, handle, option_name, option_value, sku, price_cents, image_url}]
  // options.existing: Map handle -> status from a loaded snapshot.
  // options.history: {handle: fingerprint} of handles already in a downloaded CSV.
  function buildCsv(entries, options = {}) {
    const errors = [];
    const groups = new Map();
    const skus = new Map();
    for (const e of entries) {
      for (const [name, v] of [["title", e.title], ["option name", e.option_name], ["option value", e.option_value], ["SKU", e.sku]]) {
        const hazard = v && textHazard(v);
        if (hazard) errors.push(`${e.label}: ${name} ${hazard}`);
      }
      const g = groups.get(e.handle) || [];
      const first = g[0];
      if (first && first.title !== e.title) errors.push(`${e.label}: URL handle "${e.handle}" is already used by style "${first.title}"; one handle is one product`);
      else if (first && first.option_name !== e.option_name) errors.push(`${e.label}: option name "${e.option_name}" differs from "${first.option_name}" on the same product`);
      else if (g.some((x) => x.option_value === e.option_value)) errors.push(`${e.label}: "${e.option_value}" is listed twice for product "${e.handle}"; remove one so neither overwrites the other`);
      if (e.sku) {
        if (skus.has(e.sku)) errors.push(`${e.label}: SKU "${e.sku}" is also used by ${skus.get(e.sku)}`);
        else skus.set(e.sku, e.label);
      }
      g.push(e);
      groups.set(e.handle, g);
    }
    const fingerprints = {};
    for (const [handle, g] of groups) {
      fingerprints[handle] = JSON.stringify(g.map((e) => [e.title, e.option_name, e.option_value, e.sku, e.price_cents, e.image_url]));
      const status = options.existing && options.existing.get(handle);
      if (status) {
        errors.push(`Product "${handle}" already exists in Shopify (${status.toLowerCase()}). This CSV only creates new products: importing it would be ignored, or with "Overwrite products with matching handles" it could delete or recreate that product's other colorways. Add new colorways to it in Shopify admin (product → Variants → Add), then fetch a snapshot and match.`);
      } else if (options.history && options.history[handle] && options.history[handle] !== fingerprints[handle]) {
        errors.push(`Product "${handle}" was already in a Shopify CSV you downloaded, with different colorways. If that file was imported, add the new colorways in Shopify admin instead; re-importing could remove variants. If it was never imported, use "Forget" below.`);
      }
    }
    if (errors.length) return { errors };
    const lines = [CSV_HEADERS.map(cell).join(",")];
    for (const [handle, g] of groups) {
      g.forEach((e, i) => {
        const row = i === 0
          ? [e.title, handle, e.option_name, e.option_value, e.sku, priceFromCents(e.price_cents), "draft", "false", "shopify", "deny", e.image_url]
          : ["", handle, "", e.option_value, e.sku, priceFromCents(e.price_cents), "", "", "shopify", "deny", e.image_url];
        lines.push(row.map(cell).join(","));
      });
    }
    return { errors, csv: lines.join("\r\n") + "\r\n", products: groups.size, variants: entries.length, fingerprints };
  }

  const api = {
    SNAPSHOT_KIND, SCHEMA_VERSION, CSV_HEADERS, centsFromPrice, priceFromCents, gidDigits, textHazard,
    imageUrlError, parseSnapshot, determiningKey, matchEntry, buildCsv, chars,
  };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.ReiCatalog = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
