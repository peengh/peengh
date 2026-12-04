import sqlite3
import unittest

from daily_update import group_offers
from database import merge_product_variant
from pricing import infer_likely_pta_status


class PtaInferenceTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE retailers (id INTEGER PRIMARY KEY, slug TEXT);
            CREATE TABLE products (id INTEGER PRIMARY KEY, device_category TEXT);
            CREATE TABLE offers (
                id INTEGER PRIMARY KEY, product_id INTEGER, retailer_id INTEGER,
                price INTEGER, pta_status TEXT, in_stock INTEGER
            );
            CREATE TABLE price_history (offer_id INTEGER, pta_status TEXT, date TEXT);
            INSERT INTO products VALUES (1, 'smartphones'), (2, 'feature_phones');
            INSERT INTO retailers VALUES
                (1, 'priceoye'), (2, 'telex'), (3, 'jazz'), (4, 'other');
            INSERT INTO offers VALUES
                (1, 1, 1, 66995, 'approved', 1),
                (2, 1, 2, 66949, 'unknown', 1),
                (3, 1, 3, 71900, 'unknown', 1),
                (4, 1, 4, 60000, 'unknown', 1);
        """)

    def tearDown(self):
        self.conn.close()

    def test_low_priced_and_more_expensive_retailers_are_inferred(self):
        self.assertEqual(infer_likely_pta_status(self.conn, 1), 2)
        statuses = {
            row["id"]: row["pta_status"]
            for row in self.conn.execute("SELECT id, pta_status FROM offers")
        }
        self.assertEqual(statuses[2], "likely_approved")
        self.assertEqual(statuses[3], "likely_approved")
        self.assertEqual(statuses[4], "unknown")
        self.assertEqual(infer_likely_pta_status(self.conn, 1), 0)

    def test_feature_phones_are_not_inferred(self):
        self.conn.execute("UPDATE offers SET product_id = 2")
        self.assertEqual(infer_likely_pta_status(self.conn, 2), 0)
        self.assertEqual(
            self.conn.execute("SELECT pta_status FROM offers WHERE id = 2").fetchone()[0],
            "unknown",
        )


class VariantRepairTests(unittest.TestCase):
    def test_unspecified_offer_uses_the_curated_256gb_variant(self):
        offers = [
            {"title": "Apple iPhone 17 Pro", "store": "curated", "storage": "256GB"},
            {"title": "Apple iPhone 17 Pro 256GB Storage PTA Approved", "store": "mega", "storage": "256GB"},
            {"title": "Apple iPhone 17 Pro", "store": "priceoye", "storage": ""},
        ]
        groups = group_offers(offers)
        self.assertEqual(len(groups), 1)
        key, grouped = next(iter(groups.items()))
        self.assertTrue(key.endswith("256GB"))
        self.assertEqual({offer["store"] for offer in grouped}, {"curated", "mega", "priceoye"})

    def test_invalid_variant_is_merged_without_losing_valid_offers(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE products (id INTEGER PRIMARY KEY, title TEXT, view_count INTEGER);
            CREATE TABLE offers (id INTEGER PRIMARY KEY, product_id INTEGER, retailer_id INTEGER);
            CREATE TABLE price_history (
                id INTEGER PRIMARY KEY, product_id INTEGER, retailer_id INTEGER,
                offer_id INTEGER, date TEXT,
                UNIQUE(product_id, retailer_id, date)
            );
            INSERT INTO products VALUES
                (1, 'Apple iPhone 17 Pro 12GB 128GB', 102),
                (2, 'Apple iPhone 17 Pro 12GB 256GB', 90);
            INSERT INTO offers VALUES
                (11, 1, 1), (12, 1, 2), (21, 2, 1);
            INSERT INTO price_history VALUES
                (101, 1, 1, 11, '2026-12-01'),
                (102, 1, 2, 12, '2026-12-01'),
                (201, 2, 1, 21, '2026-12-01');
        """)
        self.assertTrue(merge_product_variant(
            conn,
            "Apple iPhone 17 Pro 12GB 128GB",
            "Apple iPhone 17 Pro 12GB 256GB",
        ))
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM offers WHERE product_id = 2").fetchone()[0], 2
        )
        self.assertEqual(
            tuple(conn.execute("SELECT product_id, offer_id FROM price_history WHERE id = 102").fetchone()),
            (2, 12),
        )
        self.assertIsNone(conn.execute("SELECT * FROM products WHERE id = 1").fetchone())
        self.assertEqual(conn.execute("SELECT view_count FROM products WHERE id = 2").fetchone()[0], 102)
        self.assertFalse(merge_product_variant(
            conn,
            "Apple iPhone 17 Pro 12GB 128GB",
            "Apple iPhone 17 Pro 12GB 256GB",
        ))
        conn.close()


if __name__ == "__main__":
    unittest.main()
