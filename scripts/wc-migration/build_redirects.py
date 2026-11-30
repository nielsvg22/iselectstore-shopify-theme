#!/usr/bin/env python3
"""
Build (but do not yet apply) a list of URL redirects from old WooCommerce
product URLs (bestbuyphone.nl) to the matching new Shopify product, or to the
relevant collection page as a fallback. Read-only: does NOT touch WooCommerce,
does NOT write to Shopify by itself -- it only writes a review file.
"""
import json
import re
from difflib import SequenceMatcher
from urllib.parse import urlparse

WC_PRODUCTS_FILE = "wc_products_dump.json"
SHOPIFY_PRODUCTS_FILE = "shopify_products_dump.json"
OUT_FILE = "redirects_plan.json"

# Old WooCommerce category slug (first path segment) -> new Shopify collection handle
CATEGORY_FALLBACK = {
    "apple-iphone": "/collections/apple-iphone",
    "apple-ipad": "/collections/apple-ipad",
    "tablets-apple-ipad": "/collections/apple-ipad",
    "apple-desktops": "/collections/apple-desktops",
    "apple-macbooks": "/collections/apple-macbooks",
    "smartwatches": "/collections/apple-watch",
    "toetsenborden": "/collections/toetsenborden",
}

# For the handful of products filed under WooCommerce's generic "/default/"
# category, infer the right collection from the product name instead.
NAME_KEYWORD_FALLBACK = [
    ("iphone", "/collections/apple-iphone"),
    ("ipad", "/collections/apple-ipad"),
    ("imac", "/collections/apple-desktops"),
    ("mac mini", "/collections/apple-desktops"),
    ("macbook", "/collections/apple-macbooks"),
    ("watch", "/collections/apple-watch"),
    ("keyboard", "/collections/toetsenborden"),
    ("toetsenbord", "/collections/toetsenborden"),
]


COLORS = [
    "zwart", "wit", "groen", "blauw", "paars", "roze", "rood", "goud", "zilver",
    "grijs", "geel", "oranje", "burgundy", "titanium", "natuurlijk",
]


def normalize(text):
    text = text.lower()
    text = text.replace("iphone", "iphone ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def similarity(a, b):
    return SequenceMatcher(None, a, b).ratio()


def extract_key(text):
    """Pull out (model, storage, color) so two listings only count as the
    'same device' if all three agree -- fuzzy title similarity alone isn't
    reliable here since these are individually graded used devices where a
    color or storage difference means a genuinely different product."""
    norm = normalize(text)
    model_match = re.search(
        r"(iphone \d+[a-z]*(?: pro)?(?: max)?|ipad(?: air| pro| mini)?(?: \d+)?|"
        r"macbook(?: air| pro)?|mac mini|imac|apple watch(?: se)?(?: \d+)?|apple tv)",
        norm,
    )
    model = model_match.group(1).strip() if model_match else None
    storage_match = re.search(r"(\d+)\s*gb", norm)
    storage = storage_match.group(1) if storage_match else None
    color = next((c for c in COLORS if c in norm), None)
    return model, storage, color


def same_device(key_a, key_b):
    model_a, storage_a, color_a = key_a
    model_b, storage_b, color_b = key_b
    if not model_a or not model_b or model_a != model_b:
        return False
    if storage_a != storage_b:
        return False
    if color_a != color_b:
        return False
    return True


def old_path_from_permalink(permalink):
    parsed = urlparse(permalink)
    return parsed.path.rstrip("/")  # e.g. /apple-iphone/iphone-15-128gb-zwart...


def main():
    wc_products = json.load(open(WC_PRODUCTS_FILE))
    shopify_products = json.load(open(SHOPIFY_PRODUCTS_FILE))

    shopify_norm = [(p, normalize(p["title"]), extract_key(p["title"])) for p in shopify_products]

    plan = []
    stats = {"matched": 0, "fallback_category": 0, "no_match_at_all": 0}

    for wp in wc_products:
        if wp["status"] == "private":
            continue  # internal WooCommerce/plugin artifacts, never real product pages
        old_path = old_path_from_permalink(wp["permalink"])
        if not old_path:
            continue
        wc_norm = normalize(wp["name"])
        wc_key = extract_key(wp["name"])

        best = None
        best_score = 0.0
        for sp, sp_norm, sp_key in shopify_norm:
            if not same_device(wc_key, sp_key):
                continue
            score = similarity(wc_norm, sp_norm)
            if score > best_score:
                best_score = score
                best = sp

        category = old_path.strip("/").split("/")[0] if "/" in old_path.strip("/") else ""
        fallback_target = CATEGORY_FALLBACK.get(category)
        if not fallback_target:
            name_lower = wp["name"].lower()
            for keyword, target in NAME_KEYWORD_FALLBACK:
                if keyword in name_lower:
                    fallback_target = target
                    break

        if best is not None:
            plan.append({
                "wc_id": wp["id"],
                "wc_status": wp["status"],
                "old_path": old_path,
                "wc_name": wp["name"],
                "match_type": "product",
                "target": f"/products/{best['handle']}",
                "matched_title": best["title"],
                "score": round(best_score, 3),
            })
            stats["matched"] += 1
        elif fallback_target:
            plan.append({
                "wc_id": wp["id"],
                "wc_status": wp["status"],
                "old_path": old_path,
                "wc_name": wp["name"],
                "match_type": "category_fallback",
                "target": fallback_target,
                "matched_title": best["title"] if best else None,
                "score": round(best_score, 3) if best else None,
            })
            stats["fallback_category"] += 1
        else:
            plan.append({
                "wc_id": wp["id"],
                "wc_status": wp["status"],
                "old_path": old_path,
                "wc_name": wp["name"],
                "match_type": "none",
                "target": "/",
                "matched_title": best["title"] if best else None,
                "score": round(best_score, 3) if best else None,
            })
            stats["no_match_at_all"] += 1

    with open(OUT_FILE, "w") as f:
        json.dump(plan, f, indent=2, ensure_ascii=False)

    print(f"Totaal WooCommerce-producturls verwerkt: {len(plan)}")
    print(f"  -> Direct gematcht aan Shopify-product (score >= 0.82): {stats['matched']}")
    print(f"  -> Terugval naar collectiepagina: {stats['fallback_category']}")
    print(f"  -> Geen match, geen fallback-categorie (-> homepage): {stats['no_match_at_all']}")
    print(f"Plan opgeslagen in {OUT_FILE} -- NOG NIET toegepast in Shopify.")


if __name__ == "__main__":
    main()
