"""Join retailers by model and variant evidence, never by price.

The family key is for navigation and diagnostics only. A configuration key
can share a product, but it cannot by itself establish PTA status, condition,
or hardware eligibility for a price gap. Missing fields are not wildcards.
"""
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import re

from catalogue import BRAND_ALIASES, COLORS, canonical_brand, classify_condition
from integrity import memory, clean, BLOCK, capacities

COLOUR = re.compile(r"\b(?:"+"|".join(map(re.escape,COLORS))+r")\b",re.I)
SIZE = re.compile(r"(?<!\w)(?:\d{1,2}\s*(?:gb)?\s*/\s*\d{2,4}\s*(?:gb)?|\d+\s*(?:gb|tb))\b",re.I)
INFO = re.compile(r"\b(?:ram|storage|rom|brand new|box ?packed|sealed|new|official|seller|with|factory unlocked|pta aproved|approved|warranty|retail pack|pakistan|color|colour)\b",re.I)
MODES = re.compile(r"\b(?:[45]g|lte|dual[ -]?sim|single[ -]?sim|e[ -]?sim|global|international|japan|usa|china|hk|uae|local)\b",re.I)
AMBIG = re.compile(r"extended|virtual|expandable|dynamic|(?:\d+\s*(?:gb)?)\s*\+\s*\d+\s*gb",re.I)
TERMS = re.compile(r"instal+ment|bank offer|markup|down payment|per month|deposit|exchange only",re.I)
MERCHANT_PROMOTION = re.compile(r"\b(?:with\s+)?free\s+surprise\s+gift\s+electro\s+ease\b",re.I)


def product_title(value):
    return " ".join(MERCHANT_PROMOTION.sub(" ", str(value or "")).split())


def normal(value):
    return re.sub(r"[^a-z0-9]","",str(value or "").casefold())


@lru_cache(maxsize=16384)
def model_parts(title, brand_hint=""):
    title=clean(product_title(title))
    first=(title or " ").split()
    if not first:
        return "","",()
    brand=canonical_brand(first[0])
    if re.match(r"^one\s+plus\b",title,re.I):
        brand="OnePlus"
    if brand not in BRAND_ALIASES:
        brand=canonical_brand(brand_hint) if brand_hint else brand
    base=title.casefold()
    # Keep Redmi / POCO / Pixel / iPhone lines. Samsung and Galaxy are aliases.
    if brand=="OnePlus":
        base=re.sub(r"^one\s*plus\b","",base)
    elif brand in {"Digit","MeMobile","XMobile","E-Tachi","QMobile"}:
        alternatives=sorted({brand,*BRAND_ALIASES[brand]},key=len,reverse=True)
        base=re.sub(r"^(?:"+"|".join(map(re.escape,alternatives))+r")\b","",base,flags=re.I)
    elif brand=="VGO Tel":
        base=re.sub(r"^vgo\s*tel\b","",base)
    else:
        base=re.sub(r"^"+re.escape(brand.lower())+r"\b","",base)
    if brand=="Samsung":
        base=re.sub(r"^\s*galaxy\b","",base)
    base=re.sub(r"\bawesome\s+(?:graygreen|grey|gray|navy|charcoal|charcol|lavender|lilac|black|white)\b"," ",base)
    base=re.sub(r"\b(?:light|dark)\s+(?=violet|blue|gray|green|grey)"," ",base)
    modes=tuple(sorted(set(normal(v) for v in MODES.findall(base))))
    base=MODES.sub(" ",base)
    base=re.sub(r"\b(\d{1,2})\s*(?:gb)?\s*(?:ram\s*)?\+\s*(\d{2,4})\s*gb\b",r"\1gb \2gb",base)
    base=SIZE.sub(" ",base)
    base=COLOUR.sub(" ",INFO.sub(" ",base))
    base=re.sub(r"(?<=\w)\+"," plus ",base)
    return brand.casefold(),normal(base),modes


@lru_cache(maxsize=16384)
def family_key(title):
    brand,base,_=model_parts(title)
    if not base or not re.search(r"\d",base) or BLOCK.search(title):
        return ""
    return brand+":"+base


def field_number(value,ram):
    v=str(value or "").strip()
    if v.isdigit():
        v+="GB"
    return memory(v)[0 if ram else 1]


def evidence(item):
    title=item["title"]
    brand,base,modes=model_parts(title,item.get("brand") or "")
    a,b=memory(title)
    r=field_number(item.get("ram"),True)
    s=field_number(item.get("storage"),False)
    conflict=bool((a and r and a!=r) or (b and s and b!=s))
    values=set(capacities(title))
    ambiguous=(AMBIG.search(title) and not (a and b)) or len({v for v in values if v>=32})>1 or len({v for v in values if v<=24})>1
    if not ambiguous:
        a,b=a or r,b or s
    condition=classify_condition(title)
    stated=str(item.get("condition") or "").lower().strip()
    if condition=="unknown" and stated in {"new","refurbished","used","open box"}:
        condition=stated
    identifiers=tuple(str(item.get(k) or "").strip().upper() for k in
                      ("gtin","model_number","region","network","sim"))
    identity=(brand,base,a,b,modes,condition,identifiers)
    if (not base or not re.search(r"\d",base) or conflict or ambiguous or BLOCK.search(title)
            or TERMS.search(title) or condition not in {"new","unknown"}
            or (("4g" in modes or "lte" in modes) and "5g" in modes)
            or ("dualsim" in modes and "singlesim" in modes)
            or any(not (lo<=int(val)<=hi) for val,lo,hi in ((a,1,24),(b,32,4096)) if val is not None)):
        return identity,"low"
    return identity,("high" if a and b and condition=="new" else "medium")


def signature(item):
    """Opaque origin only for cases unsuitable even for model-level matching."""
    identity,confidence=evidence(item)
    if confidence=="low":
        identity+=(item.get("store"),item.get("url"))
    return identity


def grouping_key(item):
    return "V3:"+hashlib.sha256(repr(signature(item)).encode()).hexdigest()


def source_groups(items):
    groups=defaultdict(list)
    for item in items:
        groups[grouping_key(item)].append(item)
    return dict(groups)


def catalogue_index(conn):
    """Reuse existing IDs only where the *retailer* and target both agree.

    Old URLs keep their product. A new URL can join exactly one matching
    destination. A model-only title cannot inherit a curated sibling's RAM.
    """
    has_meta=conn.execute("SELECT 1 FROM sqlite_master WHERE name='listing_evidence'").fetchone()
    extra="LEFT JOIN listing_evidence l ON l.offer_id=o.id AND l.raw_title=o.title AND l.raw_url=o.url AND datetime(l.checked)=datetime(o.last_checked)" if has_meta else ""
    meta="l.evidence_json" if has_meta else "NULL"
    keys=defaultdict(set)
    origins={}
    for row in conn.execute(f"""SELECT o.id,o.product_id,o.title,o.url,o.condition,r.slug,p.title target,
            p.ram,p.storage,{meta} metadata FROM offers o JOIN products p ON o.product_id=p.id
            JOIN retailers r ON r.id=o.retailer_id {extra} ORDER BY o.in_stock DESC,o.id"""):
        try:
            item=json.loads(row["metadata"] or "{}")
        except (TypeError,ValueError):
            item={}
        if not isinstance(item,dict):
            item={}
        item.update(title=row["title"],url=row["url"],store=row["slug"],condition=row["condition"])
        key,confidence=evidence(item)
        origins.setdefault((row["slug"],row["url"]),(row["product_id"],key))
        if confidence=="low" or model_parts(row["target"])[:2]!=key[:2]:
            continue
        variant=(field_number(row["ram"],True),field_number(row["storage"],False))
        if variant!=key[2:4] or row["product_id"] is None:
            continue
        keys[grouping_key(item)].add(row["product_id"])
    return {k:next(iter(ids)) for k,ids in keys.items() if len(ids)==1},origins


def source_changed(old,new):
    if old[:5]!=new[:5] or (old[5]!="unknown" and new[5]!=old[5]):
        return True
    return any(a and a!=b for a,b in zip(old[6],new[6]))


def family_coverage(conn):
    """Count retailers once per model, including different configurations.

    Do not combine explicit 4G and 5G models. A network-unspecified listing
    cannot bridge two conflicting editions. This never moves an offer.
    """
    rows=conn.execute("""SELECT e.id,e.product_id,e.retailer_id,e.pta_status,e.title,
        p.title product,p.slug,r.name store FROM eligible e JOIN products p ON e.product_id=p.id
        JOIN retailers r ON r.id=e.retailer_id ORDER BY e.id""")
    by_base=defaultdict(list)
    for row in rows:
        base=family_key(row["title"])
        target=family_key(row["product"])
        if not base or base!=target:
            base="id:"+str(row["product_id"])
        modes=model_parts(row["title"])[2]
        network="5G" if "5g" in modes else "4G" if "4g" in modes or "lte" in modes else ""
        by_base[base].append((network,dict(row)))
    result={}
    for base,items in by_base.items():
        networks={net for net,row in items if net}
        for net,row in items:
            key=base+("/"+(net or "unspecified") if len(networks)>1 else "")
            result.setdefault(key,[]).append(row)
    return result


def family_links(conn,product_id):
    related={}
    for group in family_coverage(conn).values():
        if not any(r["product_id"]==product_id for r in group):
            continue
        for row in group:
            if row["product_id"]!=product_id:
                related.setdefault(row["slug"], {**row, "product": clean(row["product"])})
    return sorted(related.values(),key=lambda r:r["product"])
