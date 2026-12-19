"""Parse public product pages. No script execution, guessing SKUs or borrowing a page minimum."""

import json
import re
from urllib.parse import parse_qs, urlsplit, urldefrag
from bs4 import BeautifulSoup
from integrity import BLOCK, memory
from matching import evidence, model_parts
from retailer_claims import claim

HOSTS = {
    "priceoye": "priceoye.pk",
    "mega": "mega.pk",
    "telex": "telex.pk",
    "shophive": "shophive.com",
    "samsung": "samsung.com",
    "alfamall": "alfamall.com",
    "jazz": "jazz.com.pk",
    "zong": "zong.com.pk",
}


def allowed(store, url):
    try:
        u = urlsplit(url)
    except (TypeError, ValueError):
        return False
    domain = HOSTS.get(store)
    return bool(
        domain
        and u.scheme == "https"
        and u.netloc in {domain, "www." + domain}
        and u.path.startswith("/")
        and "\\" not in url
    )


def amount(value):
    s = str(value).strip()
    if not re.fullmatch(
        r"(?:[1-9]\d{2,6}|[1-9]\d{0,2}(?:,\d{3}){1,2})(?:\.0{1,2})?", s
    ):
        raise ValueError("invalid cash price")
    n = int(s.split(".")[0].replace(",", ""))
    if not 500 <= n <= 5000000:
        raise ValueError("price outside supported range")
    return n


def text(node):
    return " ".join(node.stripped_strings).strip() if node else ""


def assigned(soup, pattern):
    for script in soup.select("script"):
        m = re.search(pattern, script.text)
        if m:
            return json.JSONDecoder().raw_decode(script.text[m.end() :])[0]
    raise ValueError("missing product state")


def product(soup):
    items = []
    for e in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(e.text)
        except ValueError:
            continue
        for p in data if isinstance(data, list) else [data]:
            if (
                isinstance(p, dict)
                and p.get("@type") == "Product"
                and p.get("name")
                and p.get("offers")
            ):
                items.append(p)
    if len(items) != 1:
        raise ValueError("ambiguous product")
    return items[0]


def schema(value):
    return str(value).rsplit("/", 1)[-1].casefold()


def quote(
    store,
    url,
    title,
    size,
    price,
    sku,
    *,
    new=False,
    network="",
    sim="",
    pta="",
    option="",
    gift=False,
    stock=True,
):
    ram, storage = memory(size)
    item = dict(
        title=title, ram=ram, storage=storage, condition="new" if new else "unknown"
    )
    identity, confidence = evidence(item)
    brand, model, modes = model_parts(title)
    status, source = claim(title, store, url, pta)
    reason = ""
    if not stock:
        reason = "stock unconfirmed"
    elif gift:
        reason = "gift or bundle"
    elif (
        not sku or not ram or not storage or confidence == "low" or BLOCK.search(title)
    ):
        reason = "identity or memory"
    elif not new or identity[5] != "new":
        reason = "condition unknown"
    elif status != "approved":
        reason = "PTA not confirmed"
    elif network not in ("4g", "5g") or sim not in ("dualsim", "singlesim"):
        reason = "network or SIM unknown"
    elif set(modes) - {network, sim}:
        reason = "conflicting or additional qualifier"
    return dict(
        store=store,
        url=url,
        title=title,
        ram=ram,
        storage=storage,
        price=amount(price),
        sku=str(sku),
        network=network,
        sim=sim,
        option=option,
        new=new,
        pta=status,
        source=source,
        reason=reason,
        brand=brand,
        model=model,
    )


def priceoye(soup, url):
    page = assigned(soup, r"\bwindow\.product_data\s*=\s*")
    cfg = page["product_config"]
    data = page["dataSet"]
    p = product(soup)
    offer = p["offers"]
    if (
        offer.get("priceCurrency") != "PKR"
        or offer.get("url") != url
        or str(data["id"]) != str(cfg["selectedProductId"])
        or data["title"] != p["name"]
        or schema(offer.get("itemCondition")) != "newcondition"
        or schema(offer.get("availability")) != "instock"
    ):
        raise ValueError("default product mismatch")
    specs = {
        k: str(v).lower()
        for group in json.loads(data["specification"]).values()
        for row in group
        for k, v in row.items()
    }
    network = {"yes": "5g", "no": "4g" if specs.get("4G/LTE") == "yes" else ""}.get(
        specs.get("5G"), ""
    )
    sim = (
        "dualsim"
        if re.search(
            r"dual[- ]?sim|sim 1 \+ sim 2|2 nano sims|nano-sim \+ nano-sim",
            specs.get("SIM Support", ""),
        )
        else ""
    )
    sizes = {
        n.get("data-vars-value") for n in soup.select('[data-vars-location="storage"]')
    }
    found = False
    result = []
    seen = set()
    for colour, options in cfg["dataPrices"].items():
        for size, offers in options.items():
            if size not in sizes:
                continue
            for row in offers:
                if (
                    str(row["product_id"]) != str(data["id"])
                    or str(row["store_id"]) != "9999"
                    or row["store_name"].lower() != "priceoye"
                ):
                    continue
                key = str(row["flavor_id"])
                if not key.isdigit() or key in seen:
                    raise ValueError("ambiguous option")
                seen.add(key)
                price = amount(row["product_price"])
                active = (
                    row["product_availability"].lower() == "in stock"
                    and str(row["product_availability_index"]) == "1"
                    and int(row["stock_qty"]) > 0
                )
                if key == str(cfg["selectedFlavorId"]):
                    if (
                        colour != cfg["selectedColor"]
                        or size != cfg["selectedSize"]
                        or price != amount(cfg["selectedStorePrice"])
                        or price != amount(offer["price"])
                    ):
                        raise ValueError("inconsistent selected price")
                    found = active
                if active:
                    result.append(
                        quote(
                            "priceoye",
                            url,
                            p["name"],
                            size,
                            price,
                            key,
                            new=True,
                            sim=sim,
                            network=network,
                            option=colour.replace("_", " ").title(),
                            gift=bool(row.get("gift")),
                        )
                    )
    # A generic InStock flag can coexist with a completely sold-out flavour matrix.
    if str(cfg["selectedFlavorId"]) not in seen:
        raise ValueError("missing selected option")
    if not found and result:
        raise ValueError("selected option unavailable")
    return result


def meta_price(soup):
    if soup.select_one('meta[property="product:price:currency"]')["content"] != "PKR":
        raise ValueError("currency")
    return amount(soup.select_one('meta[property="product:price:amount"]')["content"])


def mega(soup, url):
    title = text(soup.select_one("h2.product-title"))
    sku = text(soup.select_one("#sku"))
    if not sku.isdigit() or not urlsplit(url).path.startswith(
        "/mobiles_products/" + sku + "/"
    ):
        raise ValueError("SKU mismatch")
    if not text(soup.select_one(".stock-detail")).lower().startswith("stock info:"):
        raise ValueError("missing stock statement")
    if not re.match(
        r"Stock Info:\s*Available(?:\s+Warranty:|$)",
        text(soup.select_one(".stock-detail")),
        re.I,
    ):
        return []
    conditions = [
        text(n).lower()
        for n in soup.select(".condition-div")
        if "condition" in text(n).lower()
    ]
    price = meta_price(soup)
    if price != amount(soup.select_one(".desc-price[content]")["content"]):
        raise ValueError("price mismatch")
    specs = {}
    for tr in soup.select("tr"):
        k = text(tr.select_one("td.ha")).lower()
        v = text(tr.select_one("td.val")).lower()
        if k not in {
            "ram",
            "internal storage space",
            "5g support",
            "dual sim card support",
            "pta approved",
            "4g lte",
        }:
            continue
        if k in specs and specs[k] != v:
            raise ValueError("inconsistent specification")
        specs[k] = v
    ram = re.sub(r"\s*\+\s*\d+\s*gb extended ram$", "", specs.get("ram", ""))
    size = ram + " " + specs.get("internal storage space", "")
    # The table can supply missing RAM. A contradictory title never wins.
    if not all(memory(size)) or any(
        a is not None and a != b for a, b in zip(memory(title), memory(size))
    ):
        raise ValueError("memory mismatch")
    net = {"yes": "5g", "no": "4g" if specs.get("4g lte") == "yes" else ""}.get(
        specs.get("5g support"), ""
    )
    sim = {"yes": "dualsim", "no": "singlesim"}.get(
        specs.get("dual sim card support"), ""
    )
    return [
        quote(
            "mega",
            url,
            title,
            size,
            price,
            sku,
            new=conditions == ["item condition: new"],
            network=net,
            sim=sim,
            pta=specs.get("pta approved", ""),
        )
    ]


def telex(soup, url):
    p = product(soup)
    variants = assigned(soup, r"\bvar meta\s*=\s*")["product"]
    if urlsplit(url).path.rstrip("/") != "/products/" + variants["handle"]:
        raise ValueError("handle")
    index = {str(v["id"]): v for v in variants["variants"]}
    rows = []
    for o in p["offers"]:
        link = urlsplit(o["url"])
        if not allowed("telex", o["url"]) or link.path != urlsplit(url).path:
            continue
        key = parse_qs(link.query)["variant"][0]
        v = index[key]
        if (
            (o.get("sku") and v.get("sku") != o["sku"])
            or v["price"] != amount(o["price"]) * 100
            or o["priceCurrency"] != "PKR"
            or schema(o["availability"]) != "instock"
        ):
            continue
        rows.append(
            quote(
                "telex",
                o["url"],
                p["name"],
                v["public_title"],
                o["price"],
                key,
                new=schema(o.get("itemCondition")) == "newcondition",
            )
        )
    return rows


def parse(store, url, html):
    url = urldefrag(url)[0]
    if not allowed(store, url):
        raise ValueError("unexpected retailer URL")
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, "html.parser")
    if store == "priceoye":
        return priceoye(soup, url)
    if store == "mega":
        return mega(soup, url)
    if store == "telex":
        return telex(soup, url)
    if store == "shophive":
        title = text(soup.select_one("h1"))
        if not soup.select_one(".stock.available"):
            return []
        price = meta_price(soup)
        if price != amount(
            soup.select_one('.product-info-main [data-price-type="finalPrice"]')[
                "data-price-amount"
            ]
        ):
            raise ValueError("price mismatch")
        return [quote(store, url, title, title, price, url)]
    if store == "samsung":
        codes = parse_qs(urlsplit(url).query).get("modelCode")
        if codes:
            if len(codes) != 1 or not re.fullmatch(r"SM-[A-Z0-9]+", codes[0]):
                raise ValueError("ambiguous model code")
            found = []
            for node in soup.select('script[type="application/ld+json"]'):
                try:
                    doc = json.loads(node.text)
                except ValueError:
                    continue
                for group in doc if isinstance(doc, list) else [doc]:
                    if isinstance(group, dict) and group.get("@type") == "ProductGroup":
                        found.extend(
                            v
                            for v in group.get("hasVariant", [])
                            if v.get("sku") == codes[0]
                        )
            if len(found) != 1:
                raise ValueError("missing or ambiguous Samsung SKU")
            v = found[0]
            offer = v["offers"]
            link = urlsplit(offer["url"])
            if (
                not allowed(store, offer["url"])
                or link.path != urlsplit(url).path
                or link.query not in (codes[0], "modelCode=" + codes[0])
                or offer.get("priceCurrency") != "PKR"
                or schema(offer.get("availability")) != "instock"
            ):
                return []
            prop = v.get("additionalProperty", {})
            size = prop.get("value", "") if prop.get("name") == "storage" else ""
            return [
                quote(
                    store,
                    url,
                    "Samsung " + v["name"],
                    size,
                    offer["price"],
                    codes[0],
                    new=schema(offer.get("itemCondition")) == "newcondition",
                )
            ]
        p = product(soup)
        o = p["offers"]
        if (
            o["url"] != url
            or o["priceCurrency"] != "PKR"
            or schema(o["availability"]) != "instock"
        ):
            return []
        specs = [text(n) for n in soup.select('li[class*="spec__content-item"]')]
        sizes = [
            m[1] + "GB"
            for t in specs
            if (m := re.fullmatch(r"(?:Memory_|Storage )\(GB\) (\d+)", t))
        ]
        return [
            quote(
                store,
                url,
                "Samsung " + p["name"],
                " ".join(sizes),
                o["price"],
                p["sku"],
            )
        ]
    if store == "jazz":
        variants = json.loads(
            soup.select_one("form[data-product_variations]")["data-product_variations"]
        )
        return [
            quote(
                store,
                url,
                text(soup.select_one("h1")),
                v["attributes"].get("attribute_storage", ""),
                v["display_price"],
                v["variation_id"],
                option=v["attributes"].get("attribute_color", ""),
            )
            for v in variants
            if all(
                v.get(k) is True
                for k in (
                    "is_in_stock",
                    "is_purchasable",
                    "variation_is_active",
                    "variation_is_visible",
                )
            )
            and not v.get("is_on_backorder")
        ]
    if store == "zong":
        if urlsplit(url).path != "/devices/samsung-a-series":
            return []
        return [
            quote(
                store,
                url,
                "Samsung Galaxy " + text(n.select_one(".s26-variant")),
                text(n.select_one(".s26-storage")),
                text(n.select_one(".s26-price")).removeprefix("Rs.").strip(),
                str(i),
                stock=False,
            )
            for i, n in enumerate(soup.select(".s26-price-card"), 1)
        ]
    if store == "alfamall":
        from .alfamall import _extract_products

        return [
            quote(store, url, r["title"], r["title"], r["price"], url)
            for r in _extract_products(soup)
            if r["url"] == url and r["in_stock"]
        ]
    return []
