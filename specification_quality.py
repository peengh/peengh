import re


def is_usable_chipset(value):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return False
    known_families = (
        "snapdragon", "dimensity", "helio", "exynos", "bionic", "tensor", "kirin",
        "unisoc", "mediatek", "qualcomm", "spreadtrum", "tiger", "tegra", "xring",
        "apple a", "intel ", "amd ",
    )
    if re.search(r"\b(?:single|dual|triple|quad|hexa|octa|deca)[ -]?core\b", text, re.I):
        if not any(family in text.lower() for family in known_families):
            return False
    remainder = re.sub(
        r"\b(?:single|dual|triple|quad|hexa|octa|deca|core|processor|chipset|cpu|gpu|"
        r"cortex|arm|based|and|with|nm|bit|ghz|mhz)\b",
        " ", text, flags=re.I,
    )
    remainder = re.sub(r"\b(?:a\d+|\d+(?:\.\d+)?)\b", " ", remainder, flags=re.I)
    remainder = re.sub(r"[^a-z0-9]+", "", remainder, flags=re.I)
    return bool(remainder)


def apply_specification_overrides(conn):
    import json

    specifications = {
        "display": "2.4 inches",
        "camera": "Rear: 0.08 MP",
        "ram": "32 MB",
        "storage": "32 MB",
    }
    conn.execute("""
        UPDATE products
        SET device_category = 'feature_phones', ram = '', storage = '',
            display = ?, camera = ?, battery = '', specs_json = ?,
            specs_source = 'Peengh curated', specs_source_url = NULL,
            specs_status = 'curated', specs_error = NULL,
            specs_updated_at = CURRENT_TIMESTAMP
        WHERE slug = 'e-tachi-e7-pro'
    """, (
        specifications["display"], specifications["camera"],
        json.dumps(specifications, ensure_ascii=False, sort_keys=True),
    ))
