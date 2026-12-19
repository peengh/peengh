"""AlfaMall scraper using product data embedded in its Next.js pages."""
import json
import re
from itertools import count
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup

from catalogue import canonical_brand
from image_resolver import save_scraped_image
from .utils import parse_price, parse_ram, parse_storage, rate_limited_request

BASE_URL = "https://alfamall.com"
CATEGORY_URL = f"{BASE_URL}/mobile-phones-tablets/smart-phones"
NON_PHONES = re.compile(
    r"\b(?:buds|earbuds|headphones?|smartwatch|smart\s+watch|tablet|ipad|"
    r"adapter|chargers?|cables?|cases?|covers?|handsfree|power\s+bank)\b",
    re.I,
)


def _request(url):
    return rate_limited_request(url, "alfamall", min_delay=1.5, max_delay=3.0, timeout=30)


def _records(soup):
    records = {}
    for script in soup.select("script"):
        match = re.fullmatch(
            r'self\.__next_f\.push\(\[1,(".*")\]\)', script.get_text(), re.S
        )
        if not match:
            continue
        try:
            decoded = json.loads(match.group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        for line in decoded.splitlines():
            record = re.match(r"^([0-9a-f]+):(\{.*\}|\[.*\])$", line, re.S)
            if not record:
                continue
            try:
                records[record.group(1)] = json.loads(record.group(2))
            except json.JSONDecodeError:
                pass
    return records


def _resolve(records, value):
    if isinstance(value, str) and value.startswith("$"):
        return records.get(value[1:], {})
    return value


def _clean_title(raw_title):
    title = re.sub(
        r"(\d+)\s*GB\s*\|\s*(\d+)(?=\s*\))",
        r"\1GB RAM \2GB", raw_title, flags=re.I,
    )
    title = re.sub(
        r"(\d+)\s*GB\s*\+\s*\d+\s*GB\s*EXTENDED\s+RAM",
        r"\1GB RAM", title, flags=re.I,
    )
    title = re.split(
        r"\b(?:EASY\s+MONTHLY|ON\s+EASY|INSTALLMENTS?|INSTALMENTS?|BY|AT\s+0%)\b",
        title, maxsplit=1, flags=re.I,
    )[0]
    title = re.sub(r"\bMOBILE\s+PHONE\b", " ", title, flags=re.I)
    title = re.sub(r"\bROM\b", " ", title, flags=re.I)
    title = re.sub(r"[()|_]", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" -")
    from retailer_claims import explicit_status
    if explicit_status(raw_title)=="non_pta" and explicit_status(title)!="non_pta":
        title += " Non-PTA"
    elif explicit_status(raw_title)=="approved" and explicit_status(title)=="unknown":
        title += " PTA Approved"
    if (
        re.search(r"official\s+(?:brand\s+)?warranty|official\s+product.*year", raw_title, re.I)
        and not re.search(r"\bOFFICIAL\s+WARRANTY\b", title, re.I)
    ):
        title += " Official Warranty"
    if re.search(r"\b(?:used|like\s+new|refurbished)\b", raw_title, re.I):
        title += " Used"
    return re.sub(r"\s+", " ", title).strip()


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _extract_products(soup):
    records = _records(soup)
    results = []
    for root in records.values():
        for record in _walk(root):
            if not all(key in record for key in ("title", "handle", "images", "sold_out")):
                continue
            raw_title = str(record["title"])
            if (NON_PHONES.search(raw_title) or record.get("is_bnpl") or record.get("pre_order")
                    or re.search(r"instal+ments?|monthly|down payment|pay later|markup", raw_title+" "+str(record["handle"]), re.I)):
                continue
            if "variant_detail" in record:
                variants = [record]
            else:
                variants = record.get("variants") or []
            variant_details = [
                _resolve(records, variant.get("variant_detail"))
                for variant in variants if isinstance(variant, dict)
            ]
            variant_details = [variant for variant in variant_details if isinstance(variant, dict)]
            available = [variant for variant in variant_details if not variant.get("sold_out")]
            variant = min(
                available or variant_details,
                key=lambda item: parse_price(item.get("discounted_price")) or float("inf"),
                default={},
            )
            price = parse_price(variant.get("discounted_price"))
            if not price:
                continue
            # A minimum across unnamed options cannot substantiate one SKU.
            # Retain colour duplicates only if all options state the same memory.
            from integrity import memory
            if len(variant_details)>1:
                sizes={memory(str(v.get("title") or v.get("name") or "")) for v in variant_details}
                if sizes!={memory(raw_title)} or (None,None) in sizes:
                    continue
            if re.search(r"\b(?:deposit|per month|monthly only|down payment|instal+ments? only|exchange only|buy now pay later)\b",raw_title,re.I):
                continue
            title = _clean_title(raw_title)
            handle = str(record["handle"]).strip("/")
            if not title or not handle:
                continue
            images = _resolve(records, record["images"])
            image = images[0] if isinstance(images, list) and images else record.get("img_url", "")
            if isinstance(image, dict):
                image = image.get("cdn_link") or image.get("url") or ""
            url = f"{BASE_URL}/{quote(handle, safe='')}"
            brand = canonical_brand(title.split()[0])
            if image:
                save_scraped_image(
                    brand=brand, title=title, image_url=image,
                    source="alfamall", source_url=url,
                )
            results.append({
                "title": title,
                "price": price,
                "url": url,
                "image": image,
                "image_url": image,
                "storage": parse_storage(title),
                "ram": parse_ram(title),
                "in_stock": not bool(record["sold_out"] or variant.get("sold_out")),
                "error": None,
            })
    return results


def scrape_category(limit=250):
    products = {}
    seen = set()
    empty = 0
    for page in count(1):
        url = CATEGORY_URL if page == 1 else f"{CATEGORY_URL}?page={page}"
        response = _request(url)
        soup = BeautifulSoup(response.text, "html.parser")
        # Pages containing only financing or unavailable stock can precede cash offers.
        handles = {item["handle"] for root in _records(soup).values() for item in _walk(root)
                   if all(k in item for k in ("handle","title","images","sold_out"))}
        if not handles - seen:
            # The marketplace sometimes returns empty intermediate pages.
            empty += 1
            if empty >= 5:
                break
            continue
        empty = 0
        seen.update(handles)
        page_products = _extract_products(soup)
        new_products = [product for product in page_products if product["url"] not in products]
        for product in new_products:
            products[product["url"]] = product
        print(f"  [AlfaMall] Page {page}: {len(new_products)} products")
        if limit is not None and len(products) >= limit:
            break
    if not products:
        raise RuntimeError("AlfaMall returned no priced products")
    return list(products.values())[:limit]


def check_price(product_url):
    try:
        response = _request(product_url)
        products = _extract_products(BeautifulSoup(response.text, "html.parser"))
        handle = unquote(urlsplit(product_url).path).strip("/")
        product = next(
            (item for item in products if unquote(urlsplit(item["url"]).path).strip("/") == handle),
            None,
        )
        if not product:
            return {"error": "Could not parse AlfaMall product data", "url": product_url}
        product["url"] = product_url
        return product
    except Exception as exc:
        return {"error": str(exc), "url": product_url}
