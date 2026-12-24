"""
Peengh — Pakistani Mobile Price Comparison
Flask app with server-rendered Jinja2 templates, HTMX, and Alpine.js.
"""
import os
import re
import json
from datetime import datetime, timedelta, timezone
from buying_pages import PAGES
from reviews import REVIEWS, REVIEW_BY_SLUG, PRODUCT_REVIEW_LINKS
from flask import abort, Flask, Response, render_template, request, jsonify, redirect, url_for, g
from xml.etree.ElementTree import Element, SubElement, tostring
from urllib.parse import urlencode

from catalogue import classify_condition, classify_warranty, newest_first_sort_key, standard_model_name
from database import get_db, init_db, seed_retailers, slugify
from scrapers.utils import human_time_ago, parse_timestamp
from retailer_claims import claim
from matching import family_links
from image_resolver import is_usable_product_image, resolve_image, save_scraped_image
from image_cache import local_retailer_image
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
    model_terms,
    _metrics,
    BRAND_OPTIONS,
    BUDGET_OPTIONS,
    PRIORITY_OPTIONS,
    USE_OPTIONS,
    parse_preferences,
    money_bounds,
    rank_phones,
)
from product_content import (
    ACCESSORY_TITLE_SQL,
    build_comparison_context,
    build_faq_structured_data,
    build_product_faqs,
    build_summary_context,
    price_segment,
    product_seo_metadata,
    product_type,
    segment_bounds,
)
import config
from integrity import prepare, specs, resolve, inspect_offer, memory, qualifiers
from zoneinfo import ZoneInfo

app = Flask(__name__)
# Editorial threshold only. Finder keeps the user's complete eligible result set.
app.config["MIN_PICK_STORES"]=2 if os.getenv("PEENGH_MIN_PICK_STORES")=="2" else 3
app.secret_key = config.SECRET_KEY
app.config["BUYING_PAGES"]=set(os.getenv("PEENGH_BUYING_PAGES","").split(",")) & set(PAGES)

PRICED_PRODUCT_SQL = """
    p.lowest_price > 0
    AND EXISTS (
        SELECT 1 FROM eligible AS available_offer
        WHERE available_offer.product_id = p.id
          AND available_offer.in_stock = 1
          AND available_offer.price > 0
          AND COALESCE(NULLIF(available_offer.pta_status, ''), 'unknown') = p.price_pta_status
    )
"""
CURRENT_STORE_COUNT_SQL = """
    (SELECT COUNT(DISTINCT current_offer.retailer_id)
     FROM eligible AS current_offer
     WHERE current_offer.product_id = p.id
       AND current_offer.in_stock = 1
       AND current_offer.price > 0)
"""
APPROVED_STORE_COUNT_SQL = """
    (SELECT COUNT(DISTINCT approved_offer.retailer_id)
     FROM eligible AS approved_offer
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
        parsed = parse_timestamp(value).astimezone(ZoneInfo("Asia/Karachi"))
    except (TypeError, ValueError):
        return ""
    return f"{parsed.day} {parsed:%b %Y, %H:%M} PKT"


@app.before_request
def redirect_pk_domains():
    host = request.host.split(":", 1)[0].lower().rstrip(".")
    if host in {"peengh.pk", "www.peengh.pk"}:
        return redirect(absolute_url(request.full_path.rstrip("?")), code=301)


def load_product_specifications(product):
    return product.get("resolved") or specs(product)


def build_product_structured_data(product, offers):
    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product["title"],
        "url": absolute_url(url_for("product", slug=product["slug"])),
        "description": product_seo_metadata(product)["seo_description"],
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
    if available_offers and all(o.get("evidence")=="exact" for o in available_offers):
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
        if request.endpoint not in ("refresh_price","health"):
            if request.endpoint=="compare":
                prepare(g._database,slugs=(request.view_args["slug_a"],request.view_args["slug_b"]))
            elif request.endpoint=="search_suggestions":
                prepare(g._database,search=request.args.get("q",""))
            else:
                prepare(g._database)
    return g._database


def enrich_products_with_images(products):
    """Resolve all exact-model images so templates can retry failed sources."""
    for p in products:
        if "specs_json" in p:
            resolve(p)
        stored_image = local_retailer_image(p.get("image_url") or "")
        p["image_url"] = stored_image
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
        "now": datetime.now(timezone.utc),
        "product_placeholder": url_for("static", filename="images/product-placeholder.svg"),
        "absolute_url": absolute_url,
        "pta_label": pta_label,
        "versioned_static": versioned_static,
        "reviews": REVIEWS,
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
    lows={}
    for row in rows:
        if row["price"] and row["price"]>0:
            day=str(row["date"])
            lows[day]=min(lows.get(day,row["price"]),row["price"])
    records = sorted(
        ({"date": day, "price": int(price)} for day,price in lows.items()),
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
        x = (datetime.fromisoformat(records[index]["date"])-first).days / (last-first).days * 1000 if last>first else 500
        y = 250 - (price - lowest) / price_range * 200 if price_range else 150
        points.append(f"{x:.1f},{y:.1f}")

    segments=[]
    for index,point in enumerate(points):
        if not index or (datetime.fromisoformat(records[index]["date"])-datetime.fromisoformat(records[index-1]["date"])).days!=1:
            segments.append([])
        segments[-1].append(point)
    difference = round((current_price - average) / average * 100, 1) if average else 0
    date_label = (
        first.strftime("%d %b %Y") if first == last
        else f"{first.strftime('%d %b %Y')} — {last.strftime('%d %b %Y')}"
    )
    return {
        "records": len(records),
        "has_chart": len(records) > 1 and price_range > 0,
        "points": " ".join(points),
        "segments":[dict(points=" ".join(group),start=group[0].split(",")[0],end=group[-1].split(",")[0],
                         y=group[0].split(",")[1],single=len(group)==1) for group in segments],
        "area_points": f"0,300 {' '.join(points)} 1000,300",
        "lowest": lowest,
        "highest": highest,
        "average": average,
        "above_low": round(100*(current_price-lowest)/lowest,1),
        "movement":prices[-1]-prices[-2] if len(prices)>1 else None,
        "recent":(datetime.now(ZoneInfo("Asia/Karachi")).date()-last.date()).days in range(4),
        "latest": prices[-1],
        "difference": abs(difference),
        "trend": "below" if difference < 0 else "above" if difference > 0 else "at",
        "date_label": date_label,
        "coverage_label": "Daily price history",
        "first_date": first.strftime("%d %b"),
        "last_date": last.strftime("%d %b"),
    }


def recommend(conn, prefs, minimum=1):
    products = [dict(r) for r in conn.execute("""
        SELECT p.*, 1 AS memory_checked, MAX(CASE WHEN s.pta_status='approved' THEN s.low END) approved_price,
          MAX(CASE WHEN s.pta_status='likely_approved' THEN s.low END) likely_approved_price,
          MAX(CASE WHEN s.pta_status='non_pta' THEN s.low END) non_pta_price,
          MAX(CASE WHEN s.pta_status='unknown' THEN s.low END) unknown_price,
          MAX(CASE WHEN s.pta_status='approved' THEN s.stores END) store_count,
          group_concat(CASE WHEN s.exact THEN s.pta_status END) verified_groups
        FROM listed p JOIN summaries s ON p.id=s.product_id
        WHERE p.device_category='smartphones' AND s.stores>=?
          AND (?=0 OR EXISTS (
            SELECT 1 FROM eligible e WHERE e.product_id=p.id AND e.pta_status=s.pta_status
            AND e.price=s.low AND fits_memory(e.title,?,?)
          ))
        GROUP BY p.id
    """,(minimum,int(bool(prefs.get("ram") or prefs.get("storage"))),
         prefs.get("ram"),prefs.get("storage")))]
    results=rank_phones(products,prefs)
    if not any(results.values()):
        app.logger.info("finder_empty priority=%s bracket=%s pta=%s minimum=%s",
                        prefs["priorities"],prefs["budget_choice"],prefs["pta"],minimum)
    return results


@app.route("/")
def home():
    conn = get_db_conn()

    preferred_minimum=2 if app.config["MIN_PICK_STORES"]==2 else 3
    minimum=next((level for level in range(preferred_minimum,0,-1) if conn.execute("""
        SELECT 1 FROM summaries s JOIN products p ON p.id=s.product_id
        WHERE p.device_category='smartphones' AND s.pta_status='approved' AND s.stores>=? LIMIT 1
    """,(level,)).fetchone()),1)
    popular = [dict(r) for r in conn.execute("""
        SELECT p.*,s.stores AS store_count, s.low AS approved_price, s.exact AS verified
        FROM listed p JOIN summaries s ON s.product_id=p.id AND s.pta_status='approved'
        WHERE p.device_category='smartphones' AND s.stores>=?
        ORDER BY p.view_count DESC,p.id
    """,(minimum,))]
    comparison_counts={}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='comparison_counts'").fetchone():
        comparison_counts=dict(conn.execute("SELECT product_id,views FROM comparison_counts"))
    for p in popular:
        p["comparisons"]=comparison_counts.get(p["id"],0)
    popular.sort(key=lambda p:(-p["verified"],-p["comparisons"]))
    popular = enrich_products_with_images(popular)
    trending = []
    used_models=set()
    for low,high in [(0,50000),(50000,100000),(100000,250000),(250000,float("inf"))]:
        match = next((p for p in popular if low<p["approved_price"]<=high and (p["model_id"] or -p["id"]) not in used_models),None)
        if match:
            trending.append(match)
            used_models.add(match["model_id"] or -match["id"])
    for item in trending:
        item["stores"] = conn.execute("""
            SELECT r.name,MIN(o.price) price FROM eligible o JOIN retailers r ON r.id=o.retailer_id
            WHERE o.product_id=? AND o.pta_status='approved'
            GROUP BY r.id ORDER BY price,r.name
        """,(item["id"],)).fetchall()
        item["model_name"] = standard_model_name(item["title"],item["brand"])
    featured = max(trending,key=lambda p:(p["verified"],p["comparisons"],p["view_count"]),default=None)
    focus = request.args.get("focus","camera")
    focuses = {"camera":"Camera","performance":"Gaming","battery":"Battery","value":"Value",
               "display":"Display","longevity":"Long-term use"}
    if focus not in focuses:
        focus="camera"
    budget=request.args.get("budget",type=int)
    if budget not in BUDGET_RANGES:
        budget=None
    # Explicit searches can return lower-coverage Finder matches without a Pick badge.
    filtered=any(key in request.args for key in ("focus","budget","needs","priorities"))
    args=MultiDict(request.args)
    args.setlist("priorities",args.getlist("priorities") or [focus])
    args["find"]="1"
    args["pta"]="approved"
    prefs=parse_preferences(args)
    picks=enrich_products_with_images(recommend(conn,prefs,minimum=1 if filtered else minimum)["all"])
    filters_relaxed=False
    if not picks:
        fallback_args=MultiDict({"find":"1","priorities":focus,"pta":"approved"})
        picks=enrich_products_with_images(recommend(conn,parse_preferences(fallback_args),minimum=1)["all"])
        filters_relaxed=bool(picks)
    for p in picks:
        metrics = _metrics(p)
        p["highlight"] = p["reasons"][-1] if len(p["reasons"])>1 else "Listed specifications available"
        p["tier"] = ("Up to Rs 50k" if p["price"]<=50000 else "Rs 50k–100k" if p["price"]<=100000
                     else "Rs 100k–250k" if p["price"]<=250000 else "Above Rs 250k")
        p["tradeoff"] = {"camera":"Megapixels alone cannot predict low-light quality.",
            "performance":"Check sustained frame rates for your favourite games.",
            "battery":"Screen brightness and network use affect battery life.",
            "display":"Confirm outdoor brightness with the retailer.",
            "longevity":"Check the remaining software support period.",
            "value":"Check software support and warranty before buying."}[focus]
        for field, label in [("storage","storage"),("ram","RAM")]:
            capacity = metrics[field]
            other = next((q for q in picks if q["price"]<=p["price"] and _metrics(q)[field]>capacity),None)
            if capacity and other:
                p["tradeoff"] = f'{capacity}GB {label}. A cheaper or equal-priced pick offers {_metrics(other)[field]}GB.'
                break

    excluded_ids = [p["id"] for p in trending + picks]
    models={p.get("model_id") for p in trending+picks} - {None}
    excluded_ids.extend(r["id"] for r in conn.execute("SELECT id,model_id FROM listed") if r["model_id"] in models)
    exclusion_sql = ""
    if excluded_ids:
        exclusion_sql = f"AND p.id NOT IN ({','.join('?' for _ in excluded_ids)})"
    price_gaps = conn.execute(f"""
        WITH store_prices AS (
            SELECT product_id, retailer_id, pta_status, MIN(price) AS price
            FROM eligible WHERE evidence='exact' AND in_stock=1 AND price>0 AND pta_status IN ('approved','non_pta')
            GROUP BY product_id, retailer_id, pta_status
        ), ranked_gaps AS (
        SELECT p.id,p.title,p.brand,p.slug,p.image_url,p.storage,p.price_pta_status,
               ROW_NUMBER() OVER (PARTITION BY COALESCE(p.model_id,-p.id)
                 ORDER BY MAX(s.price)-MIN(s.price) DESC,p.id) position,
               MIN(s.price) AS lowest_price, MAX(s.price) AS highest_price,
               MAX(s.price)-MIN(s.price) AS savings
        FROM listed p JOIN store_prices s ON s.product_id=p.id AND s.pta_status=p.price_pta_status
        WHERE {PRICED_PRODUCT_SQL} AND p.exact_variant=1 {exclusion_sql}
        GROUP BY p.id HAVING COUNT(*)>=2 AND MAX(s.price)>MIN(s.price)
        ) SELECT * FROM ranked_gaps WHERE position=1 ORDER BY savings DESC,id LIMIT 6
    """, excluded_ids).fetchall()
    # Keep the existing cards useful without presenting family quotes as savings.
    if not price_gaps:
        price_gaps = conn.execute(f"""
            WITH ranked AS (
              SELECT p.id,p.title,p.slug,p.brand,p.storage,p.image_url,p.lowest_price,
                     p.price_pta_status,0 savings,p.price_offer_count,p.view_count,
                     ROW_NUMBER() OVER (PARTITION BY COALESCE(p.model_id,-p.id)
                         ORDER BY p.price_offer_count DESC,p.view_count DESC,p.id) position
              FROM listed p WHERE p.price_offer_count>=2 AND p.price_pta_status='approved'
                AND p.device_category='smartphones' {exclusion_sql}
            )
            SELECT * FROM ranked WHERE position=1
            ORDER BY price_offer_count DESC,view_count DESC,id LIMIT 6
        """,excluded_ids).fetchall()
    price_gaps = enrich_products_with_images([dict(r) for r in price_gaps])

    # Historical changes use the exact same variant and approved PTA status.
    drops = conn.execute(f"""
        WITH latest AS (
          SELECT MAX(date) AS checked FROM verified_history WHERE pta_status='approved'
            AND price>0 AND date BETWEEN date('now','+5 hours','-3 days') AND date('now','+5 hours')
        ), prior AS (
          SELECT product_id, MIN(price) AS previous, date AS baseline FROM verified_history
          WHERE date=date((SELECT checked FROM latest),'-7 days') AND pta_status='approved' AND price>0 GROUP BY product_id
        ), current_prices AS (
          SELECT product_id, MIN(price) AS current_price FROM eligible
          WHERE in_stock=1 AND price>0 AND pta_status='approved' GROUP BY product_id
        )
        SELECT p.title,p.slug,p.image_url,p.brand,p.storage,p.id,previous,current_price,
               previous-current_price AS drop_amount, baseline,(SELECT checked FROM latest) AS checked
        FROM listed p JOIN prior ON prior.product_id=p.id JOIN current_prices c ON c.product_id=p.id
        WHERE {PRICED_PRODUCT_SQL} AND p.device_category='smartphones'
          AND p.exact_variant=1 AND p.price_pta_status='approved' AND previous>current_price AND current_price=(
          SELECT MIN(ph.price) FROM verified_history ph WHERE ph.product_id=p.id AND ph.pta_status='approved'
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
        SELECT MAX(datetime(COALESCE(last_checked,scraped_at))) FROM eligible WHERE in_stock = 1 AND price > 0
    """).fetchone()[0]

    history_product = None
    history_rows = []
    history_score = None
    requested = request.args.get("history")
    history_pool = [p for p in trending + picks if p["slug"] == requested] if requested else trending
    if requested and not history_pool:
        # A link from an unfiltered Pick can recalculate the shelf after a filter change.
        row=conn.execute("""SELECT p.*,s.exact verified FROM listed p JOIN summaries s
            ON s.product_id=p.id AND s.pta_status='approved' WHERE p.slug=?""",(requested,)).fetchone()
        if row:
            history_pool=[dict(row)]
    for product in history_pool:
        rows = conn.execute("""
            SELECT date, MIN(price) AS price
            FROM verified_history
            WHERE product_id = ? AND pta_status = ? AND price > 0
              AND date BETWEEN date('now','+5 hours','-29 days') AND date('now','+5 hours')
            GROUP BY date ORDER BY date
        """, (product["id"], "approved")).fetchall()
        if not product.get("verified"):
            rows=[]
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

    brands = []
    for brand_name in HOMEPAGE_BRANDS:
        count = conn.execute(f"""
            SELECT COUNT(*) FROM listed p WHERE p.brand = ? AND {PRICED_PRODUCT_SQL}
        """, (brand_name,)).fetchone()[0]
        brands.append({"brand":brand_name, "count":count})
    stats=conn.execute("""
        SELECT (SELECT COUNT(*) FROM summaries WHERE seq=1) products,
        (SELECT COUNT(DISTINCT retailer_id) FROM eligible) retailers,
        (SELECT COUNT(DISTINCT COALESCE(p.model_id,-p.id)) FROM summaries s
         JOIN products p ON p.id=s.product_id WHERE s.stores>=2 AND s.pta_status='approved'
         AND p.device_category='smartphones') multi_store_phones
    """).fetchone()

    conn.close()
    g.pop("_database", None)

    return render_template(
        "home.html", filtered=filtered, filters_relaxed=filters_relaxed, minimum=minimum,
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
        f"SELECT COUNT(*) FROM listed p WHERE {where_sql}", params,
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
               p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count, p.storage, p.ram, p.specs_json, p.exact_variant, p.view_count,
               p.device_category
        FROM listed p
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?
    """, params + [per_page, offset]).fetchall()
    products = enrich_products_with_images([dict(r) for r in products])

    # Filter options
    all_brands = conn.execute(f"""
        SELECT p.brand, COUNT(*) AS count FROM listed p
        WHERE {PRICED_PRODUCT_SQL}{category_sql}
        GROUP BY p.brand ORDER BY count DESC
    """, filter_params).fetchall()
    all_storage = conn.execute(f"""
        SELECT p.storage, COUNT(*) AS count FROM listed p
        WHERE {PRICED_PRODUCT_SQL}{category_sql} AND p.storage IS NOT NULL AND p.storage != ''
        GROUP BY p.storage ORDER BY count DESC
    """, filter_params).fetchall()
    all_ram = conn.execute(f"""
        SELECT p.ram, COUNT(*) AS count FROM listed p
        WHERE {PRICED_PRODUCT_SQL}{category_sql} AND p.ram GLOB '[0-9]*GB'
          AND CAST(REPLACE(UPPER(p.ram), 'GB', '') AS INTEGER) BETWEEN 1 AND 48
        GROUP BY p.ram ORDER BY count DESC
    """, filter_params).fetchall()
    category_counts = {
        row["device_category"]: row["count"] for row in conn.execute(f"""
            SELECT p.device_category, COUNT(*) AS count FROM listed p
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
        results = recommend(conn,preferences)
        enriched = {}
        for group in results.values():
            for index, product in enumerate(group):
                key=(product["id"],product["pta_status"])
                if key not in enriched:
                    enriched[key] = enrich_products_with_images([product])[0]
                group[index] = enriched[key]
            if group:
                best = group[0]
                for product in group:
                    product["compare_url"] = None
                    if product["id"] != best["id"] and best["pta_status"]==product["pta_status"]:
                        slug_a, slug_b = sorted((best["slug"], product["slug"]))
                        product["compare_url"] = url_for("compare", slug_a=slug_a, slug_b=slug_b,pta=product["pta_status"])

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
        SELECT * FROM listed WHERE slug = ?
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
        FROM eligible o
        JOIN retailers r ON o.retailer_id = r.id
        WHERE o.product_id = ?
        ORDER BY o.in_stock DESC,
                 CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = ? THEN 0 ELSE 1 END,
                 o.price ASC
    """, (product["id"], product.get("price_pta_status"))).fetchall()

    selected=request.args.get("pta",product["price_pta_status"])
    if selected not in PTA_PRIORITY:
        selected=product["price_pta_status"]
    summary=summarize_offers([dict(o) for o in offers],selected)
    product.update({k:v for k,v in summary.items() if k!="offers"})
    product["exact_variant"]=bool(summary["offers"]) and all(o["evidence"]=="exact" for o in summary["offers"])
    product.update(product_seo_metadata(product))
    # Offer a manual refresh without creating an unprocessed job on every page view.
    stale_threshold = datetime.now(timezone.utc) - timedelta(hours=1)
    has_stale = any(parse_timestamp(o["last_checked"] or o["scraped_at"]) < stale_threshold
                    for o in offers if o["pta_status"] == selected)

    # Price history for chart (last 30 days)
    history = conn.execute("""
        SELECT ph.*, r.name AS retailer_name, r.slug AS retailer_slug
        FROM verified_history ph
        JOIN retailers r ON ph.retailer_id = r.id
        WHERE ph.product_id = ? AND ph.date BETWEEN date('now','+5 hours','-29 days') AND date('now','+5 hours')
          AND COALESCE(NULLIF(ph.pta_status, ''), 'unknown') = ?
        ORDER BY ph.date ASC
    """, (product["id"], product.get("price_pta_status"))).fetchall()

    product = enrich_products_with_images([product])[0]

    # Similar phones — same brand, different model, closest price
    similar = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url, p.lowest_price,
               p.price_pta_status, p.price_offer_count
        FROM listed p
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
            FROM listed p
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
    other_variants=family_links(conn,product["id"])
    store_breakdown=[(status,len({o["retailer_id"] for o in offers if o["pta_status"]==status}))
                     for status in PTA_PRIORITY if any(o["pta_status"]==status for o in offers)]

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

    if history_rows:
        start=datetime.fromisoformat(history_rows[0]["date"]).date()
        end=datetime.fromisoformat(history_rows[-1]["date"]).date()
        days=[(start+timedelta(days=i)).isoformat() for i in range((end-start).days+1)]
        for name,points in history_by_retailer.items():
            daily={point["date"]:point["price"] for point in points}
            history_by_retailer[name]=[{"date":day,"price":daily.get(day)} for day in days]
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
        product=product, other_variants=other_variants, store_breakdown=store_breakdown,
        offers=offer_dicts,
        similar=[dict(s) for s in similar],
        stats30=build_price_history_context(history_rows,product["lowest_price"]),
        history_data=history_by_retailer, history_json=json.dumps(history_by_retailer),
        has_stale=has_stale,
        store_count=store_count,
        primary_offer=primary_offer,
        specifications=specifications,
        summary=summary,
        comparison=comparison,
        faqs=faqs,
        related_reviews=[(slug,anchor) for slug,anchor in PRODUCT_REVIEW_LINKS.get(slug,()) if slug in REVIEW_BY_SLUG],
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
            "compare", slug_a=canonical_a, slug_b=canonical_b, pta=request.args.get("pta")
        ), code=301)

    conn = get_db_conn()
    rows = conn.execute(f"""
        SELECT p.* FROM listed p
        WHERE p.slug IN (?, ?)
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
            FROM eligible o
            JOIN retailers r ON o.retailer_id = r.id
            WHERE o.product_id = ?
            ORDER BY o.in_stock DESC, o.price ASC
        """, (p["id"],)).fetchall()
        product_offers[p["id"]] = [dict(o) for o in offers]
        status_sets.append({
            normalize_pta_status(offer.get("pta_status"))
            for offer in available_offers(product_offers[p["id"]])
        })

    if request.method=="GET" and conn.execute("SELECT 1 FROM sqlite_master WHERE name='comparison_counts'").fetchone():
        conn.executemany("""INSERT INTO comparison_counts(product_id,views) VALUES(?,1)
            ON CONFLICT(product_id) DO UPDATE SET views=views+1""",[(p["id"],) for p in products])
        conn.commit()
    common_statuses = set.intersection(*status_sets)
    comparison_status = next(
        (status for status in PTA_PRIORITY if status in common_statuses), None
    )
    if request.args.get("pta") in PTA_PRIORITY:
        selected=request.args["pta"]
        comparison_status=selected if selected in common_statuses else None
    for p in products:
        if comparison_status:
            summary = summarize_offers(product_offers[p["id"]], comparison_status)
        else:
            summary = {
                "lowest_price": 0, "highest_price": 0,
                "price_pta_status": "unknown", "price_offer_count": 0, "offers": [],
            }
        p.update({key: value for key, value in summary.items() if key != "offers"})
        p["exact_variant"]=bool(summary["offers"]) and all(o["evidence"]=="exact" for o in summary["offers"])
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
               p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count, p.storage, p.ram, p.specs_json, p.exact_variant
        FROM listed p
        WHERE p.brand = ? AND {PRICED_PRODUCT_SQL}
    """, (brand,)).fetchall()
    products = enrich_products_with_images([dict(r) for r in products])
    products.sort(key=newest_first_sort_key)

    conn.close()
    g.pop("_database", None)

    if not products:
        abort(404)
    return render_template("brand.html", brand=brand, products=products)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def model_filter(query):
    tokens = re.findall(r"[^_\W]+", query.lower().replace("+"," plus "))[:12]
    if not tokens:
        return "0", []
    field = "lower(replace(replace(p.brand || ' ' || p.title,' ',''),'-',''))"
    clauses=[field+" LIKE ?"]*len(tokens)
    values=["%"+t+"%" for t in tokens]
    model=model_terms(query)
    if model:
        get_db_conn().create_function("model_terms",1,model_terms,deterministic=True)
        clauses.append("model_terms(p.title)=?")
        values.append(model)
    return " AND ".join(clauses),values


@app.after_request
def cache_policy(response):
    if request.endpoint in {"saved_phones","smart_finder","search","search_suggestions","refresh_price"}:
        response.headers["Cache-Control"]="private, no-store"
    if request.endpoint in {"search","search_suggestions","saved_phones"} or (request.args and request.endpoint in {"smart_finder","choose_compare","category","home"}) or (request.endpoint=="buying_page" and app.config.get("PREVIEW_BUYING_PAGES")):
        response.headers["X-Robots-Tag"]="noindex, follow"
    return response


@app.get("/api/saved-phones")
def saved_phones():
    ids = [n for n in request.args.getlist("id",type=int)[:20] if 0<n<2**63]
    if not ids:
        return jsonify([])
    marks = ",".join("?" for _ in ids)
    rows = get_db_conn().execute(f"""
        SELECT p.id,p.title,p.slug,o.pta_status,MIN(o.price) AS price,MIN(o.evidence='exact') AS exact_variant
        FROM listed p JOIN eligible o ON p.id=o.product_id
        WHERE p.id IN ({marks}) AND o.in_stock=1 AND o.price>0
          AND o.pta_status IN ('approved','non_pta')
        GROUP BY p.id,o.pta_status
    """,ids).fetchall()
    payload=[dict(r) for r in rows]
    if request.args.get("evidence")!="1":
        for item in payload:
            item.pop("exact_variant",None)
    return jsonify(payload)


@app.route("/compare")
def choose_compare():
    conn = get_db_conn()
    items = conn.execute(f"""SELECT p.slug,p.title FROM listed p
        WHERE {PRICED_PRODUCT_SQL} ORDER BY p.view_count DESC,p.title""").fetchall()
    selected = []
    for key in ("first", "second"):
        term = request.args.get(key,"").strip()
        match = next((p for p in items if term in (p["slug"],p["title"])),None)
        if not match and term:
            matches=[p for p in items if term.lower() in p["title"].lower()
                     and (not model_terms(term) or model_terms(p["title"])==model_terms(term))]
            match=matches[0] if len(matches)==1 else None
        selected.append(match["slug"] if match else "")
    if all(selected) and selected[0]!=selected[1] and request.args.get("go")=="1":
        a,b = sorted(selected)
        return redirect(url_for("compare",slug_a=a,slug_b=b,pta=request.args.get("pta")))
    return render_template("choose_compare.html",items=items,selected=selected,terms=[request.args.get(k,"") for k in ("first","second")],
                           invalid=request.args.get("go") == "1")


@app.route("/search")
def search():
    q = request.args.get("q", "").strip()
    if not q or len(q) < 2:
        return render_template("search_results.html", q=q, results=[])

    pair = re.split(r"\s+(?:vs\.?|versus)\s+", q, maxsplit=1, flags=re.I)
    if len(pair)==2:
        return redirect(url_for("choose_compare", first=pair[0], second=pair[1]))
    if re.search(r"\b\d{1,2}\s*/\s*\d{2,4}\b",q) or any(v is not None for v in money_bounds(q)) or re.search(r"\b(camera|battery|gaming|value|display|non[- ]?pta|pta approved|ram|storage|acha|achi)\b",q,re.I):
        return redirect(url_for("smart_finder",needs=q,find=1))
    conn=get_db_conn()
    where_sql, params = model_filter(q)

    results = conn.execute(f"""
        SELECT DISTINCT p.id, p.title, p.brand, p.slug, p.image_url,
                        p.lowest_price, p.highest_price, p.price_pta_status, p.price_offer_count, p.storage, p.ram, p.specs_json, p.exact_variant
        FROM listed p
        WHERE {PRICED_PRODUCT_SQL} AND ({where_sql})
        ORDER BY
            CASE WHEN p.title LIKE ? THEN 0 ELSE 1 END,
            (p.exact_variant AND p.price_offer_count>=2) DESC, p.view_count DESC,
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
    if re.search(r"\b\d{1,2}\s*/\s*\d{2,4}\b",q) or any(v is not None for v in money_bounds(q)) or re.search(r"\b(camera|battery|gaming|storage|ram|vs|versus)\b",q,re.I):
        return render_template("partials/search_suggestions.html",guided=True,q=q,results=[])

    conn = get_db_conn()

    where_sql, params = model_filter(q)
    results = conn.execute(f"""
        SELECT p.id, p.title, p.brand, p.slug, p.image_url, p.lowest_price,
               p.price_pta_status, p.price_offer_count, p.storage,p.ram,p.specs_json,p.exact_variant
        FROM listed p
        WHERE {PRICED_PRODUCT_SQL} AND ({where_sql})
        ORDER BY
            CASE WHEN p.title LIKE ? THEN 0 ELSE 1 END,
            (p.exact_variant AND p.price_offer_count>=2) DESC, p.view_count DESC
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
    from matching import family_key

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
        successful = 0
        image_result = None
        # A price on a shared product URL may be for another memory option.
        # Refresh the specific comparison from both source pages as one unit.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='detail_pairs'").fetchone():
            detail_ids={r[0] for r in conn.execute("SELECT offer_id FROM detail_pairs WHERE product_id=?",(product_id,))}
            if detail_ids:
                from live_variants import refresh
                detail_urls={r[0] for r in conn.execute("SELECT raw_url FROM detail_pairs WHERE product_id=?",(product_id,))}
                outcome=refresh(conn,product_id=product_id)
                successful=outcome["pages"]
                offers=[o for o in offers if o["id"] not in detail_ids and o["url"] not in detail_urls]
        for offer in offers:
            slug = offer["retailer_slug"]
            url = offer["url"]
            try:
                if slug=="telex" and "variant=" in url:
                    # Collection JSON selects the SKU. The HTML endpoint can quote its default option.
                    continue
                result = _check_price(slug, url)
                if not result or result.get("error"):
                    continue
                # A string such as "false" must not become a truthy SQLite stock value.
                if type(result.get("in_stock",True)) is not bool:
                    continue
                if result.get("in_stock") is False:
                    conn.execute("UPDATE offers SET in_stock=0,last_checked=CURRENT_TIMESTAMP WHERE id=?",(offer["id"],))
                    successful+=1
                    continue
                if result.get("title"):
                    if not family_key(offer["title"]) or family_key(offer["title"])!=family_key(result["title"]):
                        continue
                    before,after=memory(offer["title"]),memory(result["title"])
                    if any(a and a!=b for a,b in zip(before,after)) or qualifiers(offer["title"])!=qualifiers(result["title"]):
                        continue
                else:
                    continue
                if type(result.get("price")) is not int or not 500 <= result["price"] <= 5000000:
                    continue
                offer_title = result.get("title") or offer["title"]
                if inspect_offer(offer_title,product["title"],product["ram"],product["storage"],classify_condition(offer_title),url) not in {"family","exact"}:
                    continue
                pta_status=claim(offer_title,slug,url,result.get("pta_status",""))[0]
                if offer["pta_status"]=="non_pta" and pta_status!="non_pta":
                    continue
                conn.execute("""
                    UPDATE offers
                    SET price = ?, in_stock = ?, last_checked = CURRENT_TIMESTAMP,
                        title = COALESCE(?, title), pta_status = ?, warranty = ?, condition = ?
                    WHERE id = ?
                """, (result["price"], result.get("in_stock", True),
                      result.get("title"), pta_status,
                      classify_warranty(offer_title), classify_condition(offer_title),
                      offer["id"]))
                # Preserve vendor identifiers on an unchanged SKU. Never reuse an
                # earlier PTA declaration as proof for a newly refreshed price.
                prior=conn.execute("""SELECT evidence_json FROM listing_evidence
                    WHERE offer_id=? AND raw_title=? AND raw_url=? AND datetime(checked)=datetime(?)""",
                    (offer["id"],offer["title"],url,offer["last_checked"])).fetchone()
                try:
                    metadata=json.loads(prior[0]) if prior else {}
                except (ValueError,TypeError):
                    metadata={}
                if not isinstance(metadata,dict):
                    metadata={}
                metadata.update(pta_status=result.get("pta_status",""),
                                pta_source=claim(offer_title,slug,url,result.get("pta_status",""))[1])
                conn.execute("""INSERT OR REPLACE INTO listing_evidence
                    (offer_id,raw_title,raw_url,evidence_json,checked)
                    SELECT id,title,url,?,last_checked FROM offers WHERE id=?""",
                    (json.dumps(metadata),offer["id"]))
                successful += 1
                if not result.get("in_stock",True):
                    continue
                from observations import observe
                observe(conn, offer["id"])
                conn.execute("""
                    INSERT INTO price_history
                        (product_id, retailer_id, offer_id, pta_status, price, date)
                    VALUES (?, ?, ?, ?, ?, date('now','+5 hours'))
                    ON CONFLICT(product_id, retailer_id, date) DO UPDATE SET
                        offer_id = excluded.offer_id,
                        pta_status = excluded.pta_status,
                        price = excluded.price
                """, (product_id, offer["retailer_id"], offer["id"], pta_status, result["price"]))
                if image_result is None and result.get("image_url"):
                    image_result = (offer, result)
            except Exception as e:
                app.logger.warning("Refresh failed for %s (%s)",slug,type(e).__name__)

        conn.execute("""
            INSERT INTO jobs (product_id, status, completed_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """, (product_id,"completed" if successful else "failed"))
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

    if not recent_job and successful and request.headers.get("HX-Request")=="true":
        return "",200,{"HX-Refresh":"true"}
    prepare(conn)
    product = conn.execute("SELECT * FROM listed WHERE id = ?", (product_id,)).fetchone()
    offers = conn.execute("""
        SELECT o.*, r.name AS retailer_name, r.slug AS retailer_slug, r.domain
        FROM eligible o
        JOIN retailers r ON o.retailer_id = r.id
        WHERE o.product_id = ?
        ORDER BY o.in_stock DESC,
                 CASE WHEN COALESCE(NULLIF(o.pta_status, ''), 'unknown') = ? THEN 0 ELSE 1 END,
                 o.price ASC
    """, (product_id, product["price_pta_status"])).fetchall()

    conn.close()
    g.pop("_database", None)

    status=request.args.get("pta",product["price_pta_status"])
    if status not in PTA_PRIORITY:
        status=product["price_pta_status"]
    offer_dicts = annotate_offers([dict(o) for o in offers], status)
    return render_template(
        "partials/price_table.html", offers=offer_dicts,
        price_pta_status=status,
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
        FROM listed p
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
        *CATALOGUE_PATHS.values(), url_for("picks"), url_for("guides"), url_for("reviews"),
        *(url_for("review", slug=review["slug"]) for review in REVIEWS),
        url_for("about"), url_for("contact"), url_for("privacy"),
    ):
        add_entry(path)

    for slug in sorted(app.config["BUYING_PAGES"]):
        if len(buying_data(get_db_conn(),slug)[3])>=2:
            add_entry(url_for("buying_page",slug=slug))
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


def buying_data(conn, slug):
    heading, focus, ceiling, brand, introduction = PAGES[slug]
    args = MultiDict({"find":"1","priorities":focus,"needs":f"Under Rs {ceiling-1}",
                      "brand":brand,"pta":"approved","use":"everyday"})
    phones=recommend(conn,parse_preferences(args))["all"]
    return heading,introduction,args,phones


@app.get("/guides/<slug>")
def buying_page(slug):
    if slug not in PAGES or (slug not in app.config["BUYING_PAGES"] and not app.config.get("PREVIEW_BUYING_PAGES")):
        abort(404)
    conn=get_db_conn()
    heading,introduction,args,phones=buying_data(conn,slug)
    if len(phones)<2:
        abort(404)
    enrich_products_with_images(phones)
    for i,p in enumerate(phones):
        a,b=sorted((phones[1 if i==0 else 0]["slug"],p["slug"]))
        p["compare_url"]=url_for("compare",slug_a=a,slug_b=b,pta="approved")
        p["compare_label"]="Compare with #2" if not i else "Compare with #1"
    updated=conn.execute("SELECT MAX(datetime(COALESCE(last_checked,scraped_at))) FROM eligible WHERE pta_status='approved' AND product_id IN ("+
                         ",".join("?" for p in phones)+")",[p["id"] for p in phones]).fetchone()[0]
    listing={"@context":"https://schema.org","@type":"ItemList","itemListElement":[
        {"@type":"ListItem","position":i+1,"name":p["title"],"url":absolute_url(url_for("product",slug=p["slug"]))}
        for i,p in enumerate(phones)]}
    return render_template("buying_page.html",heading=heading,introduction=introduction,
                           finder=url_for("smart_finder",**args),phones=phones,updated=format_pkt_timestamp(updated),
                           listing=listing)


@app.route("/guides")
def guides():
    links=[(key,PAGES[key][0]) for key in sorted(app.config["BUYING_PAGES"]) if len(buying_data(get_db_conn(),key)[3])>=2]
    return render_template("guides.html",buying_links=links)


@app.get("/picks")
def picks():
    conn = get_db_conn()
    links = [(key, PAGES[key][0]) for key in sorted(app.config["BUYING_PAGES"])
             if len(buying_data(conn, key)[3]) >= 2]
    return render_template("picks.html", buying_links=links)


@app.get("/picks/reviews")
def reviews():
    return render_template("reviews.html")


@app.get("/picks/reviews/<slug>")
def review(slug):
    entry = REVIEW_BY_SLUG.get(slug)
    if entry is None:
        abort(404)
    return render_template(entry["template"], review=entry)


@app.get("/guides/redmi-13-camera-review-pakistan-under-50000")
def redmi_13_camera_review():
    return redirect(url_for("review", slug="redmi-13-camera-review-pakistan-under-50000"), code=301)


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
