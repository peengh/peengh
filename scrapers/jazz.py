"""Jazz eStore scraper using its WooCommerce catalogue and product pages."""
import json
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from catalogue import canonical_brand
from image_resolver import save_scraped_image
from .utils import parse_price, parse_ram, parse_storage, rate_limited_request

BASE_URL = "https://jazz.com.pk"
SHOP_URL = f"{BASE_URL}/estore/shop/"


def _request(url):
    return rate_limited_request(url, "jazz", min_delay=1.5, max_delay=3.0, timeout=30)


def _image_url(image_element):
    if not image_element:
        return ""
    srcset = image_element.get("srcset", "")
    candidates = []
    for item in srcset.split(","):
        parts = item.strip().rsplit(" ", 1)
        if len(parts) == 2 and parts[1].endswith("w"):
            try:
                candidates.append((int(parts[1][:-1]), parts[0]))
            except ValueError:
                pass
    if candidates:
        return urljoin(BASE_URL, max(candidates)[1])
    return urljoin(BASE_URL, image_element.get("data-src") or image_element.get("src", ""))


def _title(value):
    title = re.sub(r"\s+", " ", value or "").strip()
    if title.lower().startswith("nubia"):
        title = f"ZTE {title}"
    return title


def _result(title, price, url, image, in_stock):
    title = _title(title)
    if not title or not price or not url:
        return None
    brand = canonical_brand(title.split()[0])
    if image:
        save_scraped_image(
            brand=brand, title=title, image_url=image,
            source="jazz", source_url=url,
        )
    return {
        "title": title,
        "price": price,
        "url": url,
        "image": image,
        "image_url": image,
        "storage": parse_storage(title),
        "ram": parse_ram(title),
        "in_stock": in_stock,
        "error": None,
    }


def _current_price(container):
    if not container:
        return None
    prices = []
    for element in container.select(".woocommerce-Price-amount"):
        if element.find_parent("del"):
            continue
        price = parse_price(element.get_text(" ", strip=True))
        if price:
            prices.append(price)
    return min(prices) if prices else parse_price(container.get_text(" ", strip=True))


def _parse_card(card):
    script = card.select_one("script[type='text/template']")
    if script:
        try:
            content = BeautifulSoup(json.loads(script.get_text()), "html.parser")
        except (json.JSONDecodeError, TypeError):
            return None
    else:
        content = card
    link = content.select_one(".woocommerce-loop-product__title a[href]")
    if not link:
        title_element = content.select_one(".woocommerce-loop-product__title")
        link = title_element.find_parent("a") if title_element else None
    if not link:
        return None
    classes = card.get("class", [])
    in_stock = "outofstock" not in classes and not card.select_one(".outofstock")
    return _result(
        link.get_text(" ", strip=True),
        _current_price(content.select_one(".price")),
        urljoin(BASE_URL, link.get("href", "")),
        _image_url(content.select_one(".product-image img, img")),
        in_stock,
    )


def scrape_category(category="shop", limit=250):
    products = {}
    url = SHOP_URL
    seen_pages = set()
    while url and url not in seen_pages and len(products) < limit:
        seen_pages.add(url)
        response = _request(url)
        soup = BeautifulSoup(response.text, "html.parser")
        page_products = [_parse_card(card) for card in soup.select("li.product")]
        page_products = [product for product in page_products if product]
        for product in page_products:
            products[product["url"]] = product
        print(f"  [Jazz] {url}: {len(page_products)} products")
        next_link = soup.select_one("a.next[href]")
        url = urljoin(url, next_link["href"]) if next_link else None
    if not products:
        raise RuntimeError("Jazz eStore returned no priced products")
    return list(products.values())[:limit]


def check_price(product_url):
    try:
        response = _request(product_url)
        soup = BeautifulSoup(response.text, "html.parser")
        heading = soup.select_one("h1.product_title, h1")
        price_container = soup.select_one(".summary .price, .product-summary .price")
        price = _current_price(price_container)
        if not heading or not price:
            return {"error": "Could not parse Jazz product data", "url": product_url}
        image = _image_url(soup.select_one(".woocommerce-product-gallery__image img, .product-image img"))
        stock = soup.select_one(".summary .stock, .product-summary .stock")
        in_stock = not stock or "out-of-stock" not in stock.get("class", [])
        return _result(heading.get_text(" ", strip=True), price, product_url, image, in_stock)
    except Exception as exc:
        return {"error": str(exc), "url": product_url}
