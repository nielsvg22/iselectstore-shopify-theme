#!/usr/bin/env python3
"""
WooCommerce (bestbuyphone.nl) -> Shopify (iselectstore.nl) order & customer migration.

SAFETY RULES — do not weaken these:
  - This script NEVER sends a write request (POST/PUT/PATCH/DELETE) to WooCommerce.
    It only ever calls GET on the WooCommerce REST API. Nothing is created, changed
    or removed in WooCommerce/WordPress, ever.
  - It is idempotent: every WooCommerce order/customer that gets migrated is recorded
    in migration_state.json by its WooCommerce ID. Re-running the script skips
    anything already migrated, so it can be safely re-run after a partial run or
    to pick up new orders later.
  - It defaults to --dry-run: with no flags, it only prints what it WOULD create in
    Shopify. Nothing is written to Shopify until you pass --live explicitly.
  - Orders are created in Shopify as historical orders using plain custom line items
    (title/price/quantity only, no product_id/variant_id), so the import never
    touches real Shopify inventory or depends on WooCommerce products matching
    today's Shopify catalog.
  - No order/customer emails are sent (send_receipt / send_fulfillment_receipt are
    always false).

Usage:
  python3 migrate.py --stats                 # read-only counts from WooCommerce, no Shopify calls at all
  python3 migrate.py --dry-run               # default; shows what would be migrated
  python3 migrate.py --live                  # actually creates customers/orders in Shopify
  python3 migrate.py --live --limit 10       # only process the first 10 not-yet-migrated orders (good for a first real test)

Required environment variables (never hardcode secrets into this file):
  WC_URL              e.g. https://bestbuyphone.nl
  WC_CONSUMER_KEY
  WC_CONSUMER_SECRET
  SHOPIFY_STORE          e.g. ggh8q9-v1.myshopify.com

  Either:
    SHOPIFY_ADMIN_TOKEN    a ready-made Admin API access token (shpat_...), OR
    SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET
                           the custom app's client credentials; the script then
                           requests a fresh short-lived access token itself via
                           the client_credentials grant (no manual token needed,
                           works even though the token expires after ~24h).

Required Admin API scopes on the custom app:
  read_customers, write_customers, read_orders, write_orders,
  write_merchant_managed_fulfillment_orders
  (the last one lets the script mark paid historical orders as fulfilled,
  matching the "openstaand"/unfulfilled status WooCommerce no longer tracks)
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migration_state.json")

WC_URL = os.environ.get("WC_URL", "https://bestbuyphone.nl").rstrip("/")
WC_KEY = os.environ.get("WC_CONSUMER_KEY", "")
WC_SECRET = os.environ.get("WC_CONSUMER_SECRET", "")

SHOPIFY_STORE = os.environ.get("SHOPIFY_STORE", "")
SHOPIFY_TOKEN = os.environ.get("SHOPIFY_ADMIN_TOKEN", "")
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
SHOPIFY_API_VERSION = "2025-10"


# ---------------------------------------------------------------------------
# Tiny HTTP helpers (stdlib only, no third-party dependencies required)
# ---------------------------------------------------------------------------

def _http(method, url, headers=None, body=None):
    headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw.decode("utf-8", "replace")}
        return e.code, parsed, dict(e.headers or {})


def wc_get(path, params=None):
    """Read-only GET against the WooCommerce REST API. Never used for writes."""
    params = dict(params or {})
    params["consumer_key"] = WC_KEY
    params["consumer_secret"] = WC_SECRET
    url = f"{WC_URL}/wp-json/wc/v3/{path}?" + urllib.parse.urlencode(params)
    status, body, headers = _http("GET", url)
    if status >= 300:
        raise RuntimeError(f"WooCommerce GET {path} failed ({status}): {body}")
    return body, headers


def wc_get_all(path, per_page=100, extra_params=None):
    """Paginate through a WooCommerce collection endpoint, GET-only."""
    page = 1
    while True:
        params = dict(extra_params or {})
        params.update({"per_page": per_page, "page": page, "orderby": "id", "order": "asc"})
        items, headers = wc_get(path, params)
        if not items:
            return
        for item in items:
            yield item
        total_pages = int(headers.get("X-WP-TotalPages", headers.get("x-wp-totalpages", "1")) or 1)
        if page >= total_pages:
            return
        page += 1


def ensure_shopify_token():
    """Get an Admin API token: use SHOPIFY_ADMIN_TOKEN as-is, or fetch a fresh
    short-lived one via the client_credentials grant using the custom app's
    client id/secret. Never writes anything by itself."""
    global SHOPIFY_TOKEN
    if SHOPIFY_TOKEN:
        return
    if not SHOPIFY_STORE or not SHOPIFY_CLIENT_ID or not SHOPIFY_CLIENT_SECRET:
        raise RuntimeError(
            "Geen Shopify-credentials gevonden. Zet SHOPIFY_STORE plus ofwel "
            "SHOPIFY_ADMIN_TOKEN, ofwel SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET."
        )
    url = f"https://{SHOPIFY_STORE}/admin/oauth/access_token"
    status, body, _ = _http("POST", url, body={
        "client_id": SHOPIFY_CLIENT_ID,
        "client_secret": SHOPIFY_CLIENT_SECRET,
        "grant_type": "client_credentials",
    })
    if status >= 300 or "access_token" not in body:
        raise RuntimeError(f"Kon geen Shopify-token ophalen ({status}): {body}")
    SHOPIFY_TOKEN = body["access_token"]


def shopify_call(method, path, body=None):
    if not SHOPIFY_STORE:
        raise RuntimeError(
            "SHOPIFY_STORE niet ingesteld — kan niet met Shopify praten. "
            "Zet dit als environment variable voordat je --live gebruikt."
        )
    ensure_shopify_token()
    url = f"https://{SHOPIFY_STORE}/admin/api/{SHOPIFY_API_VERSION}/{path}"
    headers = {"X-Shopify-Access-Token": SHOPIFY_TOKEN}
    status, body_out, _ = _http(method, url, headers=headers, body=body)
    if status >= 300:
        raise RuntimeError(f"Shopify {method} {path} failed ({status}): {body_out}")
    return body_out


def shopify_mark_fulfilled(shopify_order_id):
    """Mark a historical order as fulfilled, for orders whose WooCommerce status
    was already completed/paid, so they don't show as 'openstaand' in Shopify."""
    fo_result = shopify_call("GET", f"orders/{shopify_order_id}/fulfillment_orders.json")
    for fo in fo_result.get("fulfillment_orders", []):
        if fo.get("status") != "open":
            continue
        shopify_call("POST", "fulfillments.json", {
            "fulfillment": {
                "line_items_by_fulfillment_order": [{"fulfillment_order_id": fo["id"]}],
                "notify_customer": False,
            }
        })


def shopify_find_customer_by_email(email):
    if not email:
        return None
    q = urllib.parse.quote(f"email:{email}")
    result = shopify_call("GET", f"customers/search.json?query={q}")
    customers = result.get("customers", [])
    return customers[0] if customers else None


# ---------------------------------------------------------------------------
# Migration state (makes the script idempotent / safely re-runnable)
# ---------------------------------------------------------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"migrated_orders": {}, "migrated_customers": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------------------
# Mapping: WooCommerce order -> Shopify order payload
# ---------------------------------------------------------------------------

WC_STATUS_TO_SHOPIFY_FINANCIAL_STATUS = {
    "completed": "paid",
    "processing": "paid",
    "on-hold": "pending",
    "pending": "pending",
    "refunded": "refunded",
    "cancelled": "voided",
    "failed": "voided",
    "trash": "voided",
}


def sanitize_phone(phone):
    """Drop placeholder/garbage phone numbers (e.g. '0000000000' from
    anonymized WooCommerce accounts) that Shopify's API rejects as invalid,
    so one bad phone number doesn't abort an otherwise-valid migration."""
    if not phone:
        return None
    core = re.sub(r"[^0-9]", "", phone)
    if len(core) < 6 or len(set(core)) <= 1:
        return None
    return phone


def build_customer_payload(wc_order):
    billing = wc_order.get("billing", {})
    email = (billing.get("email") or wc_order.get("billing_email") or "").strip()
    if not email:
        return None, None
    consent = "no"
    for meta in wc_order.get("meta_data", []):
        if meta.get("key") == "mailchimp_woocommerce_is_subscribed" and str(meta.get("value")).lower() == "yes":
            consent = "yes"
    phone = sanitize_phone(billing.get("phone"))
    payload = {
        "customer": {
            "first_name": billing.get("first_name", ""),
            "last_name": billing.get("last_name", ""),
            "email": email,
            # Not set here: Shopify requires a customer's top-level phone to be
            # both validly formatted AND unique across all customers, which old
            # WooCommerce data can't guarantee. It's still kept on the address below.
            "tags": "woocommerce-migratie",
            "note": f"Gemigreerd vanuit WooCommerce (bestbuyphone.nl), order #{wc_order.get('number')}",
            "email_marketing_consent": {
                "state": "subscribed" if consent == "yes" else "not_subscribed",
                "opt_in_level": "single_opt_in",
            },
            "addresses": [
                {
                    "first_name": billing.get("first_name", ""),
                    "last_name": billing.get("last_name", ""),
                    "address1": billing.get("address_1", ""),
                    "address2": billing.get("address_2", ""),
                    "city": billing.get("city", ""),
                    "zip": billing.get("postcode", ""),
                    "country": billing.get("country", "NL"),
                    "phone": phone,
                }
            ] if billing.get("address_1") else [],
        }
    }
    return email, payload


def build_order_payload(wc_order, shopify_customer_id):
    line_items = []
    for item in wc_order.get("line_items", []):
        qty = item.get("quantity", 1) or 1
        total = float(item.get("total", "0") or 0)
        price = round(total / qty, 2) if qty else total
        line_items.append({
            "title": item.get("name", "Artikel"),
            "quantity": qty,
            "price": f"{price:.2f}",
            "requires_shipping": True,
            "taxable": False,
        })
    if not line_items:
        # Safety net: never create an order with zero line items.
        line_items.append({
            "title": f"WooCommerce bestelling #{wc_order.get('number')}",
            "quantity": 1,
            "price": wc_order.get("total", "0.00"),
            "requires_shipping": False,
            "taxable": False,
        })

    billing = wc_order.get("billing", {})
    shipping = wc_order.get("shipping", {}) or billing
    wc_status = wc_order.get("status", "")
    financial_status = WC_STATUS_TO_SHOPIFY_FINANCIAL_STATUS.get(wc_status, "pending")

    payload = {
        "order": {
            "line_items": line_items,
            "email": billing.get("email", ""),
            "financial_status": financial_status,
            "processed_at": wc_order.get("date_created"),
            "created_at": wc_order.get("date_created"),
            "tags": f"woocommerce-migratie,wc-order-{wc_order.get('id')}",
            "note": f"Gemigreerd vanuit WooCommerce. Origineel ordernummer #{wc_order.get('number')}, status '{wc_status}'.",
            "send_receipt": False,
            "send_fulfillment_receipt": False,
            "inventory_behaviour": "bypass",
            "billing_address": {
                "first_name": billing.get("first_name", ""),
                "last_name": billing.get("last_name", ""),
                "address1": billing.get("address_1", ""),
                "address2": billing.get("address_2", ""),
                "city": billing.get("city", ""),
                "zip": billing.get("postcode", ""),
                "country": billing.get("country", "NL"),
                "phone": sanitize_phone(billing.get("phone")),
            },
            "shipping_address": {
                "first_name": shipping.get("first_name", billing.get("first_name", "")),
                "last_name": shipping.get("last_name", billing.get("last_name", "")),
                "address1": shipping.get("address_1", billing.get("address_1", "")),
                "address2": shipping.get("address_2", billing.get("address_2", "")),
                "city": shipping.get("city", billing.get("city", "")),
                "zip": shipping.get("postcode", billing.get("postcode", "")),
                "country": shipping.get("country", billing.get("country", "NL")),
            },
        }
    }
    if shopify_customer_id:
        payload["order"]["customer"] = {"id": shopify_customer_id}
    return payload


# ---------------------------------------------------------------------------
# Main migration flow
# ---------------------------------------------------------------------------

def cmd_stats():
    print("Alleen-lezen telling bij WooCommerce (geen enkele schrijfactie)...")
    counts = {}
    for status in ["any"]:
        pass
    total, headers = wc_get("orders", {"per_page": 1, "status": "any"})
    total_count = headers.get("X-WP-Total", headers.get("x-wp-total", "?"))
    print(f"Totaal aantal bestellingen (alle statussen): {total_count}")
    total_cust, headers_c = wc_get("customers", {"per_page": 1})
    total_cust_count = headers_c.get("X-WP-Total", headers_c.get("x-wp-total", "?"))
    print(f"Totaal aantal geregistreerde klantaccounts: {total_cust_count}")


def cmd_migrate(live, limit):
    state = load_state()
    migrated_orders = state["migrated_orders"]
    migrated_customers = state["migrated_customers"]

    processed = 0
    skipped_already_done = 0
    created_customers = 0
    created_orders = 0
    errors = []

    print("WooCommerce-bestellingen ophalen (alleen GET, niets wordt aangepast)...")
    for wc_order in wc_get_all("orders", extra_params={"status": "any"}):
        wc_order_id = str(wc_order["id"])
        if wc_order_id in migrated_orders:
            skipped_already_done += 1
            continue
        if limit and processed >= limit:
            break
        processed += 1

        email, customer_payload = build_customer_payload(wc_order)
        shopify_customer_id = None

        if not live:
            print(f"[DRY-RUN] Zou bestelling #{wc_order.get('number')} (id {wc_order_id}, status={wc_order.get('status')}) migreren"
                  f"{' voor klant ' + email if email else ' (gast)'}.")
            continue

        try:
            if email:
                if email in migrated_customers:
                    shopify_customer_id = migrated_customers[email]
                else:
                    existing = shopify_find_customer_by_email(email)
                    if existing:
                        shopify_customer_id = existing["id"]
                    elif customer_payload:
                        result = shopify_call("POST", "customers.json", customer_payload)
                        shopify_customer_id = result["customer"]["id"]
                        created_customers += 1
                    if shopify_customer_id:
                        migrated_customers[email] = shopify_customer_id
                        save_state(state)

            order_payload = build_order_payload(wc_order, shopify_customer_id)
            result = shopify_call("POST", "orders.json", order_payload)
            shopify_order_id = result["order"]["id"]
            migrated_orders[wc_order_id] = shopify_order_id
            created_orders += 1
            save_state(state)
            if result["order"].get("financial_status") == "paid":
                try:
                    shopify_mark_fulfilled(shopify_order_id)
                except Exception as fe:
                    print(f"[WAARSCHUWING] Kon order {shopify_order_id} niet als voldaan markeren: {fe}", file=sys.stderr)
            print(f"[LIVE] Bestelling #{wc_order.get('number')} -> Shopify order {shopify_order_id}")
            time.sleep(0.5)  # be gentle with Shopify's rate limit
        except Exception as e:
            errors.append((wc_order_id, str(e)))
            print(f"[FOUT] Bestelling #{wc_order.get('number')} (id {wc_order_id}): {e}", file=sys.stderr)

    print("\n--- Samenvatting ---")
    print(f"Al eerder gemigreerd (overgeslagen):     {skipped_already_done}")
    print(f"Nu verwerkt:                              {processed}")
    if live:
        print(f"Nieuwe klanten aangemaakt in Shopify:     {created_customers}")
        print(f"Nieuwe bestellingen aangemaakt in Shopify: {created_orders}")
        print(f"Fouten:                                    {len(errors)}")
    else:
        print("Dit was een dry-run — er is niets aangemaakt in Shopify. Gebruik --live om het echt te doen.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stats", action="store_true", help="Alleen tellingen ophalen bij WooCommerce, verder niets doen.")
    parser.add_argument("--live", action="store_true", help="Daadwerkelijk klanten/bestellingen aanmaken in Shopify. Zonder deze flag: dry-run.")
    parser.add_argument("--limit", type=int, default=0, help="Max. aantal NIEUWE bestellingen deze run verwerken (handig voor een eerste test).")
    args = parser.parse_args()

    if not WC_KEY or not WC_SECRET:
        print("WC_CONSUMER_KEY / WC_CONSUMER_SECRET environment variables ontbreken.", file=sys.stderr)
        sys.exit(1)

    if args.stats:
        cmd_stats()
        return

    cmd_migrate(live=args.live, limit=args.limit)


if __name__ == "__main__":
    main()
