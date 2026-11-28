"""Zong official handset price scraper for its device catalogue layouts."""
import re
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from catalogue import canonical_brand
from image_resolver import save_scraped_image
from .utils import parse_price, parse_ram, parse_storage, rate_limited_request

BASE_URL = "https://www.zong.com.pk"
DEVICES_URL = f"{BASE_URL}/devices"
NON_HANDSET_PATHS = {"z-homefi", "mobile-broadband"}


def _request(url):
    return rate_limited_request(url, "zong", min_delay=1.5, max_delay=3.0, timeout=30)


def _fragment(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def _image(soup, title=""):
    selectors = [
        f"img[alt='{title}']" if title else None,
        "#pricing-phone-img",
        ".s26-phone-img",
        "img[alt*='iPhone' i]",
    ]
    for selector in filter(None, selectors):
        image = soup.select_one(selector)
        if image:
            return urljoin(BASE_URL, image.get("data-src") or image.get("src", ""))
    return ""


def _result(title, price, page_url, image, in_stock=True, fragment=True):
    title = re.sub(r"\s+", " ", title).strip()
    url = f"{page_url}#{_fragment(title)}" if fragment else page_url
    brand = canonical_brand(title.split()[0] if title.split() else "Other")
    if image:
        save_scraped_image(
            brand=brand, title=title, image_url=image,
            source="zong", source_url=url,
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


def _variant_text(value):
    value = re.sub(r"\s+", " ", value or "").strip()
    match = re.fullmatch(r"(\d+)\s*/\s*(\d+)\s*GB", value, re.I)
    if match:
        return f"{match.group(1)}GB RAM {match.group(2)}GB"
    match = re.fullmatch(r"(\d+)\s*(GB|TB)", value, re.I)
    if match:
        return f"{match.group(1)}{match.group(2).upper()}"
    return ""


def _model_table_results(soup, page_url, in_stock):
    for table in soup.select("table"):
        headers = [cell.get_text(" ", strip=True).lower() for cell in table.select("thead th, thead td")]
        if len(headers) < 2 or headers[0] != "model" or "customer price" not in headers[1]:
            continue
        results = []
        for row in table.select("tbody tr"):
            cells = row.select("td")
            if len(cells) < 2:
                continue
            model = cells[0].get_text(" ", strip=True)
            price = parse_price(cells[1].get_text(" ", strip=True))
            if not model or not price:
                continue
            title = model if model.lower().startswith("apple") else f"Apple {model}"
            image = _image(soup, model)
            results.append(_result(title, price, page_url, image, in_stock))
        if results:
            return results
    return []


def _card_results(soup, page_url, in_stock):
    path = urlsplit(page_url).path
    results = []
    for card in soup.select(".s26-price-card"):
        variant_element = card.select_one(".s26-variant")
        storage_element = card.select_one(".s26-storage")
        price_element = card.select_one(".s26-price")
        if not variant_element or not price_element:
            continue
        variant = re.sub(r"\s+", " ", variant_element.get_text(" ", strip=True))
        price = parse_price(price_element.get_text(" ", strip=True))
        if not variant or not price:
            continue
        if "samsung-" in path:
            variant = re.sub(r"\b([AS])\s+(\d+)", r"\1\2", variant, flags=re.I)
            title = f"Samsung Galaxy {variant}"
        elif "zte-" in path:
            title = variant if variant.lower().startswith("zte") else f"ZTE {variant}"
        else:
            continue
        variant_text = _variant_text(storage_element.get_text(" ", strip=True) if storage_element else "")
        if variant_text:
            title = f"{title} {variant_text}"
        image_element = card.select_one("img")
        image = urljoin(BASE_URL, image_element.get("src", "")) if image_element else _image(soup)
        results.append(_result(title, price, page_url, image, in_stock))
    return results


def _detail_results(soup, page_url, in_stock):
    results = []
    for detail in soup.select(".detail"):
        heading = detail.select_one("h3")
        price_element = detail.select_one(".price")
        if not heading or not price_element:
            continue
        model = heading.get_text(" ", strip=True)
        price = parse_price(price_element.get_text(" ", strip=True))
        if not model or not price:
            continue
        title = model if model.lower().startswith("xiaomi") else f"Xiaomi {model}"
        variant_element = detail.select_one("p")
        if variant_element:
            variant = variant_element.get_text(" ", strip=True)
            variant = re.sub(r"\s*(?:\+|ROM)\s*", " ", variant, flags=re.I)
            variant = re.sub(r"\s+", " ", variant).strip()
            title = f"{title} {variant}"
        visual = detail.find_parent(class_="row")
        image_element = visual.select_one("img") if visual else None
        image = urljoin(BASE_URL, image_element.get("src", "")) if image_element else _image(soup, model)
        results.append(_result(title, price, page_url, image, in_stock))
    return results


def _single_price_result(soup, page_url, heading, in_stock):
    for table in soup.select("table"):
        for row in table.select("tr"):
            cells = row.select("th, td")
            if len(cells) >= 2 and cells[0].get_text(" ", strip=True).lower() == "price":
                price = parse_price(cells[1].get_text(" ", strip=True))
                title = re.sub(r"\s*\(out of stock\)\s*", "", heading.get_text(" ", strip=True), flags=re.I)
                if title and price:
                    return [_result(title, price, page_url, _image(soup, title), in_stock)]
    return []


def _parse_device_page(soup, page_url):
    heading = soup.select_one("h1")
    in_stock = not heading or not re.search(r"out of stock|sold out", heading.get_text(" ", strip=True), re.I)
    results = _model_table_results(soup, page_url, in_stock)
    if not results:
        results = _card_results(soup, page_url, in_stock)
    if not results:
        results = _detail_results(soup, page_url, in_stock)
    if not results and heading:
        results = _single_price_result(soup, page_url, heading, in_stock)
    return results


def scrape_devices():
    response = _request(DEVICES_URL)
    soup = BeautifulSoup(response.text, "html.parser")
    urls = []
    for link in soup.select("a[href]"):
        url = urldefrag(urljoin(DEVICES_URL, link["href"])).url.split("?")[0].rstrip("/")
        path = urlsplit(url).path
        if not path.startswith("/devices/"):
            continue
        slug = path.rsplit("/", 1)[-1]
        if slug in NON_HANDSET_PATHS:
            continue
        if urlsplit(url).netloc in {"zong.com.pk", "www.zong.com.pk"} and url not in urls:
            urls.append(url)
    z3_url = f"{BASE_URL}/devices/zong-z3"
    if z3_url not in urls:
        urls.append(z3_url)
    if not urls:
        raise RuntimeError("Zong device discovery returned no handset pages")

    products = {}
    for url in urls:
        response = _request(url)
        page_products = _parse_device_page(BeautifulSoup(response.text, "html.parser"), url)
        if not page_products:
            raise RuntimeError(f"Zong handset page returned no prices: {url}")
        for product in page_products:
            products[product["url"]] = product
        print(f"  [Zong] {url.rsplit('/', 1)[-1]}: {len(page_products)} products")
    return list(products.values())


def check_price(product_url):
    try:
        clean_url, fragment = urldefrag(product_url)
        response = _request(clean_url)
        results = _parse_device_page(BeautifulSoup(response.text, "html.parser"), clean_url)
        result = next((item for item in results if _fragment(item["title"]) == fragment), None)
        if result is None and len(results) == 1 and not fragment:
            result = results[0]
        if result is None:
            return {"error": "Could not identify Zong device variant", "url": product_url}
        result["url"] = product_url
        return result
    except Exception as exc:
        return {"error": str(exc), "url": product_url}
