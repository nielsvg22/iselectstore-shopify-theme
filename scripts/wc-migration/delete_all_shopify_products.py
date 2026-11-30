#!/usr/bin/env python3
"""One-off: delete every current Shopify product (confirmed test data by the
merchant) so the store starts clean before the WooCommerce product sync takes
over. Does not touch WooCommerce."""
import json
import os
import sys
import time
import urllib.error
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
    status, body_out, _ = _http(method, url, headers=headers, body=body)
    if status >= 300:
        raise RuntimeError(f"Shopify {method} {path} failed ({status}): {body_out}")
    return body_out


def main():
    products = json.load(open("shopify_products_dump.json"))
    deleted = 0
    errors = 0
    for p in products:
        try:
            call("DELETE", f"products/{p['id']}.json")
            deleted += 1
            print(f"[OK] verwijderd: {p['title']} ({p['id']})")
            time.sleep(0.3)
        except Exception as e:
            errors += 1
            print(f"[FOUT] {p['title']} ({p['id']}): {e}", file=sys.stderr)
    print(f"\nVerwijderd: {deleted}, fouten: {errors}")


if __name__ == "__main__":
    main()
