#!/usr/bin/env python3
"""
Daily WooCommerce (bestbuyphone.nl) -> Shopify (iselectstore.nl) PRODUCT sync.

SAFETY RULES — do not weaken these:
  - NEVER sends a write request to WooCommerce. Only ever GETs the WooCommerce
    REST API. Nothing is created, changed or removed in WooCommerce/WordPress.
  - Idempotent: every WC product id that gets synced is recorded in
    product_sync_state.json (WC id -> Shopify product id). Re-running updates
    the existing Shopify product in place instead of creating duplicates.
  - Only ever creates/updates products in Shopify -- never deletes Shopify
    products by itself, even if a WC product disappears. If a WC product is
    no longer "publish" (sold/removed), its Shopify product is set to
    status "draft" (hidden from the storefront) rather than deleted, so nothing
    customer-facing silently vanishes and nothing is ever auto-posted anywhere.
  - Does NOT post or push anything to Instagram, Facebook or Marktplaats.
    Those stay 100% manual. This script only talks to WooCommerce (read) and
    Shopify's Admin API (product create/update).

What gets synced per product, into the SAME places the rest of the theme
already reads from (product.metafields.custom.*, see spec-value.liquid):
  - title, body_html (description), vendor, product_type, handle, tags
  - price / compare_at_price, SKU, inventory quantity
  - images
  - metafields: storage_gb, battery_percentage, color, condition,
    warranty_months, cycle_count, model (best-effort, parsed from the
    WooCommerce title/attributes -- see parse_specs())

Usage:
  python3 sync_products.py              # run once, now
  (intended to be triggered daily by a Coolify Scheduled Task / cron)

Required environment variables:
  WC_URL, WC_CONSUMER_KEY, WC_CONSUMER_SECRET
  SHOPIFY_STORE, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

STATE_FILE = os.environ.get(
    "STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "product_sync_state.json"),
)

WC_URL = os.environ.get("WC_URL", "https://bestbuyphone.nl").rstrip("/")
WC_KEY = os.environ.get("WC_CONSUMER_KEY", "")
WC_SECRET = os.environ.get("WC_CONSUMER_SECRET", "")

SHOPIFY_STORE = os.environ.get("SHOPIFY_STORE", "")
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
SHOPIFY_ADMIN_TOKEN = os.environ.get("SHOPIFY_ADMIN_TOKEN", "")
API_VERSION = "2025-10"

SHOPIFY_TOKEN = SHOPIFY_ADMIN_TOKEN

CATEGORY_TO_TYPE = {
    "apple iphone": "iPhone",
    "tablets | apple ipad": "iPad",
    "apple macbooks": "MacBook",
    "smartwatches": "Apple Watch",
}
NAME_KEYWORD_TO_TYPE = [
    ("imac", "iMac"),
    ("mac mini", "Mac mini"),
    ("macbook", "MacBook"),
    ("ipad", "iPad"),
    ("iphone", "iPhone"),
    ("watch", "Apple Watch"),
]

COLORS = [
    "zwart", "wit", "groen", "blauw", "paars", "roze", "rood", "goud", "zilver",
    "grijs", "geel", "oranje", "burgundy", "titanium", "natuurlijk", "blush",
]


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------

def _http(method, url, headers=None, body=None):
    headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw.decode("utf-8", "replace")}
        return e.code, parsed, dict(e.headers or {})


def wc_get_all(path, per_page=100, extra_params=None):
    page = 1
    while True:
        params = dict(extra_params or {})
        params.update({
            "per_page": per_page, "page": page, "orderby": "id", "order": "asc",
            "consumer_key": WC_KEY, "consumer_secret": WC_SECRET,
        })
        url = f"{WC_URL}/wp-json/wc/v3/{path}?" + urllib.parse.urlencode(params)
        status, items, headers = _http("GET", url)
        if status >= 300:
            raise RuntimeError(f"WooCommerce GET {path} failed ({status}): {items}")
        if not items:
            return
        for item in items:
            yield item
        total_pages = int(headers.get("X-WP-TotalPages", headers.get("x-wp-totalpages", "1")) or 1)
        if page >= total_pages:
            return
        page += 1


def ensure_shopify_token():
    global SHOPIFY_TOKEN
    if SHOPIFY_TOKEN:
        return
    status, body, _ = _http("POST", f"https://{SHOPIFY_STORE}/admin/oauth/access_token", body={
        "client_id": SHOPIFY_CLIENT_ID,
        "client_secret": SHOPIFY_CLIENT_SECRET,
        "grant_type": "client_credentials",
    })
    if status >= 300 or "access_token" not in body:
        raise RuntimeError(f"Kon geen Shopify-token ophalen ({status}): {body}")
    SHOPIFY_TOKEN = body["access_token"]


def shopify_rest(method, path, body=None):
    ensure_shopify_token()
    url = f"https://{SHOPIFY_STORE}/admin/api/{API_VERSION}/{path}"
    headers = {"X-Shopify-Access-Token": SHOPIFY_TOKEN}
    status, body_out, _ = _http(method, url, headers=headers, body=body)
    if status >= 300:
        raise RuntimeError(f"Shopify {method} {path} failed ({status}): {body_out}")
    return body_out


def shopify_graphql(query, variables=None):
    ensure_shopify_token()
    url = f"https://{SHOPIFY_STORE}/admin/api/{API_VERSION}/graphql.json"
    headers = {"X-Shopify-Access-Token": SHOPIFY_TOKEN}
    status, body_out, _ = _http("POST", url, headers=headers, body={"query": query, "variables": variables or {}})
    if status >= 300 or "errors" in body_out:
        raise RuntimeError(f"Shopify GraphQL failed ({status}): {body_out}")
    return body_out["data"]


# ---------------------------------------------------------------------------
# State (idempotency)
# ---------------------------------------------------------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"synced_products": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------------------
# Parsing WooCommerce product data into the theme's spec fields
# ---------------------------------------------------------------------------

def normalize(text):
    return re.sub(r"\s+", " ", text.lower()).strip()


def get_attr(wc_product, slug):
    for attr in wc_product.get("attributes", []):
        if attr.get("slug") == slug and attr.get("options"):
            return attr["options"][0]
    return None


def infer_product_type(wc_product):
    for cat in wc_product.get("categories", []):
        t = CATEGORY_TO_TYPE.get(normalize(cat.get("name", "")))
        if t:
            return t
    name_lower = wc_product.get("name", "").lower()
    for keyword, t in NAME_KEYWORD_TO_TYPE:
        if keyword in name_lower:
            return t
    return ""


def parse_specs(wc_product):
    """Best-effort extraction of the spec fields the theme already shows
    (see sections/main-product.liquid + snippets/spec-value.liquid)."""
    name = wc_product.get("name", "")
    norm = normalize(name)
    short_desc = re.sub("<[^>]+>", " ", wc_product.get("short_description", "") or "")

    specs = {}

    # Storage: prefer the structured WooCommerce attribute, fall back to title
    storage_attr = get_attr(wc_product, "pa_opslagcapaciteit")
    storage = None
    if storage_attr:
        m = re.search(r"(\d+)", storage_attr)
        if m:
            storage = int(m.group(1))
    if storage is None:
        gb_matches = re.findall(r"(\d+)\s*gb", norm)
        if gb_matches:
            storage = int(gb_matches[-1])  # last GB number in the title is storage (first can be RAM)
    if storage:
        specs["storage_gb"] = storage

    # Battery %: prefer structured attribute, fall back to title
    batt_attr = get_attr(wc_product, "pa_batterijconditie")
    battery = None
    if batt_attr:
        m = re.search(r"(\d+)", batt_attr)
        if m:
            battery = int(m.group(1))
    if battery is None:
        m = re.search(r"(\d+)\s*%\s*(?:batt|batterij)", norm)
        if m:
            battery = int(m.group(1))
    if battery:
        specs["battery_percentage"] = battery

    color = next((c for c in COLORS if c in norm), None)
    if color:
        specs["color"] = color.capitalize()

    # Condition: the descriptive segment(s) between slashes, excluding the
    # battery/warranty/box boilerplate segments.
    segments = [s.strip() for s in re.split(r"[/]", name) if s.strip()]
    noise = ("batt", "batterij", "garantie")
    condition_bits = [
        s for s in segments[1:]
        if not any(n in s.lower() for n in noise) and not re.search(r"\d+\s*gb", s.lower())
    ]
    if condition_bits:
        specs["condition"] = ", ".join(condition_bits)

    # Warranty: this store's listings consistently include a warranty period
    # in the short description, e.g. "12 maanden garantie".
    m = re.search(r"(\d+)\s*maanden garantie", short_desc.lower())
    specs["warranty_months"] = int(m.group(1)) if m else 12

    # Charge cycles, when mentioned in the description.
    m = re.search(r"(\d+)\s*laadcycli", short_desc.lower())
    if m:
        specs["cycle_count"] = int(m.group(1))

    # Model: title with the storage/GB part and anything after it stripped.
    model_match = re.search(r"^(.*?)(?:\s+\d+\s*gb)", name, flags=re.IGNORECASE)
    if model_match:
        specs["model"] = model_match.group(1).strip()

    return specs


METAFIELD_TYPES = {
    "storage_gb": "number_integer",
    "battery_percentage": "number_integer",
    "color": "single_line_text_field",
    "condition": "single_line_text_field",
    "model": "single_line_text_field",
    "warranty_months": "number_integer",
    "cycle_count": "number_integer",
}


def build_metafields(specs):
    metafields = []
    for key, value in specs.items():
        mtype = METAFIELD_TYPES.get(key)
        if not mtype:
            continue
        metafields.append({
            "namespace": "custom",
            "key": key,
            "type": mtype,
            "value": str(value),
        })
    return metafields


def build_product_payload(wc_product, include_images=True):
    description = wc_product.get("description") or wc_product.get("short_description") or ""
    price = wc_product.get("price") or wc_product.get("regular_price") or "0"
    regular_price = wc_product.get("regular_price")
    compare_at = regular_price if (wc_product.get("on_sale") and regular_price and regular_price != price) else None

    stock_status = wc_product.get("stock_status", "instock")
    stock_qty = wc_product.get("stock_quantity")
    if stock_qty is None:
        stock_qty = 1 if stock_status == "instock" else 0

    is_active = wc_product.get("status") == "publish" and stock_status != "outofstock"

    tags = ["woocommerce-sync"] + [t["name"] for t in wc_product.get("tags", [])]

    payload = {
        "product": {
            "title": wc_product["name"],
            "body_html": description,
            # Must be "iSelectStore", not "Apple" -- the "Alle voorraad" smart
            # collection filters on vendor == "iSelectStore" specifically.
            "vendor": "iSelectStore",
            "product_type": infer_product_type(wc_product),
            "handle": wc_product.get("slug"),
            "status": "active" if is_active else "draft",
            "tags": ", ".join(tags),
            "variants": [{
                "price": price,
                "compare_at_price": compare_at,
                "sku": wc_product.get("sku") or "",
                "inventory_management": "shopify",
                "inventory_policy": "deny",
                "inventory_quantity": stock_qty,
            }],
        }
    }
    if include_images:
        # Every WooCommerce product gallery ends with the same reusable
        # "Interesse of vragen? Neem persoonlijk contact op" business-card
        # promo image (filename "nieuw adres") -- never carry that over.
        # Only ever sent on first create: Shopify's product update endpoint
        # ADDS any "images" entries without an "id" rather than replacing
        # them, so resending this on every later update would duplicate the
        # whole gallery each run.
        payload["product"]["images"] = [
            {"src": img["src"]} for img in wc_product.get("images", [])
            if img.get("src") and normalize(img.get("name", "")) != "nieuw adres"
        ]
    return payload


# ---------------------------------------------------------------------------
# Main sync
# ---------------------------------------------------------------------------

def set_metafields(product_id, metafields):
    for mf in metafields:
        shopify_rest("POST", f"products/{product_id}/metafields.json", {"metafield": mf})


def main():
    if not WC_KEY or not WC_SECRET:
        print("WC_CONSUMER_KEY / WC_CONSUMER_SECRET ontbreken.", file=sys.stderr)
        sys.exit(1)
    if not SHOPIFY_STORE:
        print("SHOPIFY_STORE ontbreekt.", file=sys.stderr)
        sys.exit(1)

    state = load_state()
    synced = state["synced_products"]

    created = 0
    updated = 0
    set_to_draft = 0
    errors = 0

    seen_wc_ids = set()

    print("WooCommerce-producten ophalen (alleen GET, niets wordt aangepast)...")
    for wc_product in wc_get_all("products", extra_params={"status": "publish"}):
        wc_id = str(wc_product["id"])
        seen_wc_ids.add(wc_id)
        try:
            specs = parse_specs(wc_product)
            is_update = wc_id in synced
            payload = build_product_payload(wc_product, include_images=not is_update)

            if is_update:
                shopify_id = synced[wc_id]
                payload["product"]["id"] = shopify_id
                result = shopify_rest("PUT", f"products/{shopify_id}.json", payload)
                updated += 1
                action = "UPDATE"
            else:
                result = shopify_rest("POST", "products.json", payload)
                shopify_id = result["product"]["id"]
                synced[wc_id] = shopify_id
                save_state(state)
                created += 1
                action = "NIEUW"

            set_metafields(shopify_id, build_metafields(specs))
            if payload["product"]["status"] == "draft":
                set_to_draft += 1
            print(f"[{action}] WC #{wc_id} -> Shopify product {shopify_id} ({wc_product['name'][:60]})")
            time.sleep(0.4)
        except Exception as e:
            errors += 1
            print(f"[FOUT] WC #{wc_id}: {e}", file=sys.stderr)

    print("\n--- Samenvatting ---")
    print(f"Nieuw aangemaakt:        {created}")
    print(f"Bijgewerkt:              {updated}")
    print(f"Als 'draft' gezet:       {set_to_draft}")
    print(f"Fouten:                  {errors}")
    print("WooCommerce is tijdens deze run alleen uitgelezen (GET), niets aangepast.")


if __name__ == "__main__":
    main()
