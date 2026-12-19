from integrity import specs, capacities
import re

from catalogue import FEATURE_PHONE_BRANDS


BUDGET_OPTIONS = (
    (30000, "Under Rs 30,000"),
    (50000, "Rs 30,000–50,000"),
    (100000, "Rs 50,000–100,000"),
    (150000, "Rs 100,000–150,000"),
    (250000, "Rs 150,000–250,000"),
    (0, "Above Rs 250,000"),
)
BUDGET_RANGES = {
    30000: (None, 29999),
    50000: (30000, 50000),
    100000: (50001, 100000),
    150000: (100001, 150000),
    250000: (150001, 250000),
    0: (250001, None),
}

PRIORITY_OPTIONS = {
    "camera": "Camera",
    "value": "Value for money",
    "performance": "Gaming and performance",
    "battery": "Battery life",
    "display": "Display quality",
    "longevity": "Use for several years",
}

BRAND_OPTIONS = {
    "any": "Any brand",
    "Samsung": "Samsung",
    "Apple": "Apple",
    "Xiaomi": "Xiaomi / Redmi / POCO",
    "Infinix-Tecno": "Infinix / Tecno",
    "Vivo-Oppo": "Vivo / Oppo",
    "Google-OnePlus": "Google / OnePlus",
    **{name:name for name in ("Oppo","Vivo","Tecno","Infinix","Google","OnePlus","Realme","Honor","Dcode","Sego","Motorola","Nokia","Itel")},
    "other": "Other brands",
}

USE_OPTIONS = {
    "everyday": "Everyday use",
    "photography": "Photography and videos",
    "gaming": "Gaming",
    "business": "Business and productivity",
    "social": "Social media and entertainment",
}

BRAND_GROUPS = {
    "Infinix-Tecno": {"Infinix", "Tecno"},
    "Vivo-Oppo": {"Vivo", "Oppo"},
    "Google-OnePlus": {"Google", "OnePlus"},
}

KNOWN_BRANDS = {
    "Samsung", "Apple", "Xiaomi", "Infinix", "Tecno", "Vivo", "Oppo", "Google", "OnePlus"
}


def _capacity_gb(value):
    match = re.search(r"(\d+)\s*(GB|TB)", str(value or ""), re.I)
    if not match:
        return 0
    return int(match.group(1)) * (1024 if match.group(2).upper() == "TB" else 1)


def money_bounds(text):
    text=re.sub(r"(?<=\d),(?=\d{3}\b)","",str(text or "").lower())
    pattern=r"(?<![\w.])(\d{1,9}(?:\.\d+)?)\s*(lakhs?|lacs?|haza{1,2}r|thousand|k|million|m)?(?!\w|\s*(?:gb|tb|mb|mp|mah|hz|years?)\b)"
    values=[]
    for m in re.finditer(pattern,text):
        n=float(m[1])
        unit=m[2] or ""
        if not unit and re.search(r"\b(?:nokia|itel|snapdragon|dimensity|exynos|pixel|iphone|redmi|poco|reno|note|galaxy)\s*$",text[:m.start()]):
            continue
        if not unit and n<500 and not re.search(r"(?:under|below|rs\.?|pkr|budget|above)\s*$",text[:m.start()]):
            continue
        factor=100000 if unit.startswith("la") else 1000000 if unit.startswith("m") else 1000 if unit else 1
        values.append((int(n*factor),m.start(),m.end()))
    if not values:
        return None,None
    first,start,end=values[0]
    if len(values)>1 and re.search(r"[-–]|\b(to|and|se|under|below)\b",text[end:values[1][1]]):
        return first,values[1][0]
    if re.search(r"(above|over|minimum|at least|more than)\s*(?:rs\.?|pkr)?\s*$",text[:start]):
        return first,None
    return None,first


def _parse_money(text):
    return money_bounds(text)[1]


def _natural_language_preferences(text):
    lowered = (text or "").lower()
    priorities = []
    for terms, priority in (
        (("value","paisa","worth"), "value"),
        (("camera", "photo", "selfie", "video"), "camera"),
        (("battery", "charging", "all day"), "battery"),
        (("gaming", "performance", "fast", "smooth"), "performance"),
        (("display", "screen", "amoled"), "display"),
        (("three years", "3 years", "four years", "4 years", "last", "future"), "longevity"),
    ):
        if any(term in lowered for term in terms):
            priorities.append(priority)

    storage = None
    capacities = []
    for match in re.finditer(r"(\d+)\s*(GB|TB)", text or "", re.I):
        following = (text or "")[match.end():match.end() + 8].lower()
        if not re.match(r"\s*ram\b", following):
            capacities.append(int(match.group(1)) * (1024 if match.group(2).upper() == "TB" else 1))
    if capacities:
        storage = max(capacities)

    brand = None
    for terms, value in (
        (("samsung", "galaxy"), "Samsung"),
        (("apple", "iphone"), "Apple"),
        (("xiaomi", "redmi", "poco"), "Xiaomi"),
        (("infinix", "tecno"), "Infinix-Tecno"),
        (("vivo", "oppo"), "Vivo-Oppo"),
        (("google", "pixel"), "Google"),
        (("oneplus",), "OnePlus"),
    ):
        if any(re.search(r"\b{}\b".format(re.escape(term)), lowered) for term in terms):
            brand = value
            break

    for name in BRAND_OPTIONS:
        if name not in {"any","other"} and "-" not in name and re.search(r"\b"+re.escape(name.lower())+r"\b",lowered):
            brand=name
            break
    use = None
    if any(term in lowered for term in ("photo", "camera", "video")):
        use = "photography"
    elif "gaming" in lowered:
        use = "gaming"
    elif any(term in lowered for term in ("business", "work", "productivity")):
        use = "business"
    elif any(term in lowered for term in ("social", "entertainment", "streaming")):
        use = "social"

    return {
        "budget_max": _parse_money(text),
        "priorities": priorities,
        "storage": storage,
        "brand": brand,
        "use": use,
        "pta": (
            "both" if re.search(r"\b(?:both|compare\s+pta\s+and\s+non[- ]pta)\b", lowered)
            else "non_pta" if re.search(r"\bnon[- ]pta\b", lowered)
            else "approved" if re.search(r"\b(?:pta[- ]?approved|approved\s+only)\b", lowered)
            else None
        ),
    }


def parse_preferences(args):
    needs = (args.get("needs") or "").strip()[:500]
    inferred = _natural_language_preferences(needs)
    explicit_priorities = list(dict.fromkeys(item for item in args.getlist("priorities") if item in PRIORITY_OPTIONS))
    pair=re.search(r"\b(\d{1,2})\s*(?:GB)?\s*/\s*(32|64|128|256|512|1024)\s*(?:GB)?\b",needs,re.I)

    try:
        budget_choice = int(args.get("budget", ""))
    except (TypeError, ValueError):
        budget_choice = None
    if budget_choice not in BUDGET_RANGES:
        budget_choice = None
    try:
        storage = int(args.get("storage", ""))
    except (TypeError, ValueError):
        storage = None

    brand = args.get("brand") or "any"
    if not args.get("brand") and inferred["brand"]:
        brand=inferred["brand"]
    if brand not in BRAND_OPTIONS:
        brand = "any"
    use = args.get("use") or inferred["use"] or "everyday"
    if use not in USE_OPTIONS:
        use = "everyday"
    pta = args.get("pta") or inferred["pta"] or "approved"
    if pta not in {"approved", "any", "both", "non_pta","unknown","likely_approved"}:
        pta = "approved"

    budget_min, budget_max = BUDGET_RANGES.get(
        budget_choice, money_bounds(needs)
    )
    return {
        "needs": needs,
        "ram": int(m[1]) if (m:=re.search(r"\b(\d{1,3})\s*gb\s*ram\b",needs,re.I)) else int(pair[1]) if pair else None,
        "model": model_terms(needs),
        "budget_choice": budget_choice,
        "budget_min": budget_min,
        "budget_max": budget_max,
        "priorities": explicit_priorities or inferred["priorities"],
        "storage": storage if "storage" in args else int(pair[2]) if pair else inferred["storage"],
        "brand": brand,
        "use": use,
        "pta": pta,
        "submitted": bool(needs or args.get("find")=="1" or explicit_priorities or budget_choice is not None),
    }


def model_terms(text):
    """Keep device lines and edition suffixes, ignoring memory and budget units."""
    value=re.sub(r"(?<=\d)\+(?!\d)", " plus ", text.lower())
    value=re.sub(r"\b\d{1,2}\s*(?:gb)?\s*/\s*\d{2,4}\s*(?:gb)?\b"," ",value)
    value=re.sub(r"\b\d+\s*(?:gb|tb|mp|mah|hz)\b"," ",value)
    match=re.search(r"\b(?:iphone\s*(?:se(?:\s*20\d\d)?|\d{1,2}[a-z]?)|(?:pixel|reno|redmi(?:\s+note)?|note|nord(?:\s+ce)?|oneplus|spark|camon|hot|narzo|nokia|find\s+x|honor|realme)\s*\d{1,4}[a-z]?|[aszmfyvx]\d{1,3}[a-z]{0,2}|z\s*(?:flip|fold)\s*\d+|poco\s*[a-z]\d{1,3})(?:\s*(?:pro\s*max|pro\s*plus|pro|plus|ultra|lite|neo|air|fe|max|mini|se|xl))*\b",value)
    return re.sub(r"\s+","",match[0]) if match else ""


def _specifications(product):
    return product.get("resolved") or specs(product)


def _metrics(product):
    specs = _specifications(product)
    def single(field):
        values=set(capacities(specs.get(field)))
        return next(iter(values)) if len(values)==1 else 0
    camera_text = _rear_camera(specs.get("camera", ""))
    camera_match = re.findall(r"(\d+(?:\.\d+)?)\s*MP", camera_text, re.I)
    battery_match = re.search(r"(\d{3,5})\s*mAh", specs.get("battery", ""), re.I)
    display = specs.get("display", "")
    refresh_rates = [int(value) for value in re.findall(r"(\d{2,3})\s*Hz", display, re.I)]
    return {
        "specs": specs,
        "ram": single("ram"),
        "storage": single("storage"),
        "camera_mp": float(camera_match[0]) if camera_match else None,
        "battery_mah": int(battery_match.group(1)) if battery_match else None,
        "display": display,
        "refresh_rate": max(refresh_rates, default=None),
        "chipset": specs.get("chipset", ""),
    }


def _chipset_score(chipset):
    lowered = (chipset or "").lower()
    if not lowered:
        return None
    if "snapdragon 8" in lowered or "dimensity 9" in lowered:
        return 0.95
    if "snapdragon 7" in lowered or "dimensity 8" in lowered:
        return 0.82
    if re.search(r"apple a\d+", lowered):
        generation = int(re.search(r"apple a(\d+)", lowered).group(1))
        return min(0.95, 0.65 + max(0, generation - 12) * 0.04)
    if "tensor" in lowered:
        return 0.78
    if "snapdragon 6" in lowered or "dimensity 7" in lowered:
        return 0.7
    if "exynos" in lowered or "dimensity 6" in lowered:
        return 0.64
    if "helio" in lowered or "snapdragon 4" in lowered:
        return 0.52
    if "unisoc" in lowered:
        return 0.44
    return 0.55


def _rear_camera(text):
    text=re.split(r"\b(?:front|selfie)(?: camera)?\s*:",text or "",maxsplit=1,flags=re.I)[0].lower()
    feature=r"(?:ois|optical image stabili[sz]ation|4k|8k|telephoto|periscope|ultra[ -]?wide|pdaf|autofocus|dual pixel|wide angle)"
    text=re.sub(r"\b(?:no|without|lacks?|does not support|not supported|no support for)\s+"+feature+r"\b","",text)
    return re.sub(r"\b"+feature+r"\s*[:=-]?\s*(?:no|none|absent|unsupported|not (?:supported|available))\b","",text)


def _camera_score(metrics):
    text = _rear_camera(metrics["specs"].get("camera",""))
    megapixels = metrics["camera_mp"]
    if not megapixels and not re.search(r"\b(?:ois|autofocus|telephoto|dual pixel|pdaf|periscope|ultra[ -]?wide|4k|8k)\b|optical image stabil",text):
        return None
    score = 0.16 + (0.12*min(megapixels/50,1) if megapixels else 0)
    rear_text = text
    camera_count = len(re.findall(r"\d+(?:\.\d+)?\s*mp", rear_text))
    score += 0.1 if camera_count >= 3 else 0.04 if camera_count == 2 else 0
    if "periscope" in rear_text:
        score += 0.15
    elif "telephoto" in rear_text:
        score += 0.1
    if re.search(r"ultra\s*wide", rear_text):
        score += 0.1
    elif "wide angle" in rear_text:
        score += 0.04
    if re.search(r"\bois\b|optical image stabil", rear_text):
        if not re.search(r"\b(?:no|without) ois\b",rear_text):
            score += 0.22
    score += .09 if re.search(r"\b(?:pdaf|autofocus|dual pixel)\b",rear_text) else 0
    score += .09 if re.search(r"\b(?:4k|8k)\b",text) else 0
    sensor=re.search(r'1/(\d(?:\.\d+)?)\s*["″]',rear_text)
    if sensor and float(sensor[1])>=1:
        score+=.16/float(sensor[1])
    score+=.05 if re.search(r"f/1\.[0-9]",rear_text) else 0
    return min(score, 1)


def _scores(metrics):
    display = metrics["display"].lower()
    display_score = None
    if display:
        display_score = 0.3
        if any(term in display for term in ("oled", "amoled", "retina")):
            display_score += 0.25
        if metrics["refresh_rate"] and metrics["refresh_rate"] >= 120:
            display_score += 0.15
        elif metrics["refresh_rate"] and metrics["refresh_rate"] >= 90:
            display_score += 0.08
        resolutions = [tuple(map(int, match)) for match in re.findall(r"(\d{3,4})\s*x\s*(\d{3,4})", display)]
        if any(min(resolution) >= 1400 for resolution in resolutions):
            display_score += 0.15
        elif any(min(resolution) >= 1080 for resolution in resolutions):
            display_score += 0.08
        brightness = max([int(value) for value in re.findall(r"(\d{3,4})\s*nits", display)], default=0)
        display_score += 0.1 if brightness >= 2000 else 0.05 if brightness >= 1000 else 0
    watts=re.search(r"(\d{1,3})\s*w\b",metrics["specs"].get("charging","")+" "+metrics["specs"].get("battery",""),re.I)
    battery=metrics["battery_mah"]
    charge=min(int(watts[1])/80,1) if watts else .32
    chipset=_chipset_score(metrics["chipset"])
    ram = metrics["ram"]
    storage = metrics["storage"]
    return {
        "camera": _camera_score(metrics),
        "battery": (.74*min(battery/6500,1)+.18*charge+.08*("oled" in display)) if battery else None,
        "performance": (.78*chipset+.14*min(ram/12,1)+.08*min((metrics["refresh_rate"] or 0)/120,1)) if chipset else None,
        "display": min(display_score, 1) if display_score is not None else None,
        "longevity": min((min(ram / 12, 1) * 0.55 + min(storage / 256, 1) * 0.25 + min((metrics["battery_mah"] or 0) / 5000, 1) * 0.2), 1) if ram or storage or metrics["battery_mah"] else None,
    }


# Features contribute 0–1. Unknown dimensions keep a conservative prior instead
# of redistributing their weights to one known spec. No clicks or commissions.
# Apply priority and usage multipliers before dividing by the total weight.
# Value scales the blended score by an inverse price power with a Rs 10k floor.
BASE_WEIGHTS={"camera":1.0,"performance":1.0,"battery":1.0,"display":1.0,"longevity":.85}
PRIORITY_FACTOR=3.0
UNKNOWN_SCORE=.24


def _weights(preferences):
    weights = BASE_WEIGHTS.copy()
    for priority in preferences["priorities"]:
        if priority in weights:
            weights[priority] *= PRIORITY_FACTOR
    use = preferences["use"]
    if use == "photography":
        weights["camera"] *= 1.35
    elif use == "gaming":
        weights["performance"] *= 1.45
    elif use == "business":
        weights["performance"] *= 1.15
        weights["longevity"] *= 1.2
    elif use == "social":
        weights["display"] *= 1.2
        weights["battery"] *= 1.15
    return weights


def _score(product, preferences):
    metrics = _metrics(product)
    scores = _scores(metrics)
    weights = _weights(preferences)
    total_weight = sum(weights.values())
    score = sum(
        (scores[key] if scores[key] is not None else UNKNOWN_SCORE) * weight
        for key, weight in weights.items()
    ) / total_weight
    if "value" in preferences["priorities"]:
        score *= (50000/max(10000,product["price"]))**.32
    return score, metrics


def _reasons(product, preferences, metrics):
    reasons = []
    price = product["price"]
    pta_label = {"approved": "PTA-approved", "likely_approved": "likely PTA-approved (estimated)", "non_pta": "non-PTA", "unknown": "PTA-unspecified"}[product["pta_status"]]
    minimum = preferences["budget_min"]
    maximum = preferences["budget_max"]
    if minimum and maximum:
        reasons.append("Rs {:,} current {} price, within your Rs {:,}–{:,} budget".format(price, pta_label, minimum, maximum))
    elif minimum:
        reasons.append("Rs {:,} current {} price, matching your above Rs {:,} preference".format(price, pta_label, minimum))
    elif maximum:
        reasons.append("Rs {:,} current {} price, within your Rs {:,} budget".format(price, pta_label, maximum))
    else:
        reasons.append("Rs {:,} current {} price".format(price, pta_label))
    if preferences["storage"]:
        reasons.append("{}GB storage meets your requirement".format(metrics["storage"]))
    elif metrics["storage"] and product.get("verified",True):
        reasons.append("{}GB storage{}".format(metrics["storage"], " with {}GB RAM".format(metrics["ram"]) if metrics["ram"] else ""))

    for priority in preferences["priorities"]:
        if priority == "camera" and metrics["camera_mp"]:
            detail=_rear_camera(metrics["specs"].get("camera",""))
            features=[label for label,pattern in (("OIS",r"\bois\b|optical image stabil"),
                ("autofocus",r"\b(?:autofocus|pdaf|dual pixel)\b"),("ultrawide",r"ultra[ -]?wide"),
                ("telephoto",r"telephoto|periscope"),("4K video",r"\b4k\b")) if re.search(pattern,detail)]
            reasons.append("{:g}MP rear camera hardware".format(metrics["camera_mp"])+
                           (" · "+", ".join(features[:3]) if features else ""))
        elif priority == "battery" and metrics["battery_mah"]:
            reasons.append("{:,}mAh battery capacity".format(metrics["battery_mah"]))
        elif priority == "performance" and (metrics["chipset"] or metrics["ram"]):
            detail = metrics["chipset"] or "{}GB RAM".format(metrics["ram"])
            reasons.append("{} for everyday performance".format(detail))
        elif priority == "display" and metrics["display"]:
            refresh = ", {}Hz".format(metrics["refresh_rate"]) if metrics["refresh_rate"] else ""
            reasons.append("Listed display: {}{}".format(metrics["display"].split(" · ")[0], refresh))
        elif priority == "longevity":
            reasons.append("RAM, storage and battery capacity provide hardware headroom")
    return list(dict.fromkeys(reasons))[:5]


def _cautions(preferences, metrics):
    cautions = []
    labels = {"camera": "Camera", "battery": "Battery", "performance": "Chipset", "display": "Display"}
    fields = {"camera": "camera_mp", "battery": "battery_mah", "performance": "chipset", "display": "display"}
    for priority in preferences["priorities"]:
        if priority in fields and not metrics[fields[priority]]:
            cautions.append("{} specifications are unavailable".format(labels[priority]))
    if "longevity" in preferences["priorities"]:
        cautions.append("Software-update duration is not included in this hardware ranking")
    return cautions


def _brand_matches(brand, selected):
    if selected == "any":
        return True
    if selected == "other":
        return brand not in KNOWN_BRANDS
    return brand in BRAND_GROUPS.get(selected, {selected})


def _price_in_budget(price, preferences):
    return bool(price) and not (
        (preferences["budget_min"] and price < preferences["budget_min"])
        or (preferences["budget_max"] and price > preferences["budget_max"])
    )


def _rank_group(products, preferences, price_field, status, limit):
    candidates = []
    for original in products:
        if preferences.get("model") and preferences["model"]!=model_terms(original["title"]):
            continue
        if not _brand_matches(original["brand"], preferences["brand"]):
            continue
        price = original.get(price_field)
        if not _price_in_budget(price, preferences):
            continue
        product = dict(original)
        metrics = _metrics(product)
        product["verified"]=("verified_groups" not in original or status in (original.get("verified_groups") or "").split(","))
        if (preferences["storage"] or preferences.get("ram")) and not product["verified"] and not product.get("memory_checked"):
            continue
        if preferences.get("ram") and metrics["ram"] < preferences["ram"]:
            continue
        if preferences["storage"] and metrics["storage"] < preferences["storage"]:
            continue
        product["price"] = price
        product["pta_status"] = status
        candidates.append(product)

    scored = []
    for product in candidates:
        score, metrics = _score(product, preferences)
        product["score"] = score
        product["reasons"] = _reasons(product, preferences, metrics)
        product["cautions"] = _cautions(preferences, metrics)
        if not product["verified"]:
            product["cautions"].append("Starting price only. Check RAM, storage and condition with the store.")
        if "value" in preferences["priorities"]:
            product["reasons"].append("Balances the current price against listed hardware.")
        scored.append(product)
    scored.sort(key=lambda item: (-item["score"], item["price"], item["title"], item["id"]))

    shortlist = []
    seen_models = set()
    for product in scored:
        identity = product.get("model_id") or product["id"]
        if identity in seen_models:
            continue
        seen_models.add(identity)
        shortlist.append(product)
        if len(shortlist) == limit:
            break
    return shortlist


def rank_phones(products, preferences, limit=3):
    products = [product for product in products if product["brand"] not in FEATURE_PHONE_BRANDS]
    if preferences["pta"] == "both":
        return {
            "approved": _rank_group(products, preferences, "approved_price", "approved", limit),
            "likely_approved": _rank_group(products, preferences, "likely_approved_price", "likely_approved", limit),
            "non_pta": _rank_group(products, preferences, "non_pta_price", "non_pta", limit),
            "unknown": _rank_group(products, preferences, "unknown_price", "unknown", limit),
            "all": [],
        }
    if preferences["pta"] in {"unknown","likely_approved"}:
        results=_rank_group(products,preferences,preferences["pta"]+"_price",preferences["pta"],limit)
    elif preferences["pta"] == "approved":
        results = _rank_group(products, preferences, "approved_price", "approved", limit)
    elif preferences["pta"] == "non_pta":
        results = _rank_group(products, preferences, "non_pta_price", "non_pta", limit)
    else:
        eligible = []
        for original in products:
            prices = [
                (original.get("approved_price"), "approved"),
                (original.get("likely_approved_price"), "likely_approved"),
                (original.get("non_pta_price"), "non_pta"),
                (original.get("unknown_price"), "unknown"),
            ]
            prices = [
                (price, status) for price, status in prices
                if _price_in_budget(price, preferences)
            ]
            if not prices:
                continue
            price, status = min(prices, key=lambda item: item[0])
            product = dict(original)
            product["any_price"] = price
            product["any_pta_status"] = status
            eligible.append(product)
        grouped = {}
        for status in ("approved", "likely_approved", "non_pta", "unknown"):
            subset = [product for product in eligible if product["any_pta_status"] == status]
            grouped[status] = _rank_group(
                subset, preferences, "any_price", status, limit
            )
        results = sorted(
            [product for group in grouped.values() for product in group],
            key=lambda item: (-item["score"], item["price"], item["title"], item["id"]),
        )
        unique = []
        seen = set()
        for product in results:
            identity = product.get("model_id") or product["id"]
            if identity not in seen:
                seen.add(identity)
                unique.append(product)
            if len(unique) == limit:
                break
        results = unique
    return {"all": results, "approved": [], "likely_approved": [], "non_pta": [], "unknown": []}
