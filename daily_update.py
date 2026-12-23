#!/usr/bin/env python3
"""Scrape retailer catalogues and atomically apply a daily price update."""
import fcntl
import hashlib
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from catalogue import (
    canonical_brand,
    classify_condition,
    classify_warranty,
    model_key,
    sync_catalogue_master,
)
from database import DATABASE, get_db, init_db, seed_retailers, seed_official_images, slugify
from pricing import refresh_product_price_summary
import json
from matching import source_groups, evidence, catalogue_index, source_changed, grouping_key, field_number, product_title
from retailer_claims import claim
from integrity import BLOCK, clean, inspect_offer, memory, PROMO
from observations import observe
RUNS = []
from specification_quality import apply_specification_overrides
from scrapers.utils import parse_ram, parse_storage
from scrapers.feeds import configured_feeds, fetch_feed
from scrapers.telex import scrape_category as scrape_telex
from scrapers.mega import scrape_category as scrape_mega
from scrapers.priceoye import crawl_mobiles as scrape_priceoye
from scrapers.shophive import scrape_category as scrape_shophive
from scrapers.homeshopping import scrape_category as scrape_homeshopping
from scrapers.alfamall import scrape_category as scrape_alfamall
from scrapers.samsung import crawl_mobiles as scrape_samsung
from scrapers.jazz import scrape_category as scrape_jazz
from scrapers.zong import scrape_devices as scrape_zong

STRICT_NON_PHONE = [
    "laptop", "macbook", "notebook", "chromebook",
    "television", "tv ", "led tv", "oled tv", "qled",
    "washing machine", "refrigerator", "fridge", "deep freezer",
    "air conditioner", "split ac", "invertor ac",
    "microwave", "oven", "toaster", "blender", "mixer",
    "vacuum cleaner", "iron ", "water dispenser", "geyser",
    "playstation", "xbox", "nintendo", "gaming console",
    "dslr", "camera ", "camcorder", "projector",
    "tablet ", "ipad ", "tab ", "smart watch", "smartwatch",
    "fitness band", "earbuds", "adapter", "charging cable",
]

BRAND_KEYWORDS = [
    ("apple", "Apple"), ("iphone", "Apple"),
    ("samsung", "Samsung"), ("galaxy", "Samsung"),
    ("xiaomi", "Xiaomi"), ("redmi", "Xiaomi"), ("poco", "Xiaomi"),
    ("infinix", "Infinix"), ("tecno", "Tecno"),
    ("realme", "Realme"), ("real me", "Realme"),
    ("oppo", "Oppo"), ("vivo", "Vivo"), ("nokia", "Nokia"),
    ("pixel", "Google"), ("google", "Google"),
    ("oneplus", "OnePlus"), ("huawei", "Huawei"),
    ("honor", "Honor"), ("motorola", "Motorola"), ("moto", "Motorola"),
    ("sony", "Sony"), ("xperia", "Sony"), ("lg", "LG"),
    ("htc", "HTC"), ("asus", "Asus"), ("lenovo", "Lenovo"),
    ("nothing", "Nothing"),
]

RETAILER_SCRAPERS = {
    "telex": ("TeleX", lambda: scrape_telex("smart-phones", limit=None)),
    "mega": ("Mega.pk", lambda: scrape_mega()),
    "priceoye": ("PriceOye", scrape_priceoye),
    "shophive": ("Shophive", lambda: scrape_shophive("mobile-phones", limit=None)),
    "homeshopping": ("HomeShopping", lambda: scrape_homeshopping("mobile-phones", limit=150)),
    "alfamall": ("AlfaMall", lambda: scrape_alfamall(limit=None)),
    "samsung": ("Samsung", scrape_samsung),
    "jazz": ("Jazz", scrape_jazz),
    "zong": ("Zong", scrape_zong),
}


def is_phone_product(title):
    lowered = title.lower()
    return not any(term in lowered for term in STRICT_NON_PHONE)


def extract_brand(title):
    from catalogue import BRAND_ALIASES
    prefix=canonical_brand(title.split()[0]) if title.split() else ""
    if prefix in BRAND_ALIASES:
        return prefix
    lowered = title.lower()
    for keyword, brand in BRAND_KEYWORDS:
        if re.search(rf'\b{re.escape(keyword)}\b', lowered):
            return canonical_brand(brand)
    parts = title.split()
    return canonical_brand(parts[0] if parts else "Other")


def extract_model_key(title, brand, storage=None, include_storage=True):
    capacity = (storage or parse_storage(title)) if include_storage else None
    return model_key(title, brand, capacity, include_storage)


def load_curated_phones():
    from seed_curated import CURATED_PHONES
    return [{
        "title": title,
        "price": 0,
        "url": "",
        "store": "curated",
        "image": "",
        "storage": storage,
        "ram": ram,
        "in_stock": True,
        "popularity": score,
    } for title, brand, storage, ram, score in CURATED_PHONES]


def validate_offers(items, store):
    valid = []
    rejected = 0
    for item in items:
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        try:
            price = int(item.get("price") or 0)
            if isinstance(item.get("price"),float) and item["price"]!=price:
                price=0
        except (TypeError, ValueError, OverflowError):
            price = 0
        if (
            len(title) < 3 or not is_phone_product(title) or BLOCK.search(title) or str(item.get("condition") or "").lower() in {"used","refurbished","open box"}
            or not url.startswith(("https://", "http://"))
            or not 500 <= price <= 5_000_000
        ):
            rejected += 1
            continue
        raw_ram,raw_storage=memory(title)
        if (raw_ram and item.get("ram") and field_number(item["ram"],True)!=raw_ram) or (raw_storage and item.get("storage") and field_number(item["storage"],False)!=raw_storage):
            rejected+=1
            continue
        if evidence({**item,"title":title})[1]=="low" and (
                len(set(re.findall(r"\b(\d+)\s*(?:gb|tb)\b",title,re.I)))>2
                or re.search(r"\b(?:exchange only|buy now pay later|on contract)\b",title,re.I)):
            rejected+=1
            continue
        ram=field_number(item.get("ram"),True) or raw_ram
        storage=field_number(item.get("storage"),False) or raw_storage
        valid.append({
            **{k:item.get(k,"") for k in ("model_number","gtin","region","network","sim","original_price","colour","condition","pta_status")},
            "title": title,
            "price": price,
            "url": url,
            "store": store,
            "image": item.get("image") or "",
            "storage": f"{storage}GB" if storage else "",
            "ram": f"{ram}GB" if ram else "",
            "in_stock": str(item.get("in_stock",True)).lower() in {"1","true","yes","in stock","instock","available"},
            "popularity": 0,
        })
    print(f"  [{store}] Kept {len(valid)}, rejected {rejected}")
    return valid


def scrape_all_stores():
    offers = []
    RUNS.clear()
    successful_stores = set()
    feeds = configured_feeds()
    unknown_feeds = set(feeds) - set(RETAILER_SCRAPERS)
    if unknown_feeds:
        raise ValueError(f"Unknown store feed slugs: {', '.join(sorted(unknown_feeds))}")

    for store, (name, scraper) in RETAILER_SCRAPERS.items():
        print(f"Updating {name}...")
        try:
            if store in feeds:
                try:
                    items = fetch_feed(feeds[store])
                    print(f"  [{store}] Loaded {len(items)} products from direct feed")
                except Exception as exc:
                    print(f"  [{store}] Direct feed failed, trying scraper")
                    items = scraper()
            else:
                items = scraper()
            items=list(items)
            store_offers = validate_offers(items, store)
            RUNS.append((store,len(items),len(store_offers),len(items)-len(store_offers),"parsed" if store_offers else "empty"))
        except Exception as exc:
            RUNS.append((store,None,0,None,"failed"))
            print(f"  [{store}] Update failed: {type(exc).__name__}")
            continue
        if store_offers:
            successful_stores.add(store)
            offers.extend(store_offers)
        else:
            print(f"  [{store}] No valid products; existing offers will be preserved")
    if not successful_stores:
        raise RuntimeError("All retailer updates failed; database was not changed")
    return offers, successful_stores


def group_offers(offers):
    """Legacy grouping for historical repairs only. New ingestion uses source_groups."""
    groups = {}
    model_variants = {}
    without_storage = []
    for offer in offers:
        brand = extract_brand(offer["title"])
        key = extract_model_key(offer["title"], brand, offer.get("storage"))
        base_key = extract_model_key(offer["title"], brand, include_storage=False)
        if not key or key == brand.upper() or len(key) < len(brand) + 3:
            continue
        if offer.get("storage"):
            groups.setdefault(key, []).append(offer)
            model_variants.setdefault(base_key, set()).add(key)
        else:
            without_storage.append((base_key, key, offer))

    for base_key, key, offer in without_storage:
        candidates = model_variants.get(base_key, set())
        curated_candidates = {
            candidate for candidate in candidates
            if any(item["store"] == "curated" for item in groups[candidate])
        }
        if len(curated_candidates) == 1:
            key = next(iter(curated_candidates))
        elif len(candidates) == 1:
            key = next(iter(candidates))
        groups.setdefault(key, []).append(offer)
    return groups


def _product_id(cursor, key, title, brand, image, storage, ram, popularity, now):
    existing = cursor.execute(
        "SELECT id, slug, view_count FROM products WHERE match_key = ? ORDER BY id LIMIT 1",
        (key,),
    ).fetchone()
    if existing:
        product_id = existing["id"]
        cursor.execute("""
            UPDATE products
            SET title = ?, brand = ?, image_url = CASE
                    WHEN image_url IS NULL OR image_url = '' THEN ? ELSE image_url END,
                storage = COALESCE(NULLIF(?, ''), storage),
                ram = COALESCE(NULLIF(?, ''), ram),
                view_count = MAX(view_count, ?), updated_at = ?
            WHERE id = ?
        """, (title, brand, image, storage, ram, popularity, now, product_id))
        return product_id

    slug = slugify(title) or slugify(key)
    if cursor.execute("SELECT 1 FROM products WHERE slug = ?", (slug,)).fetchone():
        suffix = hashlib.sha1(key.encode()).hexdigest()[:8]
        slug = f"{slug[:111]}-{suffix}"
    cursor.execute("""
        INSERT INTO products
            (title, brand, slug, image_url, match_key, storage, ram,
             lowest_price, highest_price, view_count, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
    """, (title, brand, slug, image, key, storage, ram, popularity, now, now))
    return cursor.lastrowid


def _upsert_offer(cursor, product_id, retailer_id, offer, now):
    existing = cursor.execute("""
        SELECT id FROM offers
        WHERE product_id = ? AND retailer_id = ? AND url=?
        ORDER BY id LIMIT 1
    """, (product_id, retailer_id,offer["url"])).fetchone()
    pta_status,source = claim(offer["title"],offer.get("store"),offer["url"],offer.get("pta_status",""))
    values = (
        offer["title"], offer["price"], offer["url"],
        offer.get("in_stock", True), pta_status,
        classify_warranty(offer["title"]), evidence(offer)[0][5], now, now,
    )
    if existing:
        offer_id = existing["id"]
        cursor.execute("""
            UPDATE offers
            SET title = ?, price = ?, url = ?, in_stock = ?, pta_status = ?,
                warranty = ?, condition = ?, scraped_at = ?, last_checked = ?
            WHERE id = ?
        """, values + (offer_id,))
    else:
        cursor.execute("""
            INSERT INTO offers
                (product_id, retailer_id, title, price, url, in_stock, pta_status,
                 warranty, condition, scraped_at, last_checked)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (product_id, retailer_id) + values)
        offer_id = cursor.lastrowid

    meta={k:offer.get(k) for k in ("storage","ram","gtin","model_number","network","region","sim","colour","original_price","condition","pta_status")}
    meta["pta_source"]=source
    meta["promotions"]=PROMO.findall(offer["title"])
    meta["confidence"]=evidence(offer)[1]
    cursor.execute("""INSERT INTO listing_evidence VALUES(?,?,?,?,?)
        ON CONFLICT(offer_id) DO UPDATE SET raw_title=excluded.raw_title,raw_url=excluded.raw_url,
        evidence_json=excluded.evidence_json,checked=excluded.checked""",
        (offer_id,offer["title"],offer["url"],json.dumps(meta),now))
    if not offer.get("in_stock",True):
        return offer_id
    observe(cursor.connection,offer_id)
    cursor.execute("""
        INSERT INTO price_history (product_id, retailer_id, offer_id, pta_status, price, date)
        VALUES (?, ?, ?, ?, ?, date('now','+5 hours'))
        ON CONFLICT(product_id, retailer_id, date) DO UPDATE SET
            offer_id = excluded.offer_id,
            pta_status = excluded.pta_status,
            price = excluded.price
    """, (product_id, retailer_id, offer_id, pta_status, offer["price"]))
    return offer_id


def _update_prices(cursor, product_id):
    refresh_product_price_summary(cursor.connection, product_id)


def apply_updates(groups, retailers, successful_stores):
    now = datetime.now(timezone.utc).isoformat()
    db = get_db()
    cursor = db.cursor()
    active_offers = {store: set() for store in successful_stores}
    try:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT INTO retailer_runs(retailer,discovered,accepted,rejected,outcome) VALUES(?,?,?,?,?)",RUNS)
        anchors,origins=catalogue_index(db)
        # One source URL must never identify two configurations in one batch.
        ambiguous=set()
        seen={}
        for group,items in groups.items():
            for item in items:
                source=(item["store"],item["url"])
                identity=(group,item["price"],item.get("in_stock",True),
                          claim(item["title"],item["store"],item["url"],item.get("pta_status",""))[0])
                if seen.setdefault(source,identity)!=identity:
                    ambiguous.add(source)
        for store,url in ambiguous:
            cursor.execute("UPDATE offers SET in_stock=0 WHERE retailer_id=? AND url=?",(retailers.get(store),url))
            cursor.execute("INSERT INTO retailer_runs(retailer,rejected,outcome) VALUES(?,1,'conflicting source URL')",(store,))
        processed=set()
        for key, offers in groups.items():
            best_offer = min(offers, key=lambda item: len(item["title"]))
            title = clean(product_title(best_offer["title"]))
            brand = extract_brand(title)
            image = next((item["image"] for item in offers if item.get("image")), "")
            storage = next((
                item.get("storage") for item in offers
                if item["store"] == "curated" and item.get("storage")
            ), "") or next((item.get("storage") for item in offers if item.get("storage")), "")
            ram = next((
                item.get("ram") for item in offers
                if item["store"] == "curated" and item.get("ram")
            ), "") or next((item.get("ram") for item in offers if item.get("ram")), "")
            popularity = max(item.get("popularity", 0) for item in offers)
            for offer in offers:
                store = offer["store"]
                source=(store,offer["url"])
                if source in ambiguous or source in processed:
                    continue
                processed.add(source)
                retailer_id = retailers.get(store)
                if not retailer_id:
                    continue
                existing=cursor.execute("""SELECT p.*,o.title source_title FROM offers o JOIN products p ON p.id=o.product_id
                    WHERE o.retailer_id=? AND o.url=? ORDER BY o.in_stock DESC,o.id LIMIT 1""",(retailer_id,offer["url"])).fetchone()
                if existing:
                    if inspect_offer(offer["title"],existing["title"],existing["ram"],existing["storage"],
                                     classify_condition(offer["title"]),offer["url"]) not in ("family","exact"):
                        print(f"  [{store}] Conflicting variant retained for review")
                        continue
                    origin=origins.get((store,offer["url"]))
                    old=origin[1] if origin else evidence({"title":existing["source_title"]})[0]
                    new=evidence(offer)[0]
                    if source_changed(old,new):
                        print(f"  [{store}] Source identity changed, review required")
                        continue
                    product_id=existing["id"]
                else:
                    product_id=anchors.get(grouping_key(offer))
                    if product_id is None:
                        product_id = _product_id(cursor,key,title,brand,image,storage,ram,popularity,now)
                collision=cursor.execute("SELECT id FROM offers WHERE product_id=? AND retailer_id=? AND title=? AND url<>?",
                    (product_id,retailer_id,offer["title"],offer["url"])).fetchone()
                if collision:
                    print(f"  [{store}] Duplicate listing retained for review")
                    continue
                if retailer_id:
                    offer_id = _upsert_offer(cursor, product_id, retailer_id, offer, now)
                    if store in active_offers:
                        active_offers[store].add(offer_id)
                    _update_prices(cursor, product_id)

        for store, active_ids in active_offers.items():
            retailer_id = retailers.get(store)
            if not retailer_id:
                continue
            previous = cursor.execute("SELECT COUNT(*) FROM offers WHERE retailer_id=? AND in_stock=1",
                                      (retailer_id,)).fetchone()[0]
            if not active_ids or len(active_ids)*2 < previous:
                # A truncated response is not evidence that the other phones sold out.
                cursor.execute("INSERT INTO retailer_runs(retailer,accepted,outcome) VALUES(?,?,?)",
                               (store,len(active_ids),"partial: expiry only"))
                continue
            placeholders = ",".join("?" for _ in active_ids)
            stale_offers = cursor.execute(f"""
                SELECT id, product_id FROM offers
                WHERE retailer_id = ? AND id NOT IN ({placeholders})
            """, (retailer_id, *active_ids)).fetchall()
            if not stale_offers:
                continue
            stale_ids = [row["id"] for row in stale_offers]
            placeholders = ",".join("?" for _ in stale_ids)
            cursor.execute(f"UPDATE offers SET in_stock=0 WHERE id IN ({placeholders})", stale_ids)
            for product_id in {row["product_id"] for row in stale_offers}:
                _update_prices(cursor, product_id)
        sync_catalogue_master(db)
        apply_specification_overrides(db)
        db.commit()
    except Exception:
        db.rollback()
        raise

    product_count = db.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    offer_count = db.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
    store_distribution = db.execute("""
        SELECT r.name, COUNT(*) AS count
        FROM offers o JOIN retailers r ON o.retailer_id = r.id
        GROUP BY r.name ORDER BY r.name
    """).fetchall()
    db.close()
    return product_count, offer_count, store_distribution


def rebuild_database():
    init_db()
    seed_retailers()
    seed_official_images()
    scraped_offers, successful_stores = scrape_all_stores()
    groups = source_groups(scraped_offers)
    if not groups:
        raise RuntimeError("No valid product groups; database was not changed")

    db = get_db()
    retailers = {
        row["slug"]: row["id"]
        for row in db.execute("SELECT id, slug FROM retailers").fetchall()
    }
    db.close()
    counts = apply_updates(groups, retailers, successful_stores)
    from live_variants import refresh
    limit = int(os.environ["PEENGH_DETAIL_LIMIT"]) if os.environ.get("PEENGH_DETAIL_LIMIT") else None
    if limit is None or limit > 0:
        db = get_db()
        try:
            print("Detail verification", refresh(db, limit))
        finally:
            db.close()

    print("\n" + "=" * 50)
    print("DATABASE UPDATE COMPLETE")
    print("=" * 50)
    print(f"Retailers updated: {', '.join(sorted(successful_stores))}")
    print(f"Product groups processed: {len(groups)}")
    print(f"Total products: {counts[0]}")
    print(f"Total offers: {counts[1]}")
    for row in counts[2]:
        print(f"  {row['name']}: {row['count']} offers")
    print("=" * 50)


def main():
    lock_path = f"{DATABASE}.lock"
    with open(lock_path, "w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another daily update is already running")
        rebuild_database()


if __name__ == "__main__":
    main()
