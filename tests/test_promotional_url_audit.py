import csv
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import promotional_url_audit as audit

TITLE = "Samsung Galaxy A37 5G 8GB 256GB Brand New"
HEADERS = ["URL", "type", "existing URL matching after phrase removal (lead only)", "human verdict", "evidence", "action", "post-release status"]


def offer(title=TITLE, **extra):
    values = dict(title=title, url="https://retailer.example/product", store="one", pta_status="approved", warranty="official")
    values.update(extra)
    return values


def product(product_id, slug, title=TITLE):
    return {"id": product_id, "slug": slug, "title": title}


def row(url, kind="mobiles", destination=""):
    return {"URL": url, "type": kind, "existing URL matching after phrase removal (lead only)": destination}


class EvidenceTests(unittest.TestCase):
    def test_conflicting_ram_and_storage(self):
        for field, replacement in (("RAM", "12GB"), ("storage", "128GB")):
            with self.subTest(field=field):
                title = TITLE.replace("8GB", "12GB") if field == "RAM" else TITLE.replace("256GB", "128GB")
                status, *_ = audit.classify_offers([offer()], [offer(title)])
                self.assertEqual(status, "different_variant")

    def test_unknown_network_is_not_equivalence(self):
        status, *_ = audit.classify_offers([offer(TITLE.replace("5G ", ""))], [offer(TITLE.replace("5G ", ""))])
        self.assertEqual(status, "probable_duplicate")
        status, *_ = audit.classify_offers([offer("Samsung Galaxy A37")], [offer("Samsung Galaxy A37")])
        self.assertEqual(status, "insufficient_evidence")

    def test_different_regional_models(self):
        status, *_ = audit.classify_offers([offer(region="PK")], [offer(region="IN")])
        self.assertEqual(status, "different_variant")

    def test_virtual_ram_cannot_be_verified(self):
        status, *_ = audit.classify_offers([offer("Samsung Galaxy A37 8GB + 8GB virtual RAM 256GB")], [offer("Samsung Galaxy A37 8GB + 8GB virtual RAM 256GB")])
        self.assertNotIn(status, {"verified_equivalent_product", "probable_duplicate"})

    def test_multiple_retailer_offers_expose_conflicts(self):
        status, _, _, conflicts, *_ = audit.classify_offers([offer(), offer(url="https://two.example", store="two")], [offer(), offer(TITLE.replace("256GB", "128GB"))])
        self.assertEqual(status, "pending_manual_review")
        self.assertTrue(any("storage differs" in value for value in conflicts))

    def test_pta_warranty_and_retailer_are_offer_level(self):
        other = offer(url="https://two.example", store="two", pta_status="non_pta", warranty="seller")
        status, _, _, conflicts, differences, _ = audit.classify_offers([offer()], [other])
        self.assertEqual(status, "probable_duplicate")
        self.assertFalse(any("PTA" in value or "warranty" in value for value in conflicts))
        self.assertTrue(any("PTA differs" in value for value in differences))
        self.assertTrue(any("warranty differs" in value for value in differences))

    def test_removable_promotion_and_real_bundle_differ(self):
        status, *_ = audit.classify_offers([offer(TITLE + " With Free SURPRISE GIFT Electro Ease")], [offer()])
        self.assertEqual(status, "probable_duplicate")
        status, *_ = audit.classify_offers([offer(TITLE + " free earbuds bundle")], [offer()])
        self.assertEqual(status, "distinct_bundle")

    def test_manufacturer_model_number_can_verify_identity(self):
        status, *_ = audit.classify_offers([offer(model_number="SM-A375F")], [offer(model_number="SM-A375F")])
        self.assertEqual(status, "verified_equivalent_product")


class AuditRecordTests(unittest.TestCase):
    def setUp(self):
        self.a = product(1, "a-phone")
        self.b = product(2, "b-phone")
        self.products = {item["slug"]: item for item in (self.a, self.b)}
        self.offers = {1: [offer()], 2: [offer()]}

    def test_missing_source_and_destination(self):
        records = [row("https://www.peengh.com/mobiles/missing", destination="https://www.peengh.com/mobiles/a-phone"), row("https://www.peengh.com/mobiles/a-phone")]
        results = audit.audit(records, self.products, self.offers)
        self.assertEqual([item["classification"] for item in results], ["missing_source", "missing_destination"])

    def test_comparison_only_records_and_reversed_pairs(self):
        records = [
            row("https://www.peengh.com/mobiles/a-phone", destination="https://www.peengh.com/mobiles/b-phone"),
            row("https://www.peengh.com/mobiles/b-phone", destination="https://www.peengh.com/mobiles/a-phone"),
            row("https://www.peengh.com/compare/a-phone-vs-b-phone", "compare"),
            row("https://www.peengh.com/compare/b-phone-vs-a-phone", "compare"),
        ]
        results = audit.audit(records, self.products, self.offers)
        comparisons = [item for item in results if item["record_type"] == "comparison"]
        self.assertEqual(len(comparisons), 2)
        self.assertTrue(all(item["reversed_pair"] for item in comparisons))
        self.assertTrue(comparisons[1]["duplicate_pair"])
        self.assertTrue(all(item["existing_equivalent_comparison_url"] for item in comparisons))

    def test_self_comparison_from_identity_and_candidates(self):
        records = [row("https://www.peengh.com/compare/a-phone-vs-a-phone", "compare")]
        result = audit.audit(records, self.products, self.offers)[0]
        self.assertEqual(result["classification"], "self_comparison")
        self.assertTrue(result["self_comparison"])

    def test_comparison_dependencies_and_all_offers(self):
        records = [row("https://www.peengh.com/mobiles/a-phone"), row("https://www.peengh.com/compare/a-phone-vs-b-phone", "compare")]
        results = audit.audit(records, self.products, self.offers)
        comparison = results[-1]
        self.assertEqual(comparison["classification"], "pending_product_review")
        self.assertIn("missing_destination", comparison["dependency_classifications"])
        self.assertEqual(len(json.loads(comparison["source_offer_evidence"])), 1)
        self.assertEqual(len(json.loads(comparison["destination_offer_evidence"])), 1)

    def test_duplicate_input_urls_are_flagged(self):
        records = [row("https://www.peengh.com/mobiles/missing"), row("https://www.peengh.com/mobiles/missing")]
        self.assertTrue(all(item["duplicate_input"] for item in audit.audit(records, self.products, self.offers)))

    def test_empty_and_comparison_only_reporting(self):
        with tempfile.TemporaryDirectory() as directory:
            for records in ([], [row("https://www.peengh.com/compare/a-phone-vs-b-phone", "compare")]):
                report = audit.write_reports(audit.audit(records, self.products, self.offers), Path(directory) / "report")
                self.assertEqual(report["input_url_count"], len(records))
                self.assertEqual(report["verified_approved_sitemap_removals"], 0)

    def test_no_hardcoded_model_findings(self):
        source = Path(audit.__file__).read_text()
        self.assertNotIn("Galaxy A07", source)
        self.assertNotIn("539", source)


class CommandSafetyTests(unittest.TestCase):
    def test_readonly_database_headers_and_overwrite_protection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "source.db"
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE products(id INTEGER,slug TEXT,title TEXT)")
                conn.execute("CREATE TABLE retailers(id INTEGER,slug TEXT)")
                conn.execute("CREATE TABLE offers(id INTEGER,product_id INTEGER,retailer_id INTEGER,title TEXT,url TEXT)")
            original = hashlib.sha256(database.read_bytes()).hexdigest()
            empty = root / "empty.csv"
            empty.write_text(",".join(HEADERS) + "\n")
            command = [sys.executable, str(Path(audit.__file__)), "--database", str(database), "--url-review", str(empty), "--output", str(root / "out")]
            completed = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads((root / "out.json").read_text())["input_url_count"], 0)
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), original)
            bad = root / "bad.csv"
            bad.write_text("URL,type\nhttps://www.peengh.com/,mobiles\n")
            failed = subprocess.run([*command[:5], str(bad), *command[6:]], capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Missing required CSV headers", failed.stderr)
            overwrite = subprocess.run([*command[:-1], str(empty.with_suffix(""))], capture_output=True, text=True)
            self.assertNotEqual(overwrite.returncode, 0)
            self.assertIn("cannot overwrite", overwrite.stderr)


if __name__ == "__main__":
    unittest.main()
