import sqlite3
import unittest

from daily_update import group_offers
from integrity import clean
from database import merge_product_variant, split_s25_fe_storage_variant
from pricing import infer_likely_pta_status


class ItelDisplayNameTests(unittest.TestCase):
    def test_model_suffixes_use_canonical_casing(self):
        self.assertEqual(clean("Itel City 200S"), "Itel City 200s")
        self.assertEqual(clean("Itel City 200S 4GB 128GB"), "Itel City 200s 4GB 128GB")
        self.assertEqual(clean("Itel A05S"), "Itel A05s")
        self.assertEqual(clean("Itel A100c Special Edition"), "Itel A100C Special Edition")
        self.assertEqual(clean("Apple iPhone 17S"), "Apple iPhone 17S")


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

    def test_s25_fe_storage_less_offers_use_256gb_not_mega_512gb(self):
        offers = [
            {"title": "Samsung Galaxy S25 FE", "store": "curated", "storage": "256GB"},
            {"title": "Samsung Galaxy S25 FE 8GB RAM 512GB Storage PTA Approved", "store": "mega", "storage": "512GB"},
            {"title": "Samsung Galaxy S25 FE", "store": "priceoye", "storage": ""},
            {"title": "Samsung Galaxy S25 FE Dual Sim", "store": "telex", "storage": ""},
        ]
        groups = group_offers(offers)
        self.assertEqual(len(groups), 2)
        by_storage = {
            ("256GB" if key.endswith("256GB") else "512GB"): grouped
            for key, grouped in groups.items()
        }
        self.assertEqual(
            {offer["store"] for offer in by_storage["256GB"]},
            {"curated", "priceoye", "telex"},
        )
        self.assertEqual({offer["store"] for offer in by_storage["512GB"]}, {"mega"})

    def test_s25_fe_database_repair_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, title TEXT, brand TEXT, slug TEXT,
                match_key TEXT, storage TEXT, ram TEXT, lowest_price INTEGER,
                highest_price INTEGER, price_offer_count INTEGER, view_count INTEGER
            );
            CREATE TABLE retailers (id INTEGER PRIMARY KEY, slug TEXT);
            CREATE TABLE offers (
                id INTEGER PRIMARY KEY, product_id INTEGER, retailer_id INTEGER,
                title TEXT
            );
            CREATE TABLE price_history (
                id INTEGER PRIMARY KEY, product_id INTEGER, retailer_id INTEGER,
                offer_id INTEGER, date TEXT, UNIQUE(product_id, retailer_id, date)
            );
            INSERT INTO products VALUES (
                1, 'Samsung Galaxy S25 FE 8GB 512GB', 'Samsung',
                'samsung-galaxy-s25-fe-8gb-512gb', 'SAMSUNG GALAXY S25 FE 512GB',
                '512GB', '8GB', 185999, 254998, 4, 10
            );
            INSERT INTO retailers VALUES (1, 'priceoye'), (2, 'mega'), (3, 'telex');
            INSERT INTO offers VALUES
                (1, 1, 1, 'Samsung Galaxy S25 FE'),
                (2, 1, 2, 'Samsung Galaxy S25 FE 8GB RAM 512GB Storage'),
                (3, 1, 3, 'Samsung Galaxy S25 FE Dual Sim');
            INSERT INTO price_history VALUES (1, 1, 1, 1, '2026-12-15');
        """)
        self.assertEqual(split_s25_fe_storage_variant(conn), 2)
        target = conn.execute("SELECT * FROM products WHERE storage = '256GB'").fetchone()
        self.assertEqual(target["title"], "Samsung Galaxy S25 FE 8GB 256GB")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM offers WHERE product_id = ?", (target["id"],)).fetchone()[0],
            2,
        )
        self.assertEqual(
            conn.execute("SELECT product_id FROM price_history WHERE id = 1").fetchone()[0],
            target["id"],
        )
        self.assertEqual(split_s25_fe_storage_variant(conn), 0)
        conn.close()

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
