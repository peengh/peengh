"""Samsung Pakistan scraper using the official catalogue's JSON-LD."""
import json
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from image_resolver import save_scraped_image
from .utils import parse_ram, parse_storage, rate_limited_request

BASE_URL = "https://www.samsung.com"
CATALOGUE_URL = f"{BASE_URL}/pk/smartphones/all-smartphones/"


def _request(url):
    return rate_limited_request(url, "samsung", min_delay=1.5, max_delay=3.0, timeout=30)


def _structured_data(value):
    if isinstance(value, list):
        for item in value:
            yield from _structured_data(item)
    elif isinstance(value, dict):
        yield value
        for key in ("@graph", "itemListElement", "item"):
            if key in value:
                yield from _structured_data(value[key])


def _page_data(soup):
    for script in soup.select("script[type='application/ld+json']"):
        try:
            data = json.loads(script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        yield from _structured_data(data)


def _product_result(product):
    if product.get("@type") != "Product":
        return None
    name = re.sub(r"\s+", " ", str(product.get("name") or "")).strip()
    offers = product.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    try:
        price = int(float(offers.get("price")))
    except (TypeError, ValueError, AttributeError):
        return None
    if not name or not price:
        return None
    url = product.get("url") or product.get("@id") or CATALOGUE_URL
    storage = parse_storage(name) or parse_storage(url)
    title = name if name.lower().startswith("samsung") else f"Samsung {name}"
    if storage and storage.lower() not in title.lower():
        title = f"{title} {storage}"
    image = product.get("image") or ""
    if isinstance(image, list):
        image = image[0] if image else ""
    elif isinstance(image, dict):
        image = image.get("url") or ""
    image = urljoin(BASE_URL, image)
    availability = str(offers.get("availability") or "")
    in_stock = not availability or availability.rsplit("/", 1)[-1].lower() == "instock"
    if image:
        save_scraped_image(
            brand="Samsung", title=title, image_url=image,
            source="samsung", source_url=url,
        )
    return {
        "title": title,
        "price": price,
        "url": url,
        "image": image,
        "image_url": image,
        "storage": storage,
        "ram": parse_ram(title),
        "in_stock": in_stock,
        "error": None,
    }


def crawl_mobiles():
    response = _request(CATALOGUE_URL)
    soup = BeautifulSoup(response.text, "html.parser")
    products = {}
    for data in _page_data(soup):
        if data.get("@type") != "ItemList":
            continue
        for entry in data.get("itemListElement") or []:
            product = entry.get("item", entry) if isinstance(entry, dict) else {}
            result = _product_result(product)
            if result:
                products[result["url"]] = result
    if not products:
        raise RuntimeError("Samsung official catalogue returned no priced products")
    return list(products.values())


def check_price(product_url):
    try:
        response = _request(product_url)
        soup = BeautifulSoup(response.text, "html.parser")
        for data in _page_data(soup):
            result = _product_result(data)
            if result:
                result["url"] = product_url
                return result
        return {"error": "Could not parse Samsung product data", "url": product_url}
    except Exception as exc:
        return {"error": str(exc), "url": product_url}
