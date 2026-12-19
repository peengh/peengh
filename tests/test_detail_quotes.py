"""Public markup reduced to synthetic test data. No network or production writes."""

from pathlib import Path
import json
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch
import database
from integrity import prepare
from live_variants import refresh
from scrapers.detail_quotes import parse, quote

PO = "https://priceoye.pk/mobiles/samsung/galaxy-a57"
MEGA = "https://www.mega.pk/mobiles_products/123/a57.html"
NAME = "Samsung Galaxy A57 5G"
TITLE = NAME + " 12GB RAM 256GB Storage PTA Approved"


def priceoye(quantity=3, gift="", price=160000):
    offers = dict(
        priceCurrency="PKR",
        price="150000.00",
        url=PO,
        availability="https://schema.org/InStock",
        itemCondition="https://schema.org/NewCondition",
    )
    ld = {"@type": "Product", "name": NAME, "offers": offers}
    specs = json.dumps({"General": [{"SIM Support": "SIM 1 + SIM 2", "5G": "Yes"}]})
    data = dict(id=51, title=NAME, specification=specs)
    options = {}
    for key, ram, space, amount in [
        (1, 8, 256, 150000),
        (2, 12, 256, price),
        (3, 12, 512, 190000),
    ]:
        options[f"{space}gb - {ram}gb ram"] = [
            dict(
                product_id=51,
                store_id=9999,
                store_name="Priceoye",
                flavor_id=key,
                product_price=f"{amount:,}",
                product_availability="In Stock",
                product_availability_index=1,
                stock_qty=quantity,
                gift=gift,
            )
        ]
    cfg = dict(
        selectedColor="navy",
        selectedSize=next(iter(options)),
        selectedStorePrice=150000,
        selectedProductId=51,
        selectedFlavorId=1,
        dataPrices={"navy": options},
    )
    return (
        '<script type="application/ld+json">'
        + json.dumps(ld)
        + "</script><script>window.product_data = "
        + json.dumps(dict(dataSet=data, product_config=cfg))
        + ";</script>"
        + "".join(
            f'<a data-vars-location="storage" data-vars-value="{k}"></a>'
            for k in options
        )
    )


def mega(ram="12GB", pta="Yes", condition="New", status="Available"):
    return (
        f'<h2 class="product-title">{TITLE}</h2><span id="sku">123</span>'
        f'<div class="condition-div">Item Condition: {condition}</div><div class="stock-detail">Stock Info: {status}</div>'
        '<meta property="product:price:amount" content="175000.00"><meta property="product:price:currency" content="PKR">'
        '<div class="desc-price" content="175000"></div><table>'
        + "".join(
            f'<tr><td class="ha">{k}</td><td class="val">{v}</td></tr>'
            for k, v in [
                ("RAM", ram),
                ("Internal storage space", "256 GB"),
                ("5G Support", "Yes"),
                ("Dual SIM card support", "Yes"),
                ("PTA Approved", pta),
            ]
        )
        + "</table>"
    )


class EvidenceTests(unittest.TestCase):
    def test_option_prices_not_default(self):
        rows = parse("priceoye", PO, priceoye())
        self.assertEqual(
            [(q["ram"], q["storage"], q["price"]) for q in rows],
            [(8, 256, 150000), (12, 256, 160000), (12, 512, 190000)],
        )
        self.assertTrue(all(not q["reason"] for q in rows))

    def test_stock_and_gifts(self):
        self.assertFalse(parse("priceoye", PO, priceoye(quantity=0)))
        self.assertTrue(
            all(q["reason"] for q in parse("priceoye", PO, priceoye(gift="adapter")))
        )
        self.assertFalse(parse("mega", MEGA, mega(status="Not Available")))

    def test_invalid_source_and_price(self):
        for url, html in [
            (PO.replace("priceoye.pk", "priceoye.pk.example.org"), priceoye()),
            (PO, priceoye().replace("150000.00", "151000.00")),
            (PO, priceoye().replace('"PKR"', '"USD"')),
        ]:
            with self.assertRaises(ValueError):
                parse("priceoye", url, html)

    def test_mega_conflicting_claims(self):
        with self.assertRaises(ValueError):
            parse("mega", MEGA, mega(ram="8GB"))
        for html in [mega(pta="No"), mega(condition="Open box")]:
            self.assertTrue(parse("mega", MEGA, html)[0]["reason"])

    def test_modes_and_commercial_terms(self):
        for suffix in [
            " USA",
            " Single SIM",
            " 4G",
            " refurbished",
            " installments",
            " Non-PTA",
        ]:
            self.assertTrue(
                quote(
                    "mega",
                    MEGA,
                    TITLE + suffix,
                    "12GB 256GB",
                    175000,
                    123,
                    new=True,
                    network="5g",
                    sim="dualsim",
                )["reason"]
            )

    def test_samsung_sku_not_first_option(self):
        url = "https://www.samsung.com/pk/smartphones/test/buy/"
        products = [
            dict(
                sku=sku,
                name=NAME,
                additionalProperty=dict(name="storage", value="256 GB｜12 GB"),
                offers=dict(
                    url=url + "?" + sku,
                    priceCurrency="PKR",
                    price=price,
                    itemCondition="NewCondition",
                    availability="InStock",
                ),
            )
            for sku, price in [("SM-X1", 150000), ("SM-X2", 200000)]
        ]
        data = json.dumps([{"@type": "ProductGroup", "hasVariant": products}])
        rows = parse(
            "samsung",
            url + "?modelCode=SM-X2",
            '<script type="application/ld+json">' + data + "</script>",
        )
        self.assertEqual(rows[0]["price"], 200000)
        self.assertEqual(rows[0]["reason"], "PTA not confirmed")


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(database, "DATABASE", str(Path(tmp.name) / "test.db"))
        root.start()
        self.addCleanup(root.stop)
        database.init_db()
        self.db = database.get_db()
        self.addCleanup(self.db.close)
        self.db.executemany(
            "INSERT INTO retailers(id,name,slug,domain) VALUES(?,?,?,?)",
            [
                (1, "Mega", "mega", "mega.pk"),
                (2, "PriceOye", "priceoye", "priceoye.pk"),
            ],
        )
        self.db.executemany(
            "INSERT INTO products(id,title,brand,slug,match_key,ram,storage) VALUES(?,?,'Samsung',?,?,?,?)",
            [
                (1, NAME + " 12GB 256GB", "a57-12", "A", "12GB", "256GB"),
                (2, NAME, "a57", "B", "", ""),
                (3, NAME + " 12GB 256GB", "orphan", "C", "12GB", "256GB"),
            ],
        )
        self.db.executemany(
            "INSERT INTO offers(id,product_id,retailer_id,title,price,url,pta_status) VALUES(?,?,?,?,?,?,'approved')",
            [(1, 1, 1, TITLE, 175000, MEGA), (2, 2, 2, NAME, 150000, PO)],
        )
        self.db.commit()
        self.inputs = {PO: priceoye(), MEGA: mega()}

    def fetch(self, url, **opts):
        self.assertFalse(opts["allow_redirects"])
        return SimpleNamespace(url=url, status_code=200, content=self.inputs[url])

    def summary(self):
        db = database.get_db()
        try:
            prepare(db, slugs=["a57-12"])
            return [
                tuple(x)
                for x in db.execute(
                    "SELECT low,high,stores FROM summaries WHERE exact=1 AND stores>=2"
                )
            ]
        finally:
            db.close()

    def test_qualified_comparison_and_scoped_refresh(self):
        self.assertEqual(self.summary(), [])
        self.assertEqual(refresh(self.db, fetch=self.fetch)["comparisons"], 1)
        self.assertEqual(self.summary(), [(160000, 175000, 2)])
        self.inputs[PO] = priceoye(price=163000)
        refresh(self.db, fetch=self.fetch, product_id=1)
        self.assertEqual(self.summary(), [(163000, 175000, 2)])
        self.assertEqual(
            self.db.execute("SELECT min(price) FROM detail_history").fetchone()[0],
            160000,
        )
        self.assertEqual(
            self.db.execute("SELECT price FROM offers WHERE id=2").fetchone()[0], 150000
        )

    def test_same_seller_and_missing_option(self):
        self.inputs[MEGA] = mega(condition="Used")
        self.assertEqual(refresh(self.db, fetch=self.fetch)["comparisons"], 0)
        self.inputs[MEGA] = mega()
        self.inputs[PO] = priceoye().replace("256gb - 12gb ram", "256gb - 16gb ram")
        self.assertEqual(refresh(self.db, fetch=self.fetch)["comparisons"], 0)

    def test_expiry_reclassification_and_wrong_target(self):
        refresh(self.db, fetch=self.fetch)
        for sql in [
            "UPDATE detail_pairs SET checked='2000-01-01' WHERE retailer_id=1",
            "UPDATE offers SET price=1000 WHERE id=2",
            "UPDATE offers SET in_stock=0 WHERE id=1",
            "UPDATE retailers SET is_active=0 WHERE id=1",
            "UPDATE offers SET pta_status='non_pta' WHERE id=1",
            "UPDATE products SET ram='8GB' WHERE id=1",
        ]:
            with self.subTest(sql=sql):
                baseline = self.db.execute("SELECT * FROM detail_pairs").fetchall()
                self.assertTrue(baseline)
                import sqlite3

                copy = sqlite3.connect(":memory:")
                copy.row_factory = sqlite3.Row
                self.db.backup(copy)
                try:
                    copy.execute(sql)
                    prepare(copy)
                    self.assertEqual(
                        copy.execute("SELECT COUNT(*) FROM confirmed").fetchone()[0], 0
                    )
                    self.assertEqual(
                        copy.execute(
                            "SELECT COUNT(*) FROM verified_history"
                        ).fetchone()[0],
                        0,
                    )
                finally:
                    copy.close()

    def test_sold_out_refresh_removes_pair(self):
        refresh(self.db, fetch=self.fetch)
        self.inputs[PO] = priceoye(quantity=0)
        refresh(self.db, fetch=self.fetch, product_id=1)
        self.assertFalse(self.summary())
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM unavailable_details").fetchone()[0], 1
        )
