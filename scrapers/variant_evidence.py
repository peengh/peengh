"""Corroborate each stock option with the seller's specifications and selected price."""

import json
import re
from collections import defaultdict
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from integrity import capacities
from matching import model_parts
from retailer_claims import claim

from .detail_quotes import allowed, assigned, parse, text

COLLECTION = "https://www.telex.pk/collections/pta-approved-mobiles?page=1"


def collection(html, url):
    d = BeautifulSoup(html, "html.parser")
    if text(d.select_one("h1")).casefold() != "pta approved mobiles":
        raise ValueError("unexpected collection")
    items = {}
    for card in d.select("main article.nc-card .nc-card__link[href]"):
        link = urljoin(url, card["href"]).split("?")[0]
        if allowed("telex", link) and urlsplit(link).path.startswith("/products/"):
            items[link] = (url, text(card))
    nxt = d.select_one("link[rel=next][href]")
    target = urljoin(url, nxt["href"]) if nxt else ""
    if target and not re.fullmatch(re.escape(COLLECTION[:-1]) + r"[1-9][0-9]*", target):
        raise ValueError("unexpected next page")
    return items, target


def specs(s, d):
    if s == "telex":
        data = {
            a.get_text(strip=True): a.find_next_sibling("dd").get_text(" ", strip=True)
            for a in d.select("dl.spec-list dt")
            if a.find_next_sibling("dd")
        }
        for el in d.select("tr"):
            cells = el.select("td,th")
            if len(cells) == 2:
                data.setdefault(text(cells[0]), text(cells[1]))
        vs = assigned(d, r"\bvar meta\s*=\s*")["product"]["variants"]
        data["_variants"] = {str(v["id"]): v["public_title"] for v in vs}
        data["_tags"] = [
            a.get_text(" ", strip=True)[:110]
            for a in d.select("main strong,main p,main b")
            if re.search(
                r"\b(?:gift|refurbished|used phone|non.pta|cpid|open.box|free charger|free earbuds|free buds|bundle)\b",
                a.get_text(" ", strip=True),
                re.I,
            )
        ][:4]
        return data
    if s == "priceoye":
        p = assigned(d, r"window.product_data\s*=\s*")
        return {
            k: str(v)
            for group in json.loads(p["dataSet"]["specification"]).values()
            for row in group
            for k, v in row.items()
        }
    if s == "mega":
        return {
            text(tr.select_one("td.ha")): text(tr.select_one("td.val"))
            for tr in d.select("tr")
            if tr.select_one("td.ha")
        }


def size_set(txt):
    txt = re.sub(r"(\d+)\s*[/,]\s*(?=\d+\s*GB)", r"\1GB / ", txt, flags=re.I)
    return set(capacities(txt))


def valid_memory(q, spec):
    ram = spec.get("RAM", "")
    storage = spec.get("Internal Memory", "")
    if re.search(r"extended|expandable|virtual|dynamic|extendable|\+", ram, re.I):
        first = re.match(
            r"^(\d+)\s*gb\s*(?:ram)?\s*\+\s*\(?\d+\s*gb\s*(?:extended|virtual|extendable|expandable)",
            ram,
            re.I,
        )
        if not first:
            return False
        ram = first[1] + "GB"
    return q["ram"] in size_set(ram) and q["storage"] in size_set(storage)


def telex_proof(r, q, spec, ptas):
    url = r["url"]
    if url not in ptas:
        return "not in TeleX PTA collection"
    if (
        r["final"] != url
        or q["url"].split("?")[0] != url
        or parse_qs(urlsplit(q["url"]).query).get("variant") != [q["sku"]]
    ):
        return "wrong option link"
    ref, title = ptas[url]
    if model_parts(title) != model_parts(q["title"]):
        return "different collection title"
    if q["reason"] not in ("PTA not confirmed", "network or SIM unknown", ""):
        return q["reason"]
    if not q["new"] or q["pta"] == "non_pta":
        return "condition or PTA"
    variants = spec.get("_variants", {})
    if q["sku"] not in variants:
        return "no option id"
    if not valid_memory(q, spec):
        return "memory not corroborated"
    terms = " ".join(
        [title, q["title"], url, *[str(t) for t in variants.values()]]
    ).replace("-", " ")
    if re.search(
        r"\b(?:non ?pta|pta (?:pending|unapproved|not approved)|without pta|used|refurbished|cpid|pre owned|open box|jv|patch(?:ed)?|gift|free|bundle|kit only|monthly|instal+ments?|international|global|usa|china|japan|hk|uae|single sim)\b",
        terms,
        re.I,
    ) or spec.get("_tags"):
        return "contradictory terms"
    if claim(terms, "telex", url, "approved")[0] != "approved":
        return "conflicting seller claim"
    net = {
        "yes": "5g",
        "no": "4g" if spec.get("4G/LTE", "").lower() == "yes" else "",
    }.get(spec.get("5G", "").lower(), "")
    sim = spec.get("SIM Support", "").lower()
    if not net or not re.search(
        r"dual[ -]?(?:nano[ -]?)?sim|sim 1 \+ sim 2|2 nano sims|nano-sim \+ nano-sim",
        sim,
    ):
        return "network or SIM unknown"
    if "dualsim" not in model_parts(q["title"])[2]:
        return "SIM not confirmed in title"
    if re.search(r"\b(?:4g|5g)\b", " ".join(str(v) for v in variants.values()), re.I):
        return "mixed network options"
    if set(model_parts(q["title"])[2]) - {net, "dualsim"}:
        return "model or regional qualifier"
    q.update(
        network=net,
        sim="dualsim",
        pta="approved",
        source=ref,
        option=variants[q["sku"]],
        reason="",
    )
    return ""


def key(q):
    return tuple(q[k] for k in ("brand", "model", "ram", "storage", "network", "sim"))


def selected(q, html):
    d = BeautifulSoup(html, "html.parser")
    form = d.select_one("main form.npdp__form")
    sku = (
        form.select_one('input[name="id"][data-variant-input]')["value"]
        if form
        else None
    )
    button = form.select_one('button[type="submit"].npdp__atc') if form else None
    card = d.select_one("main .npdp__price-box [data-price]")
    amount = int(re.sub(r"[^0-9]", "", text(card))) if card else -1
    identity = model_parts(text(d.select_one("main h1"))) == model_parts(q["title"])
    tier = (
        sku == q["sku"]
        and amount == q["price"]
        and identity
        and button is not None
        and not button.has_attr("disabled")
        and button.get("aria-disabled") != "true"
        and text(button).lower() == "add to cart"
    )

    return tier


def read_quotes(store, url, html, approved):
    d = BeautifulSoup(html, "html.parser")
    quotes = parse(store, url, d)
    if not quotes or store not in {"mega", "priceoye", "telex"}:
        return quotes
    spec = specs(store, d)
    processor = spec.get("Chipset") or spec.get("Processor", "")
    for q in quotes:
        q["raw_url"] = url
        q["processor"] = processor
        if store == "telex":
            q["reason"] = telex_proof({"url": url, "final": url}, q, spec, approved)
        if store == "mega" and re.search(
            r"\bUS/CN\b|\bLATAM\b|\bROW\b", processor, re.I
        ):
            q["reason"] = "multiple regional chipsets"
        if (
            store == "priceoye"
            and not q["reason"]
            and ("RAM" in spec or "Internal Memory" in spec)
            and not valid_memory(q, spec)
        ):
            q["reason"] = "memory not corroborated"
        q["chip"] = (
            re.sub(r"\W", "", m[0].lower())
            if (
                m := re.search(
                    r"Exynos\s*\d+|Helio\s*[a-z]\d+|Dimensity\s*\d+|Snapdragon\D{0,4}\d[+s]?\s*(?:Elite\s*)?Gen\s*\d+",
                    q["processor"],
                    re.I,
                )
            )
            else ""
        )
    return quotes


def hardware_check(quotes):
    groups = defaultdict(lambda: defaultdict(set))
    for q in quotes:
        if not q["reason"] and q.get("chip"):
            groups[key(q)][q["chip"]].add(q["store"])
    for q in quotes:
        if q["reason"]:
            continue
        chips = groups[key(q)]
        if len(chips) > 1:
            agreed = [name for name, stores in chips.items() if len(stores) >= 2]
            if agreed != [q.get("chip")]:
                q["reason"] = "conflicting chipset"
