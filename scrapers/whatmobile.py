"""WhatMobile price-reference scraper using its public brand catalogues."""
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from catalogue import canonical_brand
from image_resolver import save_scraped_image
from .utils import parse_price, parse_ram, parse_storage, rate_limited_request

BASE_URL = "https://www.whatmobile.com.pk/"


def _request(url):
    return rate_limited_request(url, "whatmobile", min_delay=1.0, max_delay=2.0, timeout=25)


def _brand(title):
    return canonical_brand(title.split()[0] if title.split() else "Other")


def _result(title, price, url, image, in_stock=True):
    title = re.sub(r"\s+", " ", title).strip()
    brand = _brand(title)
    if image:
        save_scraped_image(
            brand=brand, title=title, image_url=image,
            source="whatmobile", source_url=url,
        )
    return {
        "title": title,
        "price": price,
        "url": url,
        "image": image,
        "storage": parse_storage(title),
        "ram": parse_ram(title),
        "in_stock": in_stock,
    }


def _parse_catalogue(soup, page_url):
    results = []
    for heading in soup.select("h4"):
        link = heading.select_one("a[href]")
        if not link:
            continue
        card = link.find_parent(class_="item") or link.find_parent("td") or heading.parent
        price_element = card.select_one(".PriceFont")
        if not price_element:
            continue
        title = link.get_text(" ", strip=True)
        price = parse_price(price_element.get_text(" ", strip=True))
        if not title or not price:
            continue
        url = urljoin(page_url, link["href"])
        image = ""
        image_element = card.select_one("img[itemprop='image'], img")
        if image_element:
            image = urljoin(page_url, image_element.get("data-src") or image_element.get("src", ""))
            image = re.sub(r"-s(?=\.[a-z]+$)", "-b", image, flags=re.I)
        results.append(_result(title, price, url, image))
    return results


def crawl_mobiles():
    response = _request(BASE_URL)
    soup = BeautifulSoup(response.text, "html.parser")
    brand_urls = sorted({
        urljoin(BASE_URL, link["href"])
        for link in soup.select("a[href]")
        if re.search(r"(?:^|/)[^/]+_Mobiles_Prices/?$", link["href"], re.I)
    })
    if not brand_urls:
        raise RuntimeError("WhatMobile brand catalogue discovery returned no pages")

    products = {}
    failures = []
    for brand_url in brand_urls:
        try:
            response = _request(brand_url)
            page_products = _parse_catalogue(BeautifulSoup(response.text, "html.parser"), brand_url)
            for product in page_products:
                products[product["url"]] = product
            print(f"  [WhatMobile] {brand_url.rsplit('/', 1)[-1]}: {len(page_products)} products")
        except Exception as exc:
            failures.append(f"{brand_url}: {exc}")
    if failures:
        raise RuntimeError("WhatMobile catalogue incomplete: " + "; ".join(failures[:3]))
    if not products:
        raise RuntimeError("WhatMobile returned no priced products")
    return list(products.values())


def check_price(product_url):
    try:
        response = _request(product_url)
        soup = BeautifulSoup(response.text, "html.parser")
        heading = soup.select_one("h1")
        title = heading.get_text(" ", strip=True) if heading else ""
        price = None
        for element in soup.select(".hdng"):
            if re.search(r"\bRs\.?\s*[\d,]+", element.get_text(" ", strip=True), re.I):
                price = parse_price(element.get_text(" ", strip=True))
                if price:
                    break
        if not price:
            return {"error": "Could not parse price", "url": product_url}
        meta_image = soup.select_one("meta[property='og:image']")
        image = urljoin(product_url, meta_image.get("content", "")) if meta_image else ""
        in_stock = not re.search(r"out of stock|discontinued", title, re.I)
        result = _result(title, price, product_url, image, in_stock)
        result.update({"image_url": image, "error": None})
        return result
    except Exception as exc:
        return {"error": str(exc), "url": product_url}
