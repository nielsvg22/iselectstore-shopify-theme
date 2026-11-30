#!/usr/bin/env python3
"""
One-off follow-up: mark every migrated, paid Shopify order (tag
"woocommerce-migratie") as fulfilled, so historical paid orders don't show
up as "openstaand" (unfulfilled) in the Shopify admin. Read-only against
WooCommerce (doesn't touch it at all) and only touches orders this
migration itself created.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SHOPIFY_STORE = os.environ["SHOPIFY_STORE"]
SHOPIFY_CLIENT_ID = os.environ["SHOPIFY_CLIENT_ID"]
SHOPIFY_CLIENT_SECRET = os.environ["SHOPIFY_CLIENT_SECRET"]
API_VERSION = "2025-10"

TOKEN = None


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


def get_token():
    global TOKEN
    if TOKEN:
        return TOKEN
    status, body, _ = _http("POST", f"https://{SHOPIFY_STORE}/admin/oauth/access_token", body={
        "client_id": SHOPIFY_CLIENT_ID,
        "client_secret": SHOPIFY_CLIENT_SECRET,
        "grant_type": "client_credentials",
    })
    if status >= 300:
        raise RuntimeError(f"Token ophalen mislukt ({status}): {body}")
    TOKEN = body["access_token"]
    return TOKEN


def call(method, path, body=None):
    url = f"https://{SHOPIFY_STORE}/admin/api/{API_VERSION}/{path}"
    headers = {"X-Shopify-Access-Token": get_token()}
    status, body_out, headers_out = _http(method, url, headers=headers, body=body)
    if status >= 300:
        raise RuntimeError(f"Shopify {method} {path} failed ({status}): {body_out}")
    return body_out, headers_out


def iter_migrated_orders():
    params = {
        "status": "any",
        "limit": 250,
        "fields": "id,name,financial_status,fulfillment_status,tags",
    }
    page_info = None
    while True:
        p = dict(params)
        if page_info:
            p = {"limit": 250, "page_info": page_info}
        qs = urllib.parse.urlencode(p)
        body, headers = call("GET", f"orders.json?{qs}")
        orders = body.get("orders", [])
        if not orders:
            return
        for o in orders:
            yield o
        link = headers.get("Link", headers.get("link", ""))
        next_match = None
        for part in link.split(","):
            if 'rel="next"' in part:
                next_match = part.split(";")[0].strip().strip("<>")
        if not next_match:
            return
        qs_part = next_match.split("?", 1)[1]
        page_info = dict(urllib.parse.parse_qsl(qs_part)).get("page_info")
        if not page_info:
            return


def main():
    fulfilled = 0
    skipped = 0
    errors = 0
    for order in iter_migrated_orders():
        tags = order.get("tags", "")
        if "woocommerce-migratie" not in tags:
            continue
        if order.get("financial_status") != "paid":
            skipped += 1
            continue
        if order.get("fulfillment_status") == "fulfilled":
            skipped += 1
            continue
        order_id = order["id"]
        try:
            fo_result, _ = call("GET", f"orders/{order_id}/fulfillment_orders.json")
            for fo in fo_result.get("fulfillment_orders", []):
                if fo.get("status") != "open":
                    continue
                call("POST", "fulfillments.json", {
                    "fulfillment": {
                        "line_items_by_fulfillment_order": [{"fulfillment_order_id": fo["id"]}],
                        "notify_customer": False,
                    }
                })
            fulfilled += 1
            print(f"[OK] Order {order.get('name')} ({order_id}) gemarkeerd als voldaan.")
            time.sleep(0.3)
        except Exception as e:
            errors += 1
            print(f"[FOUT] Order {order.get('name')} ({order_id}): {e}", file=sys.stderr)

    print("\n--- Samenvatting ---")
    print(f"Gemarkeerd als voldaan: {fulfilled}")
    print(f"Overgeslagen (al voldaan / niet betaald): {skipped}")
    print(f"Fouten: {errors}")


if __name__ == "__main__":
    main()
