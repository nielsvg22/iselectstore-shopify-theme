#!/usr/bin/env python3
"""
Apply the reviewed redirect plan (redirects_plan.json) to Shopify as real
URL Redirects. Idempotent: skips any old_path that already exists as a
redirect in Shopify. Does not touch WooCommerce.
"""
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
PLAN_FILE = "redirects_plan.json"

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


def existing_redirect_paths():
    paths = set()
    since_id = 0
    while True:
        result = call("GET", f"redirects.json?limit=250&since_id={since_id}")
        redirects = result.get("redirects", [])
        if not redirects:
            break
        for r in redirects:
            paths.add(r["path"])
        since_id = redirects[-1]["id"]
        if len(redirects) < 250:
            break
    return paths


def main():
    plan = json.load(open(PLAN_FILE))
    already = existing_redirect_paths()
    print(f"Bestaande redirects in Shopify: {len(already)}")

    created = 0
    skipped = 0
    errors = 0
    for r in plan:
        path = r["old_path"]
        if path in already:
            skipped += 1
            continue
        try:
            call("POST", "redirects.json", {"redirect": {"path": path, "target": r["target"]}})
            created += 1
            print(f"[OK] {path} -> {r['target']}")
            time.sleep(0.25)
        except Exception as e:
            errors += 1
            print(f"[FOUT] {path}: {e}", file=sys.stderr)

    print("\n--- Samenvatting ---")
    print(f"Nieuw aangemaakt: {created}")
    print(f"Overgeslagen (al bestond): {skipped}")
    print(f"Fouten: {errors}")


if __name__ == "__main__":
    main()
