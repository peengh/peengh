"""Offline retailer matching regression cases. No external stores or production writes."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
import database
from daily_update import apply_updates, validate_offers
from integrity import inspect_offer, prepare
from match_review import run
from matching import evidence, grouping_key, source_groups
from retailer_claims import claim
from scrapers.alfamall import _clean_title

URL="https://one.example/samsung-a37-5g-8gb-256gb"
MODEL="Samsung Galaxy A37 5G 8GB 256GB"


class EvidenceTests(unittest.TestCase):
    def test_aliases_and_memory_separators(self):
        titles=["Samsung Galaxy A37 5G-Awesome Charcol-256GB - 8GB RAM-PTA Approved",
                "Samsung A37 5G 8/256","Galaxy A37 5G 8GB+256GB",
                "Samsung Galaxy A37 8GB RAM 256GB Storage 5G PTA APPROVED"]
        groups=source_groups([dict(title=t,url=URL+str(i),store=str(i)) for i,t in enumerate(titles)])
        self.assertEqual(len(groups),1)
        self.assertEqual(inspect_offer(titles[2],MODEL,"8GB","256GB","new",URL),"exact")
        self.assertEqual(inspect_offer("Tecno Spark 50 6+128 GB","Tecno Spark 50 6 PLUS 128GB",
                                       None,"128GB","unknown",URL),"family")

    def test_configuration_boundaries(self):
        variants=[MODEL,MODEL.replace("8GB","12GB"),MODEL.replace("256GB","128GB"),
                  MODEL.replace("5G","4G"),MODEL.replace("5G","Pro 5G"),MODEL+" Dual SIM",
                  MODEL+" Single SIM","Samsung Galaxy A37 5G",MODEL+" Brand New"]
        self.assertEqual(len(source_groups([dict(title=t) for t in variants])),len(variants))
        for field in ["sim","network","region","gtin","model_number"]:
            self.assertNotEqual(grouping_key(dict(title=MODEL,**{field:"X"})),
                                grouping_key(dict(title=MODEL,**{field:"Y"})))
        self.assertEqual(evidence(dict(title="Samsung Galaxy A37 8GB + 8GB virtual RAM 256GB"))[1],"low")
        self.assertEqual(inspect_offer("Samsung Galaxy S26+ 256GB","Samsung Galaxy S26 256GB",
                                       "","256GB","unknown",URL),"conflict")

    def test_merchant_promotion_is_not_product_identity(self):
        promotion = MODEL + " PTA Approved Official Warranty With Free SURPRISE GIFT Electro Ease"
        self.assertEqual(grouping_key(dict(title=promotion)), grouping_key(dict(title=MODEL)))
        self.assertEqual(grouping_key(dict(title=MODEL.replace("256GB", "128GB") + " With Free SURPRISE GIFT Electro Ease")),
                         grouping_key(dict(title=MODEL.replace("256GB", "128GB"))))
        self.assertNotEqual(grouping_key(dict(title=promotion)),
                            grouping_key(dict(title=MODEL.replace("256GB", "128GB"))))

    def test_claims_require_evidence_and_respect_negatives(self):
        self.assertEqual(claim(MODEL+" Official Warranty","one",URL)[0],"unknown")
        self.assertEqual(claim(MODEL+" Official PTA Aproved","one",URL)[0],"approved")
        self.assertEqual(claim(MODEL,"one",URL,True),("approved","feed"))
        for value in [False,0,"false","non-pta"]:
            self.assertEqual(claim(MODEL+" PTA Approved","one",URL,value)[0],"non_pta")
        title=_clean_title(MODEL+" PTA Approved by Seller Non-PTA")
        self.assertEqual(claim(title,"one",URL,True)[0],"non_pta")
        self.assertEqual(claim(MODEL,"priceoye",URL)[0],"unknown")
        self.assertEqual(claim(MODEL,"priceoye","https://priceoye.pk/mobiles/samsung/a37")[0],"approved")


class RetailerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        db=patch.object(database,"DATABASE",str(self.path))
        db.start()
        self.addCleanup(db.stop)
        database.init_db()
        self.db=database.get_db()
        self.addCleanup(self.db.close)
        self.stores={}
        for store in ["one","two","three"]:
            self.stores[store]=self.db.execute("INSERT INTO retailers(slug,name,domain) VALUES(?,?,?)",
                                              (store,store,store+".example")).lastrowid
        self.db.commit()

    def item(self,store,title=MODEL,**extra):
        raw=dict(title=title,price=60000,url=URL.replace("one.",store+"."),**extra)
        return validate_offers([raw],store)[0]

    def ingest(self,*items):
        apply_updates(source_groups(items),self.stores,{i["store"] for i in items})

    def test_new_store_joins_old_product_and_replays_safely(self):
        a=self.item("one")
        b=self.item("two","Samsung A37 5G 8/256")
        self.ingest(a)
        original=self.db.execute("SELECT product_id FROM offers").fetchone()[0]
        self.ingest(b)
        self.ingest(a,b)
        self.assertEqual([r[0] for r in self.db.execute("SELECT product_id FROM offers")],[original]*2)
        self.ingest(self.item("two",MODEL.replace("A37","A57")))
        self.assertEqual(self.db.execute("SELECT title FROM offers WHERE retailer_id=?",
                                        (self.stores["two"],)).fetchone()[0],b["title"])

    def test_promotional_offer_joins_verified_variant_without_rewriting_source(self):
        self.ingest(self.item("one"))
        promotion = self.item("two", MODEL + " PTA Approved Official Warranty With Free SURPRISE GIFT Electro Ease")
        self.ingest(promotion)
        rows = self.db.execute("SELECT p.title,o.title,o.url FROM offers o JOIN products p ON p.id=o.product_id ORDER BY o.id").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], rows[0][0])
        self.assertIn("Free SURPRISE GIFT Electro Ease", rows[1][1])
        self.assertEqual(rows[1][2], promotion["url"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)

    def test_feed_metadata_must_match_observation(self):
        self.ingest(self.item("one",pta_status=True),self.item("two",pta_status=True))
        self.db.execute("UPDATE listing_evidence SET checked='2020-01-01' WHERE offer_id=(SELECT MIN(id) FROM offers)")
        prepare(self.db)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM eligible WHERE pta_status='approved'").fetchone()[0],1)

    def test_home_threshold_counts_distinct_approved_retailers(self):
        from app import app
        a=self.item("one",pta_status=True)
        duplicate={**a,"title":MODEL+" Black","url":URL+"-black"}
        self.ingest(a,duplicate,self.item("two",pta_status=True),self.item("three"))
        for minimum,count in [(2,1),(3,1)]:
            with patch.dict(app.config,MIN_PICK_STORES=minimum,TESTING=True):
                doc=BeautifulSoup(app.test_client().get("/").data,"html.parser")
                for selector in (".home-pick-card",".match-card",".home-ledger-phone"):
                    self.assertEqual(len(doc.select(selector)),count,selector)

    def test_home_falls_back_to_single_store_without_calling_it_compared(self):
        from app import app
        self.ingest(self.item("one",pta_status=True))
        with patch.dict(app.config,MIN_PICK_STORES=3,TESTING=True):
            doc=BeautifulSoup(app.test_client().get("/").data,"html.parser")
        self.assertIsNotNone(doc.select_one(".home-pick-card"))
        self.assertTrue(doc.select("#picks .match-card"))
        self.assertTrue(doc.select(".home-ledger-phone"))
        self.assertIn("1 store, not compared",doc.select_one("#picks .home-pick-label").text)
        self.assertIn("0 models priced at 2+ stores",doc.get_text(" ",strip=True))
        self.assertNotIn("0 ranges",doc.get_text(" ",strip=True))

    def test_repair_is_copy_only_and_repeatable(self):
        self.ingest(self.item("one"),self.item("two"))
        self.db.execute("UPDATE products SET title=?,ram='12GB',slug='old-variant',match_key='legacy'",
                        (MODEL.replace("8GB","12GB"),))
        self.db.commit()
        before=self.path.read_bytes()
        plan=run(self.path)["plan"]
        self.assertEqual(len(plan["corroborated_splits"]),1)
        out=self.path.with_name("copy.db")
        self.assertEqual(run(self.path,out)["applied"],plan)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertFalse(run(out)["plan"]["corroborated_splits"])
        with self.assertRaises(FileExistsError):
            run(self.path,out)
        with sqlite3.connect(out) as copy:
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM offer_match_log").fetchone()[0],2)
            self.assertEqual(copy.execute("SELECT * FROM price_history ORDER BY id").fetchall(),
                             [tuple(r) for r in self.db.execute("SELECT * FROM price_history ORDER BY id")])
        self.db.execute("DELETE FROM offers WHERE retailer_id=?",(self.stores["two"],))
        self.db.commit()
        self.assertFalse(run(self.path)["plan"]["corroborated_splits"])
