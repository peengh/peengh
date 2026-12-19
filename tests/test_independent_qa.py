"""Second-pass regression checks. All fixtures are local and disposable."""
from unittest import TestCase
from unittest.mock import patch
from werkzeug.datastructures import MultiDict
import tempfile
from pathlib import Path
import database
from app import app,build_price_history_context
from bs4 import BeautifulSoup
from integrity import inspect_offer,memory,prepare
from matching import grouping_key
from retailer_claims import claim
from smart_finder import parse_preferences,_camera_score,_metrics,rank_phones
from daily_update import validate_offers,apply_updates
from matching import source_groups
from observations import observe
import json

def prefs(q,**args):
    return parse_preferences(MultiDict(dict(needs=q,**args)))

def camera(s):
    return _camera_score(_metrics(dict(camera=s)))

class IndependentChecks(TestCase):
    def test_different_brands_or_lines_and_model_suffixes(self):
        for other in ("Oppo A55","Samsung Galaxy A55s","Samsung Galaxy A55 Ultra",
                      "Samsung Galaxy A55 Pro","Samsung Galaxy A55 Plus","Samsung Galaxy A55 5G USA"):
            with self.subTest(title=other):
                self.assertNotIn(inspect_offer(other+" 8/256","Samsung Galaxy A55 4G China","8GB","256GB","new","https://shop.example/x"),("family","exact"))
        for other in ("Oppo A55","Samsung Galaxy A55 test model","Samsung Galaxy A55 LTE"):
            with self.subTest(name=other):
                self.assertNotEqual(inspect_offer(other+" 8/256","Samsung Galaxy A55","8GB","256GB","new","https://shop.example/x"),"exact")

    def test_commercial_terms_cannot_make_price_gap(self):
        for words in ["buy now pay later","per month","deposit","instalment","exchange only","bundle","on contract"]:
            with self.subTest(words=words):
                self.assertNotIn(inspect_offer("Samsung Galaxy A55 8/256 "+words,"Samsung Galaxy A55",
                                              "8GB","256GB","new","https://shop.example/x"),("exact","family"))

    def test_memory_separator_and_same_brand_different_line(self):
        self.assertEqual(inspect_offer("Oppo A6k 4GB RAM + 128GB","Oppo A6k 4GB 128GB",
                                       "4GB","128GB","new","https://store.example/a"),"exact")
        self.assertEqual(inspect_offer("OnePlus Nord CE 3 8/256","OnePlus Nord 3",
                                       "8GB","256GB","new","https://store.example/a"),"conflict")
        self.assertEqual(inspect_offer("FAYWA F14 Pro (4 Sim)","Faywa F14 Pro",
                                       "","","unknown","https://store.example/a"),"family")

    def test_model_line_does_not_prove_condition(self):
        from catalogue import classify_condition
        name="VgoTel New 17 4GB 64GB PTA Approved"
        self.assertEqual(classify_condition(name),"unknown")
        self.assertEqual(classify_condition(name+" sealed"),"new")
        self.assertEqual(inspect_offer(name,"VGO Tel 17","4GB","64GB","new","https://shop.example/p"),"family")

    def test_registered_aliases_and_misfiled_brand(self):
        for source,model in [("Me Mobile L109","MeMobile L109"),("XMobille Retro 100","XMobile Retro 100"),
                             ("Etachi 130 Lite","E-Tachi 130 Lite"),("Digit4G Energy","Digit Energy")]:
            self.assertEqual(inspect_offer(source,model,"","","unknown","https://shop.example/1"),"family")
        self.assertEqual(inspect_offer("Qmobile Q Galaxy","Samsung Qmobile Q Galaxy","","","unknown","https://shop.example/1"),"conflict")

    def test_variant_specific_feed_and_stock(self):
        from scrapers.telex import _parse_json_products
        from scrapers.feeds import _normalize_record
        from scrapers.alfamall import _extract_products
        variants=[dict(id=123,title="8GB 128GB",price="34999",available=False),
                  dict(id=456,title="8GB 256GB",price="41999",available=True)]
        rows=_parse_json_products([dict(title="Samsung Galaxy A55",handle="a55",variants=variants)])
        self.assertEqual([(r["storage"],r["price"],r["in_stock"]) for r in rows],
                         [("128GB",34999,False),("256GB",41999,True)])
        self.assertTrue(rows[-1]["url"].endswith("?variant=456"))
        raw=dict(title="Samsung Galaxy A55 8/256",price=40000,url="https://shop.example/a",ram=12,storage=256)
        self.assertFalse(validate_offers([raw],"r1"))
        item=_normalize_record(dict(raw,ram=8,pta_approved=False,in_stock="false"),{})
        converted=validate_offers([item],"r1")[0]
        self.assertFalse(converted["in_stock"])
        self.assertEqual(converted["storage"],"256GB")
        self.assertFalse(converted["pta_status"])
        record=dict(title="Samsung Galaxy A55 8/256",handle="a55",images=[],sold_out=False,
                    variants=[{"variant_detail":dict(v,discounted_price=v["price"])} for v in variants])
        with patch("scrapers.alfamall._records",return_value={"one":record}):
            self.assertFalse(_extract_products(None))

    def test_ambiguous_and_mixed_sizes(self):
        self.assertEqual(memory("Samsung Galaxy A55 8/256"),(8,256))
        self.assertEqual(memory("Samsung A55 12GB or 8/256"),(None,None))
        self.assertNotEqual(memory("8GB+8GB extended RAM 256GB")[0],16)
        self.assertEqual(memory("Samsung A55 8GB RAM + 128GB"),(8,128))
        self.assertNotEqual(grouping_key({"title":"Samsung Galaxy S25+ 8/256"}),grouping_key({"title":"Samsung Galaxy S25 8/256"}))

    def test_ambiguous_pta_signals(self):
        for words in ("PTA Approved?","PTA Approved (non compliant)","PTA approved - PTA tax unpaid",
                      "PTA Approved - patch","PTA approval pending","PTA approved CPID","PTA Approved - JV"):
            with self.subTest(words=words):
                self.assertNotEqual(claim(words,"priceoye","https://priceoye.pk/mobiles/apple/test")[0],"approved")
        self.assertEqual(claim("PTA approved","store","https://store.example/x","not PTA approved")[0],"non_pta")

    def test_camera_flags_have_to_be_positive(self):
        self.assertIsNone(camera("No camera"))
        self.assertIsNone(camera("Not available"))
        self.assertIsNone(camera("Front: 50MP"))
        for neg in ["no optical image stabilization","without OIS","no 4K","no autofocus",
                    "no telephoto, no ultrawide","OIS: No","does not support OIS"]:
            with self.subTest(neg=neg):
                self.assertEqual(camera("50MP "+neg),camera("50MP"))
        self.assertGreater(camera("12MP OIS dual pixel autofocus 4K"),camera("108MP"))
        self.assertEqual(camera("50MP · Front: 50MP 4K"),camera("50MP"))

    def test_specific_models_exclude_siblings(self):
        for name,brand,wrong in [("Pixel 8","Google","OnePlus 8 Pro"),("Oppo Reno 12","Oppo","Oppo A6"),
            ("iPhone 16","Apple","Apple iPhone 16 Pro"),("Samsung S25+","Samsung","Samsung S25 Ultra"),
            ("Redmi Note 13 Pro","Xiaomi","Xiaomi Redmi Note 13 Pro Plus"),("Samsung A55","Samsung","Samsung A55s")]:
            p=prefs(name+" under 500k")
            def result(t):
                return rank_phones([dict(brand=brand if "OnePlus" not in t else "OnePlus",id=1,title=t,approved_price=60000)],p)["all"]
            with self.subTest(name=name):
                self.assertTrue(result(name.replace("+"," Plus")))
                self.assertFalse(result(wrong))
        self.assertEqual(prefs("Pixel 8 under 200k")["brand"],"Google")

    def test_natural_language_examples(self):
        for q,high,brand,pta,preferences in [
            ("Best camera phone under 50000",50000,"any","approved",["camera"]),
            ("Best mobile under 50k",50000,"any","approved",[]),
            ("Gaming phone under 80k",80000,"any","approved",["performance"]),
            ("Samsung under 100000",100000,"Samsung","approved",[]),
            ("PTA approved iPhone under 150k",150000,"Apple","approved",[]),
            ("Best battery phone under 40000",40000,"any","approved",["battery"]),
            ("Camera acha ho budget 50 hazar",50000,"any","approved",["camera"]),
            ("50 hazar tak acha mobile",50000,"any","approved",[]),
            ("Battery achi ho aur camera bhi",None,"any","approved",["camera","battery"]),
            ("Non PTA iPhone under 200k",200000,"Apple","non_pta",[])]:
            p=prefs(q)
            self.assertEqual((p["budget_max"],p["brand"],p["pta"],p["priorities"]),(high,brand,pta,preferences),q)
        p=prefs("8GB RAM 256GB storage under 60000")
        self.assertEqual((p["ram"],p["storage"],p["budget_max"]),(8,256,60000))
        self.assertEqual(prefs("Non PTA iPhone under 200k",pta="approved")["pta"],"approved")
        self.assertEqual(prefs("iPhone under 200k",brand="any")["brand"],"any")
        self.assertEqual(prefs("Samsung S25 Ultra 12/256")["storage"],256)
        self.assertEqual(prefs("Nokia 3310")["budget_max"],None)

    def test_history_calendar_spacing(self):
        rows=[dict(price=n,date=f"2026-12-{d:02d}") for n,d in [(5000,1),(6000,2),(5500,11),(5501,11)]]
        c=build_price_history_context(rows,5500)
        self.assertEqual(c["average"],5500)
        self.assertEqual(c["points"].split()[1].split(",")[0],"100.0")

class IndependentData(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p=patch.object(database,"DATABASE",str(Path(tmp.name)/"local.db"))
        p.start()
        self.addCleanup(p.stop)
        database.init_db()
        self.db=database.get_db()
        self.addCleanup(self.db.close)
        for i in range(1,4):
            self.db.execute("INSERT INTO retailers(id,name,domain,slug) VALUES(?,?,?,?)",(i,str(i),str(i)+".example","r"+str(i)))
        self.db.execute("INSERT INTO products(id,title,brand,slug,ram,storage,match_key) VALUES(1,'Samsung Galaxy A55','Samsung','galaxy-a55','8GB','256GB','fixture')")
        self.db.commit()
        self.client=app.test_client()

    def offer(self,title,price,store=1,status="approved",age="-1 minute",stock=1):
        oid=self.db.execute("""INSERT INTO offers(product_id,retailer_id,title,price,url,condition,pta_status,last_checked,in_stock)
            VALUES(1,?,?,?,?,'new',?,datetime('now',?),?)""",(store,title,price,f"https://{store}.example/{price}",status,age,stock)).lastrowid
        self.db.commit()
        return oid

    def test_no_false_savings_or_unapproved_history(self):
        self.offer("Samsung Galaxy A55 8/256 PTA approved",60000)
        self.offer("Oppo A55 8/256 PTA approved",10000,2)
        self.offer("Samsung Galaxy A55 12/256 PTA approved",5000,3)
        self.offer("Samsung Galaxy A55 8/256 Blue PTA approved",61000)
        self.offer("Samsung Galaxy A55 8/256 Non PTA",20000,3,"non_pta")
        self.offer("Samsung Galaxy A55 8/256 White PTA approved",25000,3,age="-8 days")
        self.offer("Samsung Galaxy A55 8/256 Green PTA approved",30000,3,stock=0)
        prepare(self.db)
        self.assertEqual([tuple(x) for x in self.db.execute("SELECT pta_status,low,high,stores FROM summaries ORDER BY seq")],
                         [("approved",60000,60000,1),("non_pta",20000,20000,1)])
        self.assertIn("Rs 20,000",self.client.get("/mobiles/galaxy-a55?pta=non_pta").text)
        self.assertNotIn("Rs 0",self.client.get("/mobiles/galaxy-a55?pta=unknown").text)
        self.assertNotIn("Rs 10,000",self.client.get("/mobiles/galaxy-a55").text)

    def test_observations_require_fresh_source_and_pta(self):
        for title,amount,age in [("PTA Approved",60000,"-10 days"),("Non PTA",30000,"-1 minute"),("Black",51000,"-1 minute")]:
            oid=self.offer("Samsung Galaxy A55 8/256 "+title,amount,age=age)
            observe(self.db,oid)
        self.assertFalse(self.db.execute("SELECT * FROM verified_observations WHERE pta_status='approved'").fetchall())

    def test_refresh_cannot_promote_wrong_or_unknown_source(self):
        self.offer("Samsung Galaxy A55 8/256 PTA approved",60000)
        for data in [{"title":"Oppo A55 8/256","price":10000},{"title":"Samsung Galaxy A55 8/256 PTA approved","in_stock":"false","price":14000}]:
            with patch("scrapers.utils.check_price",return_value=data):
                self.client.post("/api/refresh-price/1")
        self.assertEqual(self.db.execute("SELECT price FROM offers").fetchone()[0],60000)

    def test_distinct_sellers_gap_and_history_segments(self):
        for store,price in enumerate((51000,54000,59000),1):
            self.offer("Samsung Galaxy A55 8/256 PTA Approved",price,store)
        self.offer("Samsung Galaxy A55 8/256 Black PTA Approved",58000)
        self.offer("Samsung Galaxy A55 8/256 Non PTA",30000,1,"non_pta")
        with patch.dict(app.config,MIN_PICK_STORES=3):
            doc=BeautifulSoup(self.client.get("/").data,"html.parser")
            self.assertIn("Rs 3,000",doc.select_one(".home-pick-card").text)
            self.assertIn("Rs 8,000",doc.select_one(".home-ledger-phone").find_parent("tr").text)
        product=BeautifulSoup(self.client.get("/mobiles/galaxy-a55").data,"html.parser")
        data=[json.loads(i.string) for i in product.select('script[type="application/ld+json"]')]
        offers=next(i for i in data if i["@type"]=="Product")["offers"]
        self.assertEqual((offers["priceCurrency"],offers["offerCount"],offers["lowPrice"],offers["highPrice"]),
                         ("PKR",3,51000,59000))
        rows=[dict(price=5000+i,date=f"2026-12-{i:02d}") for i in (1,2,6,9,10)]
        self.assertEqual(len(build_price_history_context(rows,5000)["segments"]),3)

    def test_ambiguous_source_never_counted_twice(self):
        group=[]
        for title in ("Samsung Galaxy A55 8GB 256GB","Samsung Galaxy A56 8GB 256GB"):
            group+=validate_offers([dict(title=title,url="https://1.example/device",price=70000)],"r1")
        apply_updates(source_groups(group),{"r1":1},{"r1"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM offers WHERE in_stock=1").fetchone()[0],0)
