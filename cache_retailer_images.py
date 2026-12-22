import argparse
import time
from urllib.parse import urlsplit

import requests

from database import get_db
from image_cache import cache_retailer_image, is_retailer_hotlink


def cache_existing_images(limit=0, delay=0.1):
    db = get_db()
    try:
        rows = db.execute("""
            SELECT image_url, MAX(source_url) AS source_url
            FROM product_images
            WHERE image_url LIKE 'https://%' AND source IN ('priceoye', 'zong')
            GROUP BY image_url
        """).fetchall()
        products = db.execute("""
            SELECT image_url, '' AS source_url FROM products WHERE image_url LIKE 'https://%'
        """).fetchall()
    finally:
        db.close()
    sources = {}
    for row in [*rows, *products]:
        if is_retailer_hotlink(row["image_url"]) and urlsplit(row["image_url"]).path not in ("", "/"):
            sources.setdefault(row["image_url"], row["source_url"])
    items = list(sources.items())[:limit or None]
    counts = {"cached": 0, "failed": 0}
    with requests.Session() as session:
        for index, (image_url, source_url) in enumerate(items, 1):
            try:
                cache_retailer_image(image_url, source_url, session)
                counts["cached"] += 1
            except (requests.RequestException, ValueError, OSError) as exc:
                counts["failed"] += 1
                print(f"Image cache warning: {image_url}: {exc}")
            if index % 50 == 0 or index == len(items):
                print(f"Processed {index}/{len(items)}: {counts}", flush=True)
            if delay and index < len(items):
                time.sleep(delay)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Cache Zong and PriceOye product images locally")
    parser.add_argument("--limit", type=int, default=0, help="Maximum URLs to process; 0 means all")
    parser.add_argument("--delay", type=float, default=0.1, help="Delay between downloads in seconds")
    args = parser.parse_args()
    cache_existing_images(args.limit, args.delay)
