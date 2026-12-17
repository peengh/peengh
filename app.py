"""
Peengh — Pakistani Mobile Price Comparison
Flask app with server-rendered Jinja2 templates, HTMX, and Alpine.js.
"""
import os
import re
import json
from datetime import datetime, timedelta, timezone
from flask import Flask, Response, render_template, request, jsonify, redirect, url_for, g
from xml.etree.ElementTree import Element, SubElement, tostring
from urllib.parse import urlencode

from catalogue import classify_condition, classify_warranty, newest_first_sort_key, standard_model_name
from database import get_db, init_db, seed_retailers, slugify
from scrapers.utils import classify_pta_status, human_time_ago, parse_timestamp
from image_resolver import is_usable_product_image, resolve_image, save_scraped_image
from pricing import (
    PTA_PRIORITY,
    annotate_offers,
    available_offers,
    normalize_pta_status,
    pta_label,
    refresh_product_price_summary,
    summarize_offers,
)
from werkzeug.datastructures import MultiDict
from smart_finder import (
    BUDGET_RANGES,
    _metrics,
    BRAND_OPTIONS,
    BUDGET_OPTIONS,
    PRIORITY_OPTIONS,
    USE_OPTIONS,
    parse_preferences,
    rank_phones,
)
from product_content import (
    ACCESSORY_TITLE_SQL,
    build_comparison_context,
    build_faq_structured_data,
    build_product_faqs,
    build_summary_context,
    price_segment,
    product_type,
    segment_bounds,
)
import config

app = Flask(__name__)
app.secret_key = config.SECRET_KEY

PRICED_PRODUCT_SQL = """
    p.lowest_price > 0
    AND EXISTS (
        SELECT 1 FROM offers AS available_offer
        WHERE available_offer.product_id = p.id
          AND available_offer.in_stock = 1
          AND available_offer.price > 0
          AND COALESCE(NULLIF(available_offer.pta_status, ''), 'unknown') = p.price_pta_status
    )
"""
CURRENT_STORE_COUNT_SQL = """
    (SELECT COUNT(DISTINCT current_offer.retailer_id)
     FROM offers AS current_offer
     WHERE current_offer.product_id = p.id
       AND current_offer.in_stock = 1
       AND current_offer.price > 0)
"""
APPROVED_STORE_COUNT_SQL = """
    (SELECT COUNT(DISTINCT approved_offer.retailer_id)
     FROM offers AS approved_offer
     WHERE approved_offer.product_id = p.id
       AND approved_offer.in_stock = 1
       AND approved_offer.price > 0
       AND approved_offer.pta_status = 'approved')
"""


def absolute_url(path=""):
    if str(path).startswith(("https://", "http://")):
        return str(path)
    return f"{config.SITE_URL}/{str(path).lstrip('/')}"


def format_pkt_timestamp(value):
    if not value:
        return ""
    try:
        parsed = parse_timestamp(value).astimezone(timezone(timedelta(hours=5)))
    except (TypeError, ValueError):
        return ""
    return f"{parsed.day} {parsed:%b %Y, %H:%M} PKT"


@app.before_request
def redirect_pk_domains():
    host = request.host.split(":", 1)[0].lower().rstrip(".")
    if host in {"peengh.pk", "www.peengh.pk"}:
        return redirect(absolute_url(request.full_path.rstrip("?")), code=301)


def load_product_specifications(product):
    try:
        stored = json.loads(product.get("specs_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    keys = ("display", "chipset", "ram", "storage", "camera", "battery", "charging")
    specs = {key: str(stored[key]) for key in keys if stored.get(key)}
    if product.get("ram"):
        specs.setdefault("ram", product["ram"])
    if product.get("storage"):
        specs.setdefault("storage", product["storage"])
    return specs


def build_product_structured_data(product, offers):
    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product["title"],
        "url": absolute_url(url_for("product", slug=product["slug"])),
        "description": f"Compare {product['title']} prices from Pakistani mobile retailers on Peengh.",
        "brand": {"@type": "Brand", "name": product["brand"]},
    }
    if product.get("image_url"):
        data["image"] = [absolute_url(product["image_url"])]
    specifications = load_product_specifications(product)
    if specifications:
        data["additionalProperty"] = [
            {
                "@type": "PropertyValue",
                "name": key.replace("_", " ").title(),
                "value": value,
            }
            for key, value in specifications.items()
        ]

    summary = summarize_offers(offers, product.get("price_pta_status"))
    available_offers = summary["offers"]
    if available_offers:
        data["offers"] = {
            "@type": "AggregateOffer",
            "priceCurrency": "PKR",
            "lowPrice": summary["lowest_price"],
            "highPrice": summary["highest_price"],
            "offerCount": summary["price_offer_count"],
            "offers": [
                {
                    "@type": "Offer",
                    "url": offer["url"],
                    "priceCurrency": "PKR",
                    "price": offer["price"],
                    "description": pta_label(offer.get("pta_status")),
                    "availability": "https://schema.org/InStock",
                    **({
                        "itemCondition": "https://schema.org/{}".format({
                            "new": "NewCondition",
                            "used": "UsedCondition",
                            "refurbished": "RefurbishedCondition",
                        }[offer["condition"]])
                    } if offer["condition"] in {"new", "used", "refurbished"} else {}),
                    "seller": {"@type": "Organization", "name": offer["retailer_name"]},
                }
                for offer in available_offers
            ],
        }
    return data


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

@app.teardown_appcontext
def close_db(exception):
    db = g.pop("_database", None)
    if db is not None:
        db.close()


def get_db_conn():
    if "_database" not in g:
        g._database = get_db()
    return g._database


def enrich_products_with_images(products):
    """Resolve all exact-model images so templates can retry failed sources."""
    for p in products:
        stored_image = p.get("image_url") or ""
        if not is_usable_product_image(stored_image):
            stored_image = ""
            p["image_url"] = ""
        resolved = resolve_image(p["title"], p["brand"], p.get("storage"))
        fallbacks = []
        if resolved and resolved.get("image_url"):
            p["image_url"] = resolved["image_url"]
            p["image_source"] = resolved.get("source", "")
            p["image_source_url"] = resolved.get("source_url", "")
            p["image_verified"] = resolved.get("is_verified", 0)
            fallbacks = resolved.get("fallback_urls", [])
        if stored_image and stored_image != p.get("image_url") and stored_image not in fallbacks:
            fallbacks.append(stored_image)
        p["image_fallbacks"] = fallbacks
    return products


# ---------------------------------------------------------------------------
# Context processor — makes helpers available in all templates
# ---------------------------------------------------------------------------

def versioned_static(filename):
    path = os.path.join(app.static_folder, filename)
    version = int(os.path.getmtime(path)) if os.path.isfile(path) else 0
    return url_for("static", filename=filename, v=version)


@app.context_processor
def inject_helpers():
    return {
        "human_time_ago": human_time_ago,
        "now": datetime.utcnow(),
        "product_placeholder": url_for("static", filename="images/product-placeholder.svg"),
        "absolute_url": absolute_url,
        "pta_label": pta_label,
        "versioned_static": versioned_static,
    }


# ---------------------------------------------------------------------------
# Home
# ---------------------------------------------------------------------------

HOMEPAGE_BRANDS = ("Apple", "Samsung", "Xiaomi", "Infinix", "Tecno", "Itel", "Realme", "Vivo", "Honor", "Huawei")
LOCAL_BRAND_IMAGES = {
    "Apple": "/static/images/products/apple-iphone-15.jpg",
    "Samsung": "/static/images/phones/samsung-s24-ultra.png",
    "Xiaomi": "/static/images/phones/xiaomi-redmi-note-13-pro.png",
    "Infinix": "/static/images/phones/infinix-note-40-pro.png",
    "Realme": "/static/images/phones/realme-12-pro-plus.png",
    "Vivo": "/static/images/products/vivo-x200-pro.webp",
    "Honor": "/static/images/products/honor-magic-7-pro.avif",
    "Huawei": "/static/images/products/huawei-mate-70-pro-plus.png",
}


def build_price_history_context(rows, current_price):
    records = sorted(
        ({"date": str(row["date"]), "price": int(row["price"])} for row in rows),
        key=lambda row: row["date"],
    )
    if not records:
        return {
            "records": 0,
            "has_chart": False,
            "coverage_label": "Daily price history",
            "date_label": "No daily records yet",
        }

    prices = [row["price"] for row in records]
    first = datetime.strptime(records[0]["date"], "%Y-%m-%d")
    last = datetime.strptime(records[-1]["date"], "%Y-%m-%d")
    average = round(sum(prices) / len(prices))
    lowest = min(prices)
    highest = max(prices)
    price_range = highest - lowest
    points = []
    for index, price in enumerate(prices):
        x = index / (len(prices) - 1) * 1000 if len(prices) > 1 else 500
        y = 250 - (price - lowest) / price_range * 200 if price_range else 150
        points.append(f"{x:.1f},{y:.1f}")

    difference = round((current_price - average) / average * 100, 1) if average else 0
    date_label = (
        first.strftime("%d %b %Y") if first == last
        else f"{first.strftime('%d %b %Y')} — {last.strftime('%d %b %Y')}"
    )
    return {
        "records": len(records),
        "has_chart": len(records) > 1 and price_range > 0,
        "points": " ".join(points),
        "area_points": f"0,300 {' '.join(points)} 1000,300",
        "lowest": lowest,
        "highest": highest,
        "average": average,
        "latest": prices[-1],
        "difference": abs(difference),
        "trend": "below" if difference < 0 else "above" if difference > 0 else "at",
        "date_label": date_label,
        "coverage_label": "Daily price history",
        "first_date": first.strftime("%d %b"),
        "last_date": last.strftime("%d %b"),
    }


@app.route("/")
def home():
    conn = get_db_conn()

    popular = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url,
               p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count,
               p.view_count, p.storage, p.ram, {APPROVED_STORE_COUNT_SQL} AS store_count
        FROM products p
        WHERE {PRICED_PRODUCT_SQL} AND p.device_category='smartphones'
          AND p.price_pta_status='approved' AND {APPROVED_STORE_COUNT_SQL} >= 3
        ORDER BY p.view_count DESC, p.created_at DESC, p.id
    """).fetchall()
    # Keep popular models visible at different price points.
    trending = []
    for low, high, count in [(0,50000,2),(50000,100000,2),(100000,250000,2),(250000,float("inf"),2)]:
        trending.extend([p for p in popular if low < p["lowest_price"] <= high][:count])
    ids = {p["id"] for p in trending}
    trending.extend([p for p in popular if p["id"] not in ids][:8-len(trending)])
    trending = enrich_products_with_images([dict(r) for r in trending])
    # One current price per retailer within the displayed PTA group.
    for item in trending:
        item["stores"] = conn.execute("""
            SELECT r.name, MIN(o.price) AS price FROM offers o
            JOIN retailers r ON r.id=o.retailer_id
            WHERE o.product_id=? AND o.price>0 AND o.in_stock=1
              AND COALESCE(NULLIF(o.pta_status,''),'unknown')=?
            GROUP BY r.id ORDER BY price, r.name
        """, (item["id"], item["price_pta_status"])).fetchall()
        if item["stores"]:
            item["lowest_price"] = item["stores"][0]["price"]
            item["highest_price"] = item["stores"][-1]["price"]
    featured = max(trending, key=lambda p: p["view_count"], default=None)
    if featured:
        featured["model_name"] = standard_model_name(featured["title"], featured["brand"])

    focus = request.args.get("focus","camera")
    focuses = {"camera":"Camera","performance":"Gaming","battery":"Battery","value":"Value"}
    if focus not in focuses:
        focus = "camera"
    budget = request.args.get("budget", type=int)
    if budget not in dict(BUDGET_OPTIONS):
        budget = None
    prefs = parse_preferences(MultiDict())
    prefs.update(pta="approved", priorities=[] if focus=="value" else [focus],
                 brand="any", storage=None, use="everyday")
    prefs["budget_min"], prefs["budget_max"] = BUDGET_RANGES.get(budget,(None,None))
    candidates = [dict(r) for r in conn.execute(f"""
        SELECT p.*, MIN(o.price) AS approved_price FROM products p
        JOIN offers o ON o.product_id=p.id
        WHERE p.device_category='smartphones' AND {PRICED_PRODUCT_SQL}
          AND o.pta_status='approved' AND o.price>0 AND o.in_stock=1
          AND {APPROVED_STORE_COUNT_SQL} >= 3
        GROUP BY p.id
    """)]
    ranked = rank_phones(candidates, prefs, limit=max(1,len(candidates)))["all"]
    if focus == "value":
        # Prefer lower prices among models with substantial specification coverage.
        ranked = [p for p in ranked if p.get("ram") and p.get("storage") and p.get("specs_json") not in (None, "", "{}")]
        ranked.sort(key=lambda p: -(p["score"] / (p["price"] ** 0.5)))
    else:
        ranked = [p for p in ranked if not p["cautions"]]
    selected = ranked[:3]
    if budget is None:
        selected = []
        for low, high in [(0,50000),(50000,100000),(100000,250000)]:
            match = next((p for p in ranked if low < p["price"] <= high), None)
            if match:
                selected.append(match)
        selected.extend([p for p in ranked if p not in selected][:3-len(selected)])
    picks = enrich_products_with_images(selected)
    for p in picks:
        metrics = _metrics(p)
        p["highlight"] = p["reasons"][-1] if len(p["reasons"])>1 else "Listed specifications available"
        p["tier"] = ("Up to Rs 50k" if p["price"]<=50000 else "Rs 50k–100k" if p["price"]<=100000
                     else "Rs 100k–250k" if p["price"]<=250000 else "Above Rs 250k")
        p["tradeoff"] = {"camera":"Megapixels alone cannot predict low-light quality.",
            "performance":"Check sustained frame rates for your favourite games.",
            "battery":"Screen brightness and network use affect battery life.",
            "value":"Check software support and warranty before buying."}[focus]
        for field, label in [("storage","storage"),("ram","RAM")]:
            capacity = metrics[field]
            other = next((q for q in picks if q["price"]<=p["price"] and _metrics(q)[field]>capacity),None)
            if capacity and other:
                p["tradeoff"] = f'{capacity}GB {label}. A cheaper or equal-priced pick offers {_metrics(other)[field]}GB.'
                break

    excluded_ids = [p["id"] for p in trending + picks]
    exclusion_sql = ""
    if excluded_ids:
        exclusion_sql = f"AND p.id NOT IN ({','.join('?' for _ in excluded_ids)})"
    price_gaps = conn.execute(f"""
        WITH store_prices AS (
            SELECT product_id, retailer_id, pta_status, MIN(price) AS price
            FROM offers WHERE in_stock=1 AND price>0 AND pta_status IN ('approved','non_pta')
            GROUP BY product_id, retailer_id, pta_status
        )
        SELECT p.id,p.title,p.brand,p.slug,p.image_url,p.storage,p.price_pta_status,
               MIN(s.price) AS lowest_price, MAX(s.price) AS highest_price,
               MAX(s.price)-MIN(s.price) AS savings
        FROM products p JOIN store_prices s ON s.product_id=p.id AND s.pta_status=p.price_pta_status
        WHERE {PRICED_PRODUCT_SQL} {exclusion_sql}
        GROUP BY p.id HAVING COUNT(*)>=2 AND MAX(s.price)>MIN(s.price)
        ORDER BY savings DESC,p.id LIMIT 6
    """, excluded_ids).fetchall()
    price_gaps = enrich_products_with_images([dict(r) for r in price_gaps])

    # Historical changes use the exact same variant and approved PTA status.
    drops = conn.execute(f"""
        WITH latest AS (
          SELECT MAX(date) AS checked FROM price_history WHERE pta_status='approved'
            AND price>0 AND date BETWEEN date('now','-3 days') AND date('now')
        ), prior AS (
          SELECT product_id, MIN(price) AS previous, date AS baseline FROM price_history
          WHERE date=date((SELECT checked FROM latest),'-7 days') AND pta_status='approved' AND price>0 GROUP BY product_id
        ), current_prices AS (
          SELECT product_id, MIN(price) AS current_price FROM offers
          WHERE in_stock=1 AND price>0 AND pta_status='approved' GROUP BY product_id
        )
        SELECT p.title,p.slug,p.image_url,p.brand,p.storage,p.id,previous,current_price,
               previous-current_price AS drop_amount, baseline,(SELECT checked FROM latest) AS checked
        FROM products p JOIN prior ON prior.product_id=p.id JOIN current_prices c ON c.product_id=p.id
        WHERE {PRICED_PRODUCT_SQL} AND p.device_category='smartphones'
          AND p.price_pta_status='approved' AND previous>current_price AND current_price=(
          SELECT MIN(ph.price) FROM price_history ph WHERE ph.product_id=p.id AND ph.pta_status='approved'
            AND ph.date=(SELECT checked FROM latest) AND ph.price>0)
        ORDER BY drop_amount DESC,p.id LIMIT 3
    """).fetchall()
    drops = enrich_products_with_images([dict(r) for r in drops])
    pairs = []
    for low, high in [(0,50000),(50000,100000),(100000,250000)]:
        pool = [p for p in popular if low < p["lowest_price"] <= high]
        if pool:
            left = pool[0]
            options = [p for p in pool if p["brand"]!=left["brand"] and abs(p["lowest_price"]-left["lowest_price"])<=left["lowest_price"]*.2]
            if options:
                pairs.append((left,options[0]))
    latest_scrape = conn.execute("""
        SELECT MAX(scraped_at) FROM offers WHERE in_stock = 1 AND price > 0
    """).fetchone()[0]

    history_product = None
    history_rows = []
    history_score = None
    requested = request.args.get("history")
    history_pool = [p for p in trending + picks if p["slug"] == requested] or trending
    for product in history_pool:
        rows = conn.execute("""
            SELECT date, MIN(price) AS price
            FROM price_history
            WHERE product_id = ? AND pta_status = ? AND price > 0
              AND date BETWEEN date('now', '-29 days') AND date('now')
            GROUP BY date ORDER BY date
        """, (product["id"], "approved")).fetchall()
        prices = [row["price"] for row in rows]
        score = (
            sum(current != previous for previous, current in zip(prices, prices[1:])),
            len(set(prices)),
            len(prices),
        )
        if history_score is None or score > history_score:
            history_product = dict(product, price_pta_status="approved", lowest_price=product.get("price", product["lowest_price"]))
            history_rows = rows
            history_score = score
    price_context = build_price_history_context(
        history_rows, history_product["lowest_price"] if history_product else 0
    )

    if price_context["records"]:
        price_context["recent"] = history_rows[-1]["date"] >= (datetime.now(timezone.utc).date() - timedelta(days=3)).isoformat()
    brands = []
    for brand_name in HOMEPAGE_BRANDS:
        count = conn.execute(f"""
            SELECT COUNT(*) FROM products p WHERE p.brand = ? AND {PRICED_PRODUCT_SQL}
        """, (brand_name,)).fetchone()[0]
        brands.append({"brand":brand_name, "count":count})
    stats = conn.execute(f"""
        SELECT
            (SELECT COUNT(*) FROM products p WHERE {PRICED_PRODUCT_SQL}) AS products,
            (SELECT COUNT(DISTINCT retailer_id) FROM offers
             WHERE in_stock = 1 AND price > 0) AS retailers,
            (SELECT COUNT(*) FROM products p
             WHERE {PRICED_PRODUCT_SQL} AND (SELECT COUNT(DISTINCT o.retailer_id) FROM offers o WHERE o.product_id=p.id AND o.price>0 AND o.in_stock=1 AND o.pta_status=p.price_pta_status AND o.pta_status IN ('approved','non_pta')) >= 2) AS multi_store_phones
    """).fetchone()

    conn.close()
    g.pop("_database", None)

    return render_template(
        "home.html",
        trending=trending, featured=featured, picks=picks, focuses=focuses,
        focus=focus, budget=budget, budgets=BUDGET_OPTIONS,
        price_gaps=price_gaps, drops=drops, pairs=pairs,
        brands=brands,
        stats=stats,
        price_context=price_context,
        history_product=history_product,
        last_price_update=format_pkt_timestamp(latest_scrape),
    )


# ---------------------------------------------------------------------------
# Device catalogues
# ---------------------------------------------------------------------------

CATALOGUE_PAGES = {
    None: {
        "title": "Mobile Phone Prices in Pakistan — Compare Stores | Peengh",
        "heading": "All Mobiles",
        "description": "Compare mobile phone prices in Pakistan across trusted retailers. Filter by brand, storage, RAM, and price to find the best deal on Peengh.",
        "singular": "phone",
        "plural": "phones",
    },
    "smartphones": {
        "title": "Smartphone Prices in Pakistan — Compare Stores | Peengh",
        "heading": "Smartphones",
        "description": "Compare smartphone prices in Pakistan across trusted retailers. Filter by brand, storage, RAM, and price on Peengh.",
        "singular": "smartphone",
        "plural": "smartphones",
    },
    "feature_phones": {
        "title": "Feature Phone Prices in Pakistan — Compare Stores | Peengh",
        "heading": "Feature Phones",
        "description": "Compare feature phone and keypad mobile prices in Pakistan across trusted retailers on Peengh.",
        "singular": "feature phone",
        "plural": "feature phones",
    },
}


CATALOGUE_PATHS = {
    None: "/mobiles",
    "smartphones": "/smartphones",
    "feature_phones": "/feature-phones",
}


@app.route("/mobiles")
def category():
    return device_catalogue(None)


@app.route("/smartphones")
def smartphone_category():
    return device_catalogue("smartphones")


@app.route("/feature-phones")
def feature_phone_category():
    return device_catalogue("feature_phones")


def device_catalogue(device_category):
    conn = get_db_conn()
    catalogue_page = CATALOGUE_PAGES[device_category]

    # Query params
    brand_filter = request.args.get("brand", "")
    storage_filter = request.args.get("storage", "")
    ram_filter = request.args.get("ram", "")
    sort = request.args.get("sort", "popular")  # popular, price_low, price_high, newest
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    try:
        min_price = int(request.args["min_price"]) if request.args.get("min_price") else None
        max_price = int(request.args["max_price"]) if request.args.get("max_price") else None
    except ValueError:
        min_price = None
        max_price = None

    # Build query
    where_clauses = [PRICED_PRODUCT_SQL]
    params = []
    category_sql = ""
    filter_params = []
    if device_category:
        where_clauses.append("p.device_category = ?")
        params.append(device_category)
        category_sql = " AND p.device_category = ?"
        filter_params.append(device_category)

    if brand_filter:
        where_clauses.append("p.brand = ?")
        params.append(brand_filter)
    if min_price is not None:
        where_clauses.append("p.lowest_price >= ?")
        params.append(min_price)
    if max_price is not None:
        where_clauses.append("p.lowest_price <= ?")
        params.append(max_price)
    if storage_filter:
        where_clauses.append("p.storage = ?")
        params.append(storage_filter)
    if ram_filter:
        where_clauses.append("p.ram = ?")
        params.append(ram_filter)

    where_sql = " AND ".join(where_clauses)

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM products p WHERE {where_sql}", params,
    ).fetchone()[0]
    per_page = 60
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Sort logic
    order_sql = {
        "price_low": "p.lowest_price ASC",
        "price_high": "p.lowest_price DESC",
        "newest": "p.created_at DESC",
    }.get(sort, "p.view_count DESC, p.created_at DESC")

    # Products
    products = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url,
               p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count, p.storage, p.ram, p.view_count,
               p.device_category
        FROM products p
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?
    """, params + [per_page, offset]).fetchall()
    products = enrich_products_with_images([dict(r) for r in products])

    # Filter options
    all_brands = conn.execute(f"""
        SELECT p.brand, COUNT(*) AS count FROM products p
        WHERE {PRICED_PRODUCT_SQL}{category_sql}
        GROUP BY p.brand ORDER BY count DESC
    """, filter_params).fetchall()
    all_storage = conn.execute(f"""
        SELECT p.storage, COUNT(*) AS count FROM products p
        WHERE {PRICED_PRODUCT_SQL}{category_sql} AND p.storage IS NOT NULL AND p.storage != ''
        GROUP BY p.storage ORDER BY count DESC
    """, filter_params).fetchall()
    all_ram = conn.execute(f"""
        SELECT p.ram, COUNT(*) AS count FROM products p
        WHERE {PRICED_PRODUCT_SQL}{category_sql} AND p.ram GLOB '[0-9]*GB'
          AND CAST(REPLACE(UPPER(p.ram), 'GB', '') AS INTEGER) BETWEEN 1 AND 48
        GROUP BY p.ram ORDER BY count DESC
    """, filter_params).fetchall()
    category_counts = {
        row["device_category"]: row["count"] for row in conn.execute(f"""
            SELECT p.device_category, COUNT(*) AS count FROM products p
            WHERE {PRICED_PRODUCT_SQL}
            GROUP BY p.device_category
        """).fetchall()
    }
    category_counts[None] = sum(category_counts.values())

    page_args = {
        "brand": brand_filter, "min_price": min_price, "max_price": max_price,
        "storage": storage_filter, "ram": ram_filter, "sort": sort,
    }

    def page_url(number):
        query = {key: value for key, value in page_args.items() if value not in (None, "")}
        query["page"] = number
        return f"{request.path}?{urlencode(query)}"

    page_numbers = range(max(1, page - 2), min(total_pages, page + 2) + 1)
    pagination = {
        "page": page,
        "total_pages": total_pages,
        "total_count": total_count,
        "start": offset + 1 if products else 0,
        "end": offset + len(products),
        "prev_url": page_url(page - 1) if page > 1 else "",
        "next_url": page_url(page + 1) if page < total_pages else "",
        "pages": [
            {"number": number, "url": page_url(number), "current": number == page}
            for number in page_numbers
        ],
    }

    conn.close()
    g.pop("_database", None)

    return render_template(
        "category.html",
        products=[dict(r) for r in products],
        brands=[dict(r) for r in all_brands],
        storage_options=[dict(r) for r in all_storage],
        ram_options=[dict(r) for r in all_ram],
        catalogue_page=catalogue_page,
        pagination=pagination,
        category_url=CATALOGUE_PATHS[device_category],
        catalogue_tabs=[
            {
                "label": CATALOGUE_PAGES[key]["heading"],
                "url": CATALOGUE_PATHS[key],
                "count": category_counts.get(key, 0),
                "active": key == device_category,
            }
            for key in (None, "smartphones", "feature_phones")
        ],
        filters={
            "brand": brand_filter,
            "min_price": min_price,
            "max_price": max_price,
            "storage": storage_filter,
            "ram": ram_filter,
            "sort": sort,
        },
    )


# ---------------------------------------------------------------------------
# Smart Finder
# ---------------------------------------------------------------------------

@app.route("/smart-finder")
def smart_finder():
    preferences = parse_preferences(request.args)
    results = {"all": [], "approved": [], "likely_approved": [], "non_pta": [], "unknown": []}
    if preferences["submitted"]:
        conn = get_db_conn()
        products = [dict(row) for row in conn.execute("""
            SELECT p.*,
                   MIN(CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = 'approved' THEN o.price END) AS approved_price,
                   MIN(CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = 'likely_approved' THEN o.price END) AS likely_approved_price,
                   MIN(CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = 'non_pta' THEN o.price END) AS non_pta_price,
                   MIN(CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = 'unknown' THEN o.price END) AS unknown_price,
                   COUNT(DISTINCT o.retailer_id) AS store_count
            FROM products p
            JOIN offers o ON o.product_id = p.id
            WHERE p.device_category = 'smartphones'
              AND o.in_stock = 1 AND o.price > 0
            GROUP BY p.id
        """).fetchall()]
        conn.close()
        g.pop("_database", None)
        results = rank_phones(products, preferences)
        enriched = {}
        for group in results.values():
            for index, product in enumerate(group):
                if product["id"] not in enriched:
                    enriched[product["id"]] = enrich_products_with_images([product])[0]
                group[index] = enriched[product["id"]]
            if group:
                best = group[0]
                for product in group:
                    product["compare_url"] = None
                    if product["id"] != best["id"]:
                        slug_a, slug_b = sorted((best["slug"], product["slug"]))
                        product["compare_url"] = url_for("compare", slug_a=slug_a, slug_b=slug_b)

    return render_template(
        "smart_finder.html",
        preferences=preferences,
        results=results,
        has_results=any(results.values()),
        budget_options=BUDGET_OPTIONS,
        priority_options=PRIORITY_OPTIONS,
        brand_options=BRAND_OPTIONS,
        use_options=USE_OPTIONS,
    )


# ---------------------------------------------------------------------------
# Product detail
# ---------------------------------------------------------------------------

@app.route("/mobiles/<slug>")
def product(slug):
    conn = get_db_conn()

    # Product
    product_row = conn.execute("""
        SELECT * FROM products WHERE slug = ?
    """, (slug,)).fetchone()

    if not product_row:
        conn.close()
        g.pop("_database", None)
        return render_template("404.html"), 404

    product = dict(product_row)

    # Increment view count
    conn.execute("UPDATE products SET view_count = view_count + 1 WHERE id = ?", (product["id"],))
    conn.commit()

    # Offers with retailer info
    offers = conn.execute("""
        SELECT o.*, r.name AS retailer_name, r.slug AS retailer_slug, r.domain
        FROM offers o
        JOIN retailers r ON o.retailer_id = r.id
        WHERE o.product_id = ?
        ORDER BY o.in_stock DESC,
                 CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = ? THEN 0 ELSE 1 END,
                 o.price ASC
    """, (product["id"], product.get("price_pta_status"))).fetchall()

    # Check if any price is stale (> 1 hour)
    stale_threshold = datetime.now(timezone.utc) - timedelta(hours=1)
    has_stale = any(
        parse_timestamp(o["last_checked"]) < stale_threshold
        for o in offers if o["last_checked"]
    )

    # Queue refresh if stale and not recently refreshed
    if has_stale:
        recent_job = conn.execute("""
            SELECT * FROM jobs
            WHERE product_id = ? AND status = 'pending'
              AND created_at > datetime('now', '-45 minutes')
            LIMIT 1
        """, (product["id"],)).fetchone()
        if not recent_job:
            conn.execute("INSERT INTO jobs (product_id, status) VALUES (?, 'pending')", (product["id"],))
            conn.commit()

    # Price history for chart (last 30 days)
    history = conn.execute("""
        SELECT ph.*, r.name AS retailer_name, r.slug AS retailer_slug
        FROM price_history ph
        JOIN retailers r ON ph.retailer_id = r.id
        WHERE ph.product_id = ? AND ph.date >= date('now', '-30 days')
          AND COALESCE(NULLIF(ph.pta_status, ''), 'unknown') = ?
        ORDER BY ph.date ASC
    """, (product["id"], product.get("price_pta_status"))).fetchall()

    product = enrich_products_with_images([product])[0]

    # Similar phones — same brand, different model, closest price
    similar = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url, p.lowest_price,
               p.price_pta_status, p.price_offer_count
        FROM products p
        WHERE {PRICED_PRODUCT_SQL} AND p.brand = ? AND p.id != ?
          AND p.price_pta_status = ?
        ORDER BY ABS(p.lowest_price - ?) ASC
        LIMIT 6
    """, (
        product["brand"], product["id"], product.get("price_pta_status"),
        product.get("lowest_price", 0) or 0,
    )).fetchall()
    similar = enrich_products_with_images([dict(r) for r in similar])

    previous_product = None
    next_product = None
    segment = price_segment(product.get("lowest_price"))
    if segment and product_type(product["title"]) == "phone":
        lower_bound, upper_bound = segment_bounds(segment)
        comparison_where = [PRICED_PRODUCT_SQL, ACCESSORY_TITLE_SQL, "p.price_pta_status = ?"]
        comparison_params = [product.get("price_pta_status")]
        if lower_bound is not None:
            comparison_where.append("p.lowest_price >= ?")
            comparison_params.append(lower_bound)
        if upper_bound is not None:
            comparison_where.append("p.lowest_price <= ?")
            comparison_params.append(upper_bound)
        comparison_select = f"""
            SELECT p.id, p.title, p.brand, p.slug, p.lowest_price,
                   p.price_pta_status, p.price_offer_count
            FROM products p
            WHERE {{where_sql}}
        """
        previous_product = conn.execute(
            comparison_select.format(where_sql=" AND ".join(
                comparison_where + [
                    "(p.lowest_price < ? OR (p.lowest_price = ? AND p.id < ?))"
                ]
            )) + " ORDER BY p.lowest_price DESC, p.id DESC LIMIT 1",
            comparison_params + [product["lowest_price"], product["lowest_price"], product["id"]],
        ).fetchone()
        next_product = conn.execute(
            comparison_select.format(where_sql=" AND ".join(
                comparison_where + [
                    "(p.lowest_price > ? OR (p.lowest_price = ? AND p.id > ?))"
                ]
            )) + " ORDER BY p.lowest_price ASC, p.id ASC LIMIT 1",
            comparison_params + [product["lowest_price"], product["lowest_price"], product["id"]],
        ).fetchone()

    comparison = build_comparison_context(product, previous_product, next_product)
    for item in comparison["items"]:
        item["compare_url"] = url_for(
            "compare", slug_a=item["slug_a"], slug_b=item["slug_b"]
        )
    alternative = comparison["primary"]

    conn.close()
    g.pop("_database", None)

    # Format history for Chart.js
    history_rows = [dict(row) for row in history]
    history_by_retailer = {}
    for h in history_rows:
        key = h["retailer_name"]
        if key not in history_by_retailer:
            history_by_retailer[key] = []
        history_by_retailer[key].append({
            "date": h["date"],
            "price": h["price"],
        })

    offer_dicts = annotate_offers(
        [dict(o) for o in offers], product.get("price_pta_status")
    )
    store_count = product.get("price_offer_count", 0)
    primary_offer = next((offer for offer in offer_dicts if offer.get("is_lowest")), None)
    specifications = load_product_specifications(product)
    summary = build_summary_context(product, offer_dicts, alternative)
    faqs = build_product_faqs(product, specifications, offer_dicts, history_rows)
    return render_template(
        "product.html",
        product=product,
        offers=offer_dicts,
        similar=[dict(s) for s in similar],
        history_json=json.dumps(history_by_retailer),
        has_stale=has_stale,
        store_count=store_count,
        primary_offer=primary_offer,
        specifications=specifications,
        summary=summary,
        comparison=comparison,
        faqs=faqs,
        faq_structured_data=build_faq_structured_data(faqs),
        structured_data=build_product_structured_data(product, offer_dicts),
    )


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------

@app.route("/compare/<slug_a>-vs-<slug_b>")
def compare(slug_a, slug_b):
    canonical_a, canonical_b = sorted((slug_a, slug_b))
    if (slug_a, slug_b) != (canonical_a, canonical_b):
        return redirect(url_for(
            "compare", slug_a=canonical_a, slug_b=canonical_b
        ), code=301)

    conn = get_db_conn()
    rows = conn.execute(f"""
        SELECT p.* FROM products p
        WHERE p.slug IN (?, ?) AND {PRICED_PRODUCT_SQL}
        ORDER BY CASE WHEN p.slug = ? THEN 0 ELSE 1 END
    """, (canonical_a, canonical_b, canonical_a)).fetchall()

    if len(rows) < 2:
        conn.close()
        g.pop("_database", None)
        return render_template("404.html"), 404

    products = [dict(r) for r in rows]
    products = enrich_products_with_images(products)

    product_offers = {}
    status_sets = []
    for p in products:
        offers = conn.execute("""
            SELECT o.*, r.name AS retailer_name, r.slug AS retailer_slug
            FROM offers o
            JOIN retailers r ON o.retailer_id = r.id
            WHERE o.product_id = ?
            ORDER BY o.in_stock DESC, o.price ASC
        """, (p["id"],)).fetchall()
        product_offers[p["id"]] = [dict(o) for o in offers]
        status_sets.append({
            normalize_pta_status(offer.get("pta_status"))
            for offer in available_offers(product_offers[p["id"]])
        })

    common_statuses = set.intersection(*status_sets)
    comparison_status = next(
        (status for status in PTA_PRIORITY if status in common_statuses), None
    )
    for p in products:
        if comparison_status:
            summary = summarize_offers(product_offers[p["id"]], comparison_status)
        else:
            summary = {
                "lowest_price": 0, "highest_price": 0,
                "price_pta_status": "unknown", "price_offer_count": 0, "offers": [],
            }
        p.update({key: value for key, value in summary.items() if key != "offers"})
        p["offers"] = annotate_offers(summary["offers"], comparison_status)

    conn.close()
    g.pop("_database", None)

    return render_template(
        "compare.html", products=products, comparison_status=comparison_status
    )


# ---------------------------------------------------------------------------
# Brand page
# ---------------------------------------------------------------------------

@app.route("/brands/<brand>")
def brand_page(brand):
    conn = get_db_conn()

    products = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url,
               p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count, p.storage, p.ram
        FROM products p
        WHERE p.brand = ? AND {PRICED_PRODUCT_SQL}
    """, (brand,)).fetchall()
    products = enrich_products_with_images([dict(r) for r in products])
    products.sort(key=newest_first_sort_key)

    conn.close()
    g.pop("_database", None)

    return render_template("brand.html", brand=brand, products=products)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def model_filter(query):
    tokens = re.findall(r"[^_\W]+", query.lower())[:12]
    if not tokens:
        return "0", []
    field = "lower(replace(replace(p.brand || ' ' || p.title,' ',''),'-',''))"
    return " AND ".join([field + " LIKE ?"] * len(tokens)), ["%" + t + "%" for t in tokens]


@app.get("/api/saved-phones")
def saved_phones():
    ids = [n for n in request.args.getlist("id",type=int)[:20] if 0<n<2**63]
    if not ids:
        return jsonify([])
    marks = ",".join("?" for _ in ids)
    rows = get_db_conn().execute(f"""
        SELECT p.id,p.title,p.slug,o.pta_status,MIN(o.price) AS price
        FROM products p JOIN offers o ON p.id=o.product_id
        WHERE p.id IN ({marks}) AND o.in_stock=1 AND o.price>0
          AND o.pta_status IN ('approved','non_pta')
        GROUP BY p.id,o.pta_status
    """,ids).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/compare")
def choose_compare():
    conn = get_db_conn()
    items = conn.execute(f"""SELECT p.slug,p.title FROM products p
        WHERE {PRICED_PRODUCT_SQL} ORDER BY p.view_count DESC,p.title""").fetchall()
    selected = []
    for key in ("first", "second"):
        term = request.args.get(key,"").strip()
        match = next((p for p in items if term in (p["slug"],p["title"])),None)
        if not match and term:
            match = next((p for p in items if term.lower() in p["title"].lower()),None)
        selected.append(match["slug"] if match else "")
    if all(selected) and selected[0]!=selected[1] and request.args.get("go")=="1":
        a,b = sorted(selected)
        return redirect(url_for("compare",slug_a=a,slug_b=b))
    return render_template("choose_compare.html",items=items,selected=selected,
                           invalid=request.args.get("go") == "1")


@app.route("/search")
def search():
    q = request.args.get("q", "").strip()
    if not q or len(q) < 2:
        return render_template("search_results.html", q=q, results=[])

    conn = get_db_conn()

    if re.search(r"\b(?:under|below|budget|hazar|hazaar|lakhs?|lacs?)\b|\d\s*k\b", q, re.I):
        needs = re.sub(r"(?<=\d)\s*haza{1,2}r\b", "k", q, flags=re.I)
        return redirect(url_for("smart_finder", needs=needs, submitted=1))
    pair = re.split(r"\s+(?:vs\.?|versus)\s+", q, maxsplit=1, flags=re.I)
    if len(pair)==2:
        return redirect(url_for("choose_compare", first=pair[0], second=pair[1]))
    where_sql, params = model_filter(q)

    results = conn.execute(f"""
        SELECT DISTINCT p.id, p.title, p.brand, p.slug, p.image_url,
                        p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count, p.storage, p.ram
        FROM products p
        WHERE {PRICED_PRODUCT_SQL} AND ({where_sql})
        ORDER BY
            CASE WHEN p.title LIKE ? THEN 0 ELSE 1 END,
            p.view_count DESC,
            p.created_at DESC
        LIMIT 30
    """, params + [f"%{q}%"]).fetchall()
    results = enrich_products_with_images([dict(r) for r in results])

    conn.close()
    g.pop("_database", None)

    return render_template("search_results.html", q=q, results=results)


# ---------------------------------------------------------------------------
# API: Live search suggestions (HTMX)
# ---------------------------------------------------------------------------

@app.route("/api/search-suggestions")
def search_suggestions():
    q = request.args.get("q", "").strip()
    if not q or len(q) < 2:
        return ""

    conn = get_db_conn()

    where_sql, params = model_filter(q)
    results = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url, p.lowest_price,
               p.price_pta_status, p.price_offer_count, p.storage
        FROM products p
        WHERE {PRICED_PRODUCT_SQL} AND ({where_sql})
        ORDER BY
            CASE WHEN p.title LIKE ? THEN 0 ELSE 1 END,
            p.view_count DESC
        LIMIT 8
    """, params + [f"%{q}%"]).fetchall()
    results = enrich_products_with_images([dict(r) for r in results])

    conn.close()
    g.pop("_database", None)

    return render_template("partials/search_suggestions.html", results=results, q=q)


# ---------------------------------------------------------------------------
# API: Refresh price on product page (HTMX)
# ---------------------------------------------------------------------------

@app.route("/api/refresh-price/<int:product_id>", methods=["POST"])
def refresh_price(product_id):
    """Trigger or poll for a price refresh."""
    from scrapers.utils import check_price as _check_price

    conn = get_db_conn()

    # Get product and its offers
    product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not product:
        conn.close()
        g.pop("_database", None)
        return "Product not found", 404

    offers = conn.execute("""
        SELECT o.*, r.slug AS retailer_slug
        FROM offers o
        JOIN retailers r ON o.retailer_id = r.id
        WHERE o.product_id = ?
    """, (product_id,)).fetchall()

    refresh_window = f"-{config.MIN_REFRESH_INTERVAL} minutes"
    recent_job = conn.execute("""
        SELECT * FROM jobs
        WHERE product_id = ? AND status = 'completed'
          AND completed_at > datetime('now', ?)
        LIMIT 1
    """, (product_id, refresh_window)).fetchone()

    if not recent_job:
        image_result = None
        for offer in offers:
            slug = offer["retailer_slug"]
            url = offer["url"]
            try:
                result = _check_price(slug, url)
                if result.get("error") or not result.get("price"):
                    continue
                offer_title = result.get("title") or offer["title"]
                pta_status = classify_pta_status(offer_title, offer["retailer_slug"])
                conn.execute("""
                    UPDATE offers
                    SET price = ?, in_stock = ?, last_checked = CURRENT_TIMESTAMP,
                        title = COALESCE(?, title), pta_status = ?, warranty = ?, condition = ?
                    WHERE id = ?
                """, (result["price"], result.get("in_stock", True),
                      result.get("title"), pta_status,
                      classify_warranty(offer_title), classify_condition(offer_title),
                      offer["id"]))
                conn.execute("""
                    INSERT INTO price_history
                        (product_id, retailer_id, offer_id, pta_status, price, date)
                    VALUES (?, ?, ?, ?, ?, date('now'))
                    ON CONFLICT(product_id, retailer_id, date) DO UPDATE SET
                        offer_id = excluded.offer_id,
                        pta_status = excluded.pta_status,
                        price = excluded.price
                """, (product_id, offer["retailer_id"], offer["id"], pta_status, result["price"]))
                if image_result is None and result.get("image_url"):
                    image_result = (offer, result)
            except Exception as e:
                print(f"Refresh failed for {slug}: {e}")

        conn.execute("""
            INSERT INTO jobs (product_id, status, completed_at)
            VALUES (?, 'completed', CURRENT_TIMESTAMP)
        """, (product_id,))
        conn.commit()
        _update_product_prices(conn, product_id)

        if image_result:
            offer, result = image_result
            save_scraped_image(
                brand=product["brand"],
                title=result.get("title") or product["title"],
                image_url=result["image_url"],
                source=offer["retailer_slug"],
                source_url=offer["url"],
            )
            conn.execute("""
                UPDATE products SET image_url = ?
                WHERE id = ? AND (image_url IS NULL OR image_url = '')
            """, (result["image_url"], product_id))
            conn.commit()

    product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    offers = conn.execute("""
        SELECT o.*, r.name AS retailer_name, r.slug AS retailer_slug, r.domain
        FROM offers o
        JOIN retailers r ON o.retailer_id = r.id
        WHERE o.product_id = ?
        ORDER BY o.in_stock DESC,
                 CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = ? THEN 0 ELSE 1 END,
                 o.price ASC
    """, (product_id, product["price_pta_status"])).fetchall()

    conn.close()
    g.pop("_database", None)

    offer_dicts = annotate_offers([dict(o) for o in offers], product["price_pta_status"])
    return render_template(
        "partials/price_table.html", offers=offer_dicts,
        price_pta_status=product["price_pta_status"],
    )


def _update_product_prices(conn, product_id):
    refresh_product_price_summary(conn, product_id)
    conn.commit()


# ---------------------------------------------------------------------------
# SEO, health, and static pages
# ---------------------------------------------------------------------------

@app.route("/sitemap.xml")
def sitemap():
    conn = get_db_conn()
    rows = [dict(row) for row in conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.lowest_price, p.price_pta_status, p.updated_at
        FROM products p
        WHERE {PRICED_PRODUCT_SQL}
        ORDER BY p.brand, p.lowest_price, p.slug
    """).fetchall()]
    conn.close()
    g.pop("_database", None)

    entries = []
    seen_paths = set()

    def add_entry(path, updated_at=None):
        if path in seen_paths:
            return
        seen_paths.add(path)
        entries.append((path, updated_at))

    for path in (
        url_for("home"), url_for("smart_finder"), url_for("choose_compare"),
        *CATALOGUE_PATHS.values(), url_for("guides"), url_for("redmi_13_camera_review"),
        url_for("about"), url_for("contact"), url_for("privacy"),
    ):
        add_entry(path)

    by_brand = {}
    by_segment = {}
    for row in rows:
        add_entry(url_for("product", slug=row["slug"]), row["updated_at"])
        by_brand.setdefault((row["brand"], row["price_pta_status"]), []).append(row)
        if product_type(row["title"]) == "phone":
            segment = price_segment(row["lowest_price"])
            by_segment.setdefault((segment, row["price_pta_status"]), []).append(row)

    comparisons = set()
    for (brand, _status), products in by_brand.items():
        add_entry(url_for("brand_page", brand=brand))
        products.sort(key=lambda row: (row["lowest_price"], row["slug"]))
        for first, second in zip(products, products[1:]):
            slug_a, slug_b = sorted((first["slug"], second["slug"]))
            comparisons.add((slug_a, slug_b))

    for products in by_segment.values():
        products.sort(key=lambda row: (row["lowest_price"], row["id"]))
        for first, second in zip(products, products[1:]):
            slug_a, slug_b = sorted((first["slug"], second["slug"]))
            comparisons.add((slug_a, slug_b))

    for slug_a, slug_b in sorted(comparisons):
        add_entry(url_for("compare", slug_a=slug_a, slug_b=slug_b))

    urlset = Element("urlset", {"xmlns": "http://www.sitemaps.org/schemas/sitemap/0.9"})
    for path, updated_at in entries:
        url_element = SubElement(urlset, "url")
        SubElement(url_element, "loc").text = absolute_url(path)
        if updated_at:
            try:
                lastmod = parse_timestamp(updated_at).date().isoformat()
            except (TypeError, ValueError):
                lastmod = None
            if lastmod:
                SubElement(url_element, "lastmod").text = lastmod

    xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(urlset, encoding="unicode")
    response = Response(xml, mimetype="application/xml")
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@app.route("/robots.txt")
def robots():
    content = f"User-agent: *\nAllow: /\n\nSitemap: {absolute_url('/sitemap.xml')}\n"
    return Response(content, mimetype="text/plain")


@app.route("/health")
def health():
    try:
        get_db_conn().execute("SELECT 1").fetchone()
        return jsonify(status="ok")
    except Exception:
        return jsonify(status="unavailable"), 503


@app.route("/guides")
def guides():
    return render_template("guides.html")


@app.route("/guides/redmi-13-camera-review-pakistan-under-50000")
def redmi_13_camera_review():
    return render_template("guide_redmi_13.html")


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/contact")
def contact():
    return render_template("contact.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


# ---------------------------------------------------------------------------
# Dev helper: init DB
# ---------------------------------------------------------------------------

@app.cli.command("init-db")
def init_db_command():
    init_db()
    seed_retailers()
    print("Database initialized.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Ensure DB exists
    if not os.path.exists(config.DATABASE_PATH):
        init_db()
        seed_retailers()
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
