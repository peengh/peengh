"""Reject ambiguous evidence and preserve stable comparison identities."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import database
import import_comparisons as audit
from catalogue import sync_catalogue_master
from scrapers.telex import _parse_collection_page
from scrapers.variant_evidence import (
    COLLECTION,
    collection,
    hardware_check,
    selected,
    telex_proof,
    valid_memory,
)


class AuditTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        with patch.object(database, "DATABASE", str(Path(root.name) / "review.db")):
            database.init_db()
            self.db = database.get_db()
        self.addCleanup(self.db.close)
        for store in ("priceoye", "telex", "mega"):
            self.db.execute(
                "INSERT INTO retailers(name,slug,domain) VALUES(?,?,?)",
                (store, store, store + ".pk"),
            )
        self.db.commit()
        self.when = datetime(2026, 12, 19, 8, tzinfo=timezone.utc)

    def test_import_repeat_and_sync(self):
        for i in range(2):
            self.assertEqual(audit.apply(self.db, now=self.when), 27)
            sync_catalogue_master(self.db)
            self.db.commit()
            self.assertEqual(
                tuple(
                    self.db.execute("""SELECT count(*),count(distinct product_id),count(distinct variant)
                FROM detail_pairs d join products p on p.id=d.product_id WHERE p.title=d.target
                AND p.ram=d.ram AND p.storage=d.storage""").fetchone()
                ),
                (59, 27, 27),
            )
            self.assertEqual(
                self.db.execute("select count(*) from products").fetchone()[0], 27
            )
            self.assertEqual(
                self.db.execute("select count(*) from offers").fetchone()[0], 0
            )

    def test_failed_leg_rolls_back_batch(self):
        self.db.execute("update retailers set is_active=0 where slug='telex'")
        self.db.commit()
        with self.assertRaises(ValueError):
            audit.apply(self.db, now=self.when)
        for table in (
            "products",
            "detail_pairs",
            "detail_sources",
            "variant_links",
            "detail_history",
        ):
            self.assertEqual(
                self.db.execute("select count(*) from " + table).fetchone()[0], 0
            )

    def test_expired_snapshot_rejected(self):
        with self.assertRaises(ValueError):
            audit.apply(self.db, now=self.when.replace(day=23))

    def test_manifest_tampering(self):
        with patch.object(audit, "MANIFEST") as f:
            f.read_bytes.return_value = b"{}"
            with self.assertRaises(ValueError):
                audit.read_audit()

    def test_cannot_replace_newer_evidence(self):
        audit.apply(self.db, now=self.when)
        self.db.execute(
            "update detail_pairs set checked='2026-12-19T08:00:00Z' where store='mega'"
        )
        self.db.commit()
        with self.assertRaises(ValueError):
            audit.apply(self.db, now=self.when)

    def test_no_conflicting_chipset_mapping(self):
        self.db.execute(
            """insert into products(title,brand,slug,match_key,ram,storage,specs_json)
          values('Samsung Galaxy A17 6GB 128GB','Samsung','old','old','6GB','128GB',?)""",
            (json.dumps({"chipset": "Exynos 1330"}),),
        )
        self.db.execute("""insert into offers(product_id,retailer_id,title,price,url) values
         (1,1,'Samsung Galaxy A17',77000,'https://priceoye.pk/mobiles/other')""")
        self.db.commit()
        audit.apply(self.db, now=self.when)
        self.assertFalse(
            self.db.execute(
                "select product_id from detail_pairs where product_id=1"
            ).fetchone()
        )


class SellerTests(unittest.TestCase):
    def test_only_main_collection(self):
        card = '<article class="nc-card"><a class="nc-card__link" href="/products/a57">Samsung A57</a><b class="nc-price">Rs 152,000</b></article>'
        html = (
            "<h1>PTA Approved Mobiles</h1><main>"
            + card
            + "</main>"
            + card.replace("a57", "toy")
        )
        items, _ = collection(html, COLLECTION)
        self.assertEqual(list(items), ["https://www.telex.pk/products/a57"])
        self.assertEqual([x["url"] for x in _parse_collection_page(html)], list(items))
        with self.assertRaises(ValueError):
            collection(html.replace("PTA Approved", "Other"), COLLECTION)

    def test_wrong_or_disabled_option(self):
        q = dict(sku="777", price=130000, title="Samsung Galaxy A57")
        html = """<main><h1>Samsung Galaxy A57</h1><form class="npdp__form"><input name="id" data-variant-input value="777">
        <button class="npdp__atc" type="submit">Add to cart</button></form>
        <div class="npdp__price-box"><span data-price>Rs 130,000</span></div></main>"""
        self.assertTrue(selected(q, html))
        for a, b in [
            ("777", "111"),
            ("A57", "A56"),
            ("130,000", "120,000"),
            ("<button", "<button disabled"),
        ]:
            self.assertFalse(selected(q, html.replace(a, b)))

    def test_physical_memory(self):
        q = dict(ram=8, storage=256)
        spec = {"RAM": "8GB + 8GB Extended", "Internal Memory": "256GB"}
        self.assertTrue(valid_memory(q, spec))
        self.assertFalse(valid_memory(dict(q, ram=16), spec))
        self.assertFalse(valid_memory(dict(q, storage=128), spec))

    def test_hardware_conflict(self):
        quotes = [
            dict(
                brand="samsung",
                model="a17",
                ram=8,
                storage=256,
                sim="dualsim",
                network="4g",
                reason="",
                chip=c,
                store=s,
            )
            for s, c in [
                ("mega", "exynos1330"),
                ("telex", "heliog99"),
                ("priceoye", "heliog99"),
            ]
        ]
        hardware_check(quotes)
        self.assertEqual([q["reason"] for q in quotes], ["conflicting chipset", "", ""])

    def test_footer_is_not_evidence(self):
        self.assertTrue(
            telex_proof({"url": "https://www.telex.pk/products/a57"}, {}, {}, {})
        )
