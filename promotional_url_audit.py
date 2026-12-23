#!/usr/bin/env python3
"""Read-only, per-URL promotional audit. Never changes data, routes or canonicals."""
import argparse
import csv
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from matching import evidence, product_title

SITE = "https://www.peengh.com"
REQUIRED_HEADERS = {"URL", "type", "existing URL matching after phrase removal (lead only)"}
FIELDS = [
    "record_type", "source_url", "source_product_id", "source_title",
    "source_offer_evidence", "destination_url", "destination_product_id",
    "destination_title", "destination_offer_evidence", "supporting_evidence",
    "conflicting_evidence", "classification", "confidence", "required_manual_verification",
    "existing_canonical", "redirect_eligibility", "redirect_approval",
    "traffic_review_status", "backlink_review_status", "rollback_requirements",
    "participating_product_ids", "dependency_classifications", "self_comparison",
    "duplicate_pair", "reversed_pair", "existing_equivalent_comparison_url",
    "duplicate_input", "execution",
]
ROLLBACK = "Before any approved migration: export affected products, offers and price_history; retain source-to-destination aliases; verify one-hop rollback and saved items."


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _url_path(value):
    return urlsplit(value).path.rstrip("/")


def _product_path(slug):
    return "/mobiles/" + slug if slug else ""


def _comparison_path(left, right):
    return "/compare/" + "-vs-".join(sorted((left, right))) if left and right else ""


def _offer(row):
    item = dict(row)
    try:
        metadata = json.loads(item.pop("evidence_json", None) or "{}")
        if isinstance(metadata, dict):
            item.update({key: value for key, value in metadata.items() if value not in (None, "")})
    except (TypeError, ValueError):
        item.pop("evidence_json", None)
    return item


def _bundle(title):
    normalized = product_title(title).casefold()
    markers = re.findall(r"\b(?:gift|bundle|free charger|free earbuds|free buds|kit only)\b", normalized)
    return tuple(sorted(set(markers)))


def _known(value):
    return value not in (None, "", "unknown")


def evaluate_offer_pair(source, destination):
    """Return hardware evidence only; PTA, warranty and retailer stay offer-level."""
    left, left_confidence = evidence(source)
    right, right_confidence = evidence(destination)
    support, conflicts = [], []
    if left[:2] == right[:2] and left[0] and left[1]:
        support.append("brand and canonical model agree")
    else:
        conflicts.append("brand or canonical model differs")
    for index, label in ((2, "physical RAM"), (3, "storage")):
        if _known(left[index]) and _known(right[index]):
            if left[index] == right[index]:
                support.append(label + " agrees")
            else:
                conflicts.append(label + " differs")
    if left[4] and right[4]:
        left_modes, right_modes = set(left[4]), set(right[4])
        if (({"4g", "lte"} & left_modes and "5g" in right_modes)
                or ({"4g", "lte"} & right_modes and "5g" in left_modes)):
            conflicts.append("network generation differs")
        elif "dualsim" in left_modes and "singlesim" in right_modes or "dualsim" in right_modes and "singlesim" in left_modes:
            conflicts.append("SIM configuration differs")
        elif left_modes == right_modes:
            support.append("network/SIM title evidence agrees")
    for position, label in enumerate(("GTIN", "manufacturer model number", "regional model", "network metadata", "SIM metadata")):
        if _known(left[6][position]) and _known(right[6][position]):
            if left[6][position] == right[6][position]:
                support.append(label + " agrees")
            else:
                conflicts.append(label + " differs")
    if left[5] != "unknown" and right[5] != "unknown":
        if left[5] == right[5]:
            support.append("condition agrees")
        else:
            conflicts.append("condition differs")
    left_bundle, right_bundle = _bundle(source.get("title")), _bundle(destination.get("title"))
    if left_bundle != right_bundle:
        conflicts.append("bundle contents differ")
    else:
        support.append("bundle contents agree or only removable merchant promotion differs")
    if left_confidence == "low" or right_confidence == "low":
        conflicts.append("ambiguous or low-confidence title evidence requires review")
    offer_differences = []
    for key, label in (("pta_status", "PTA"), ("warranty", "warranty"), ("store", "retailer"), ("url", "retailer offer URL")):
        if _known(source.get(key)) and _known(destination.get(key)) and source.get(key) != destination.get(key):
            offer_differences.append(label + " differs (offer-level, not a hardware conflict)")
    same_model_number = _known(left[6][1]) and left[6][1] == right[6][1]
    full_memory = all(left[2:4]) and left[2:4] == right[2:4]
    return {
        "support": support,
        "conflicts": conflicts,
        "offer_differences": offer_differences,
        "verified": not conflicts and left[:2] == right[:2] and same_model_number,
        "probable": not conflicts and left[:2] == right[:2] and full_memory,
        "bundle_conflict": "bundle contents differ" in conflicts,
    }


def classify_offers(source_offers, destination_offers):
    if not source_offers or not destination_offers:
        return "insufficient_evidence", "low", [], [], [], "Manufacturer/configuration evidence is incomplete"
    evaluations = [evaluate_offer_pair(source, destination) for source in source_offers for destination in destination_offers]
    support = sorted({item for result in evaluations for item in result["support"]})
    conflicts = sorted({item for result in evaluations for item in result["conflicts"]})
    offer_differences = sorted({item for result in evaluations for item in result["offer_differences"]})
    verified = any(result["verified"] for result in evaluations)
    probable = any(result["probable"] for result in evaluations)
    incompatible = any(result["conflicts"] for result in evaluations)
    hardware_incompatible = any(
        conflict != "ambiguous or low-confidence title evidence requires review"
        for result in evaluations for conflict in result["conflicts"]
    )
    if verified and not incompatible:
        return "verified_equivalent_product", "high", support, conflicts, offer_differences, "Verify traffic, backlinks, selected options and destination canonical before separate redirect approval"
    if verified or probable:
        if incompatible:
            return "pending_manual_review", "mixed", support, conflicts, offer_differences, "Resolve conflicting evidence across all retailer offers"
        return "probable_duplicate", "medium", support, conflicts, offer_differences, "Verify manufacturer model, region, network, SIM, selected configuration, condition and bundle"
    if evaluations and all(result["bundle_conflict"] for result in evaluations):
        return "distinct_bundle", "high", support, conflicts, offer_differences, "Retain distinct bundle intent unless merchant evidence proves otherwise"
    if hardware_incompatible:
        return "different_variant", "high", support, conflicts, offer_differences, "Retain distinct product/variant records"
    if incompatible:
        return "pending_manual_review", "low", support, conflicts, offer_differences, "Resolve ambiguous titles or virtual RAM before product matching"
    return "insufficient_evidence", "low", support, conflicts, offer_differences, "Collect positive manufacturer, RAM, storage, network, SIM, region, condition and bundle evidence"


def _base_record(record_type, source_url):
    return {
        "record_type": record_type, "source_url": source_url,
        "source_product_id": "", "source_title": "", "source_offer_evidence": "[]",
        "destination_url": "", "destination_product_id": "", "destination_title": "",
        "destination_offer_evidence": "[]", "supporting_evidence": "[]", "conflicting_evidence": "[]",
        "classification": "pending_manual_review", "confidence": "low",
        "required_manual_verification": "Review source record and product identity",
        "existing_canonical": SITE + _url_path(source_url), "redirect_eligibility": False,
        "redirect_approval": "not requested; dry run only", "traffic_review_status": "not reviewed",
        "backlink_review_status": "not reviewed", "rollback_requirements": ROLLBACK,
        "participating_product_ids": "[]", "dependency_classifications": "[]",
        "self_comparison": False, "duplicate_pair": False, "reversed_pair": False,
        "existing_equivalent_comparison_url": "", "duplicate_input": False,
        "execution": "not approved; no changes applied",
    }


def audit(records, products, offers_by_product):
    results = []
    product_results = {}
    input_counts = Counter(row["URL"].strip() for row in records)
    for row in records:
        source_url = row["URL"].strip()
        duplicate_input = input_counts[source_url] > 1
        if row["type"].strip() != "mobiles":
            continue
        slug = _url_path(source_url).removeprefix("/mobiles/")
        source = products.get(slug)
        result = _base_record("product", source_url)
        result["duplicate_input"] = duplicate_input
        if not source:
            result.update(classification="missing_source", required_manual_verification="Restore or identify the missing source product; do not create a redirect")
            product_results[source_url] = result
            results.append(result)
            continue
        result.update(source_product_id=source["id"], source_title=source["title"])
        source_offers = offers_by_product.get(source["id"], [])
        result["source_offer_evidence"] = _json(source_offers)
        destination_slug = _url_path(row.get("existing URL matching after phrase removal (lead only)", "")).removeprefix("/mobiles/")
        destination = products.get(destination_slug)
        if not destination:
            result.update(classification="missing_destination", required_manual_verification="Establish a valid destination through positive product evidence; URL stems are not evidence")
            product_results[source_url] = result
            results.append(result)
            continue
        destination_offers = offers_by_product.get(destination["id"], [])
        classification, confidence, support, conflicts, offer_differences, verification = classify_offers(source_offers, destination_offers)
        result.update(
            destination_url=SITE + _product_path(destination_slug), destination_product_id=destination["id"],
            destination_title=destination["title"], destination_offer_evidence=_json(destination_offers),
            supporting_evidence=_json(support), conflicting_evidence=_json(conflicts + offer_differences),
            classification=classification, confidence=confidence, required_manual_verification=verification,
            participating_product_ids=_json([source["id"], destination["id"]]),
        )
        product_results[source_url] = result
        results.append(result)

    seen_pairs = {}
    input_comparison_paths = {_url_path(row["URL"]) for row in records if row["type"].strip() == "compare"}
    for row in records:
        if row["type"].strip() != "compare":
            continue
        source_url = row["URL"].strip()
        result = _base_record("comparison", source_url)
        result["duplicate_input"] = input_counts[source_url] > 1
        slugs = _url_path(source_url).removeprefix("/compare/").split("-vs-")
        if len(slugs) != 2 or not all(slugs):
            result.update(classification="pending_manual_review", conflicting_evidence=_json(["invalid comparison URL"]), required_manual_verification="Identify both participating products manually")
            results.append(result)
            continue
        left_url, right_url = SITE + _product_path(slugs[0]), SITE + _product_path(slugs[1])
        left_product, right_product = products.get(slugs[0]), products.get(slugs[1])
        left_result, right_result = product_results.get(left_url), product_results.get(right_url)
        dependencies = [item["classification"] for item in (left_result, right_result) if item]
        ids = [item["id"] for item in (left_product, right_product) if item]
        result.update(
            source_product_id=left_product["id"] if left_product else "", source_title=left_product["title"] if left_product else "",
            destination_product_id=right_product["id"] if right_product else "", destination_title=right_product["title"] if right_product else "",
            source_offer_evidence=_json(offers_by_product.get(left_product["id"], []) if left_product else []),
            destination_offer_evidence=_json(offers_by_product.get(right_product["id"], []) if right_product else []),
            participating_product_ids=_json(ids), dependency_classifications=_json(dependencies),
        )
        pair = tuple(sorted(slugs))
        result["duplicate_pair"] = pair in seen_pairs
        result["reversed_pair"] = pair in seen_pairs and seen_pairs[pair] != source_url
        seen_pairs.setdefault(pair, source_url)
        if slugs[0] == slugs[1]:
            result["self_comparison"] = True
        if not left_product or not right_product:
            result.update(classification="missing_source", required_manual_verification="Restore or identify missing participating product(s)")
            results.append(result)
            continue
        candidate_slugs = []
        for dependency in (left_result, right_result):
            candidate = _url_path(dependency["destination_url"]).removeprefix("/mobiles/") if dependency and dependency["destination_url"] else ""
            candidate_slugs.append(candidate)
        if all(candidate_slugs) and candidate_slugs[0] == candidate_slugs[1]:
            result["self_comparison"] = True
        equivalent_path = _comparison_path(*candidate_slugs) if all(candidate_slugs) and not result["self_comparison"] else ""
        if equivalent_path:
            result["destination_url"] = SITE + equivalent_path
            if equivalent_path in input_comparison_paths and equivalent_path != _url_path(source_url):
                result["existing_equivalent_comparison_url"] = SITE + equivalent_path
        reverse_path = "/compare/" + slugs[1] + "-vs-" + slugs[0]
        if reverse_path != _url_path(source_url) and reverse_path in input_comparison_paths:
            result["reversed_pair"] = True
            result["existing_equivalent_comparison_url"] = SITE + reverse_path
        if result["self_comparison"]:
            result.update(classification="self_comparison", conflicting_evidence=_json(["Comparison has identical participants or candidate destinations"]), required_manual_verification="Remove only after a separately approved comparison migration")
        elif result["duplicate_pair"] or result["reversed_pair"]:
            result.update(classification="duplicate_or_reversed_comparison", supporting_evidence=_json(["Equivalent source pair appears in input"]), required_manual_verification="Choose a canonical comparison after product review")
        elif len(dependencies) != 2 or any(value not in {"verified_equivalent_product", "probable_duplicate"} for value in dependencies):
            result.update(classification="pending_product_review", required_manual_verification="Resolve both underlying product matches before comparison consolidation")
        else:
            result.update(classification="consolidation_candidate", confidence="medium", supporting_evidence=_json(["Both product candidates are classified; comparison is not approved"]), required_manual_verification="Verify distinct comparison intent, traffic, backlinks and canonical destination")
        results.append(result)
    return results


def write_reports(results, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.with_suffix(".csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(results)
    counts = Counter(result["classification"] for result in results)
    type_counts = Counter(result["record_type"] for result in results)
    report = {
        "mode": "dry-run; database opened read-only; every valid input row has an individual record",
        "input_url_count": len(results), "url_types": dict(type_counts), "classifications": dict(counts),
        "duplicate_input_urls": sum(result["duplicate_input"] for result in results),
        "self_comparisons": sum(result["self_comparison"] for result in results),
        "duplicate_or_reversed_comparisons": sum(result["duplicate_pair"] or result["reversed_pair"] for result in results),
        "potential_product_candidates": sum(result["classification"] in {"verified_equivalent_product", "probable_duplicate"} for result in results),
        "verified_approved_sitemap_removals": 0, "database_changes_applied": 0, "redirects_executed": 0,
        "canonical_changes": 0, "traffic_and_backlink_review": "not supplied; required for every candidate",
        "rollback_requirements": ROLLBACK, "records": results,
    }
    output.with_suffix(".json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lines = [
        "# Promotional URL dry-run report", "",
        "Every valid input URL has an individual record. No database rows, redirects, canonicals or sitemap entries were changed.", "",
        "## Generated totals", "", "| Metric | Count |", "|---|---:|",
        f"| URLs individually recorded | {len(results)} |",
        f"| Product URLs | {type_counts['product']} |", f"| Comparison URLs | {type_counts['comparison']} |",
        f"| Potential product candidates, not approved | {report['potential_product_candidates']} |",
        f"| Self-comparisons detected | {report['self_comparisons']} |",
        f"| Duplicate/reversed comparisons detected | {report['duplicate_or_reversed_comparisons']} |",
        "| Verified and approved sitemap removals | 0 |", "", "## Classifications", "",
        *[f"- {name}: {count}" for name, count in sorted(counts.items())], "",
        "## Evidence-generated pilot finding", "",
    ]
    pilot = next((result for result in results if result["record_type"] == "product" and result["destination_url"]), None)
    if pilot:
        lines += [f"- Source: {pilot['source_url']}", f"- Potential destination: {pilot['destination_url']}",
                  f"- Classification: {pilot['classification']}", f"- Supporting evidence: {pilot['supporting_evidence']}",
                  f"- Conflicting/offer-level evidence: {pilot['conflicting_evidence']}", f"- Required verification: {pilot['required_manual_verification']}"]
    else:
        lines.append("- No product record with a potential destination was present in this input.")
    lines += ["", "## SEO safeguards", "", ROLLBACK,
              "Potential candidates are not approved removals. No sitemap-removal estimate is inferred from input counts. Comparison records depend on both product reviews; reversed, duplicate and self-comparisons require separate approval."]
    output.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default="peengh.db")
    parser.add_argument("--url-review", required=True)
    parser.add_argument("--output", default="reports/promotional-url-dry-run")
    args = parser.parse_args()
    database_path, input_path, output = Path(args.database).resolve(), Path(args.url_review).resolve(), Path(args.output).resolve()
    destinations = {output.with_suffix(suffix) for suffix in (".csv", ".json", ".md")}
    if database_path in destinations or input_path in destinations:
        parser.error("Output files cannot overwrite the source database or input CSV")
    with input_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = REQUIRED_HEADERS - set(reader.fieldnames or [])
        if missing:
            parser.error("Missing required CSV headers: " + ", ".join(sorted(missing)))
        records = [row for row in reader if row.get("URL", "").strip() and row.get("type", "").strip() in {"mobiles", "compare"}]
    conn = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    products = {row["slug"]: dict(row) for row in conn.execute("SELECT * FROM products")}
    has_evidence = conn.execute("SELECT 1 FROM sqlite_master WHERE name='listing_evidence'").fetchone()
    evidence_select = "l.evidence_json" if has_evidence else "NULL evidence_json"
    evidence_join = "LEFT JOIN listing_evidence l ON l.offer_id=o.id" if has_evidence else ""
    offers_by_product = {}
    for row in conn.execute(f"SELECT o.*,r.slug store,{evidence_select} FROM offers o JOIN retailers r ON r.id=o.retailer_id {evidence_join} ORDER BY o.product_id,o.id"):
        offers_by_product.setdefault(row["product_id"], []).append(_offer(row))
    conn.close()
    results = audit(records, products, offers_by_product)
    report = write_reports(results, output)
    print(json.dumps({key: value for key, value in report.items() if key != "records"}, indent=2))


if __name__ == "__main__":
    main()
