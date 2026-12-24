"""Release checks use a synthetic SQLite database and never contact stores."""
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from werkzeug.datastructures import MultiDict
import database
from app import app, build_price_history_context, recommend
from buying_pages import PAGES
from integrity import inspect_offer, memory, prepare, specs
from matching import source_groups
from observations import observe
from smart_finder import BUDGET_RANGES, PRIORITY_OPTIONS, money_bounds, parse_preferences
from scrapers.utils import classify_pta_status


class EvidenceTests(unittest.TestCase):
    def test_physical_memory(self):
        values=specs({"specs_json":json.dumps({"hardware":{"ram":"8 GB + 8 GB extended","storage":"256 GB"}})})
        self.assertEqual((values["ram"],values["extended_ram"],values["storage"]),("8GB","8GB","256GB"))
        self.assertEqual(memory("128GB/256GB"),(None,None))
        self.assertEqual(memory("A55 8/256"),(8,256))
        self.assertEqual(memory("12 GB RAM 1 TB"),(12,1024))
        self.assertEqual(specs({"specs_json":"bad json"}),{})

    def test_model_and_purchase_conflicts(self):
        def check(name):
            return inspect_offer(name,"Samsung Galaxy A55 5G Dual SIM","8GB","256GB","new","https://example.org/item")
        self.assertEqual(check("Galaxy A55 5G Dual SIM 8/256 PTA Approved"),"exact")
        for name in ("A56 5G","A55 4G","A55 Pro","A55 5G Single SIM","A55 12/256","A55 8/128"):
            self.assertEqual(check(name),"conflict",name)
        for bad in ("deposit","used","monthly","bundle","refurbished","open box"):
            self.assertEqual(check("A55 "+bad),"review")
        self.assertEqual(check("A55"),"family")

    def test_only_high_confidence_matches_merge(self):
        a=dict(store="one",url="https://one.example/1",title="Samsung Galaxy A55 8/256 New")
        b=dict(store="two",url="https://two.example/1",title="Samsung A55 8GB 256GB New")
        self.assertEqual(len(source_groups([a,b])),1)
        self.assertEqual(len(source_groups([a,dict(b,title="Samsung A55")])),2)
        self.assertEqual(len(source_groups([a,dict(b,title="Samsung A55 8/128 New")])),2)
        self.assertEqual(len(source_groups([a,dict(b,region="USA")])),2)

    def test_pta_evidence(self):
        self.assertEqual(classify_pta_status("Non-PTA Approved","priceoye"),"non_pta")
        self.assertEqual(classify_pta_status("iPhone Rs 400000","other"),"unknown")
        self.assertEqual(classify_pta_status("PTA Approved"),"approved")

    def test_budget_endpoints(self):
        for price,key in ((29999,30000),(30000,50000),(50000,50000),(50001,100000),
                          (100000,100000),(100001,150000),(150000,150000),(150001,250000),
                          (250000,250000),(250001,0)):
            self.assertEqual([k for k,(a,b) in BUDGET_RANGES.items() if (a or 0)<=price<=(b or 1e9)],[key])
        for term in ("under 50k","camera acha ho budget 50 hazar","Rs 50,000","0.5 lakh"):
            self.assertEqual(money_bounds(term),(None,50000))
        self.assertEqual(money_bounds("30k to 50k"),(30000,50000))
        self.assertEqual(money_bounds("Galaxy S25 512GB 5000mAh"),(None,None))

    def test_daily_lows(self):
        rows=[dict(price=p,date=d) for p,d in ((500,"2026-01-01"),(600,"2026-01-01"),(700,"2026-01-03"))]
        data=build_price_history_context(rows,700)
        self.assertEqual((data["records"],data["average"],data["movement"]),(2,600,200))


class SiteTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db=patch.object(database,"DATABASE",str(Path(tmp.name)/"fixture.db"))
        db.start()
        self.addCleanup(db.stop)
        opts=patch.dict(app.config,TESTING=True,BUYING_PAGES=set(),PREVIEW_BUYING_PAGES=False)
        opts.start()
        self.addCleanup(opts.stop)
        database.init_db()
        database.init_db()
        self.client=app.test_client()
        self.db=database.get_db()
        self.addCleanup(self.db.close)
        for i in range(1,5):
            self.db.execute("INSERT INTO retailers(id,slug,domain,name) VALUES(?,?,?,?)",
                            (i,f"store{i}",f"store{i}.example",f"Store {i}"))
        for i,price in enumerate((30000,40000,50000,50001,120000,250001,28000,26000),1):
            name=f"Samsung Galaxy A{40+i}"
            self.db.execute("""INSERT INTO products(id,title,brand,slug,match_key,ram,storage,camera,battery,display,specs_json)
                VALUES(?,?,'Samsung',?,?,'8GB','256GB','50MP OIS','5000mAh','AMOLED 120Hz',?)""",
                (i,name,f"galaxy-{i}",f"key-{i}",json.dumps({"chipset":"Snapdragon 8 Gen 2"})))
            for store in range(1,4 if i in (1,4) else 3 if i==2 else 2):
                self.add_offer(i,store,price+100*(store-1))
        self.db.commit()

    def add_offer(self,i,store,price,suffix="8/256 PTA Approved New",stock=1,age="-1 minute"):
        return self.db.execute("""INSERT INTO offers(product_id,retailer_id,title,price,url,in_stock,last_checked,condition,pta_status)
            VALUES(?,?,?,?,?,?,datetime('now',?),'new',?)""",
            (i,store,f"Samsung Galaxy A{40+i} "+suffix,price,f"https://store{store}.example/{i}/{price}",
             stock,age,classify_pta_status(suffix))).lastrowid

    def page(self,url,**query):
        resp=self.client.get(url,query_string=query)
        self.assertEqual(resp.status_code,200,url)
        return BeautifulSoup(resp.data,"html.parser")

    def test_all_42_home_finder_combinations(self):
        for focus in PRIORITY_OPTIONS:
            for amount in [None,*BUDGET_RANGES]:
                with self.subTest(priority=focus,budget=amount):
                    home=self.page("/",focus=focus,budget=amount)
                    finder=self.page("/smart-finder",find=1,priorities=focus,budget=amount,pta="approved")
                    left=[x.text.strip() for x in home.select("#picks .match-card h3")]
                    right=[x.text.strip() for x in finder.select("#results h3")]
                    if right:
                        self.assertEqual(left,right)
                    else:
                        self.assertTrue(left)
                        self.assertIn("Showing other PTA-approved phones",home.get_text(" ",strip=True))
                    if amount==50000:
                        self.assertEqual(len(left),3)
                    if amount==0:
                        self.assertEqual(len(left),1)
                    for card in home.select("#picks .match-card"):
                        if not right:
                            continue
                        label=card.select_one(".home-pick-label").text
                        stores=int(label.split("·")[-1].split()[0])
                        if stores==1:
                            self.assertIn("1 store, not compared",label)
                        else:
                            self.assertEqual("Finder match" in label,stores<app.config["MIN_PICK_STORES"])

    @patch.dict(app.config,MIN_PICK_STORES=2)
    def test_two_store_activity_and_no_duplicate_gaps(self):
        self.page("/compare/galaxy-2-vs-galaxy-4")
        home=self.page("/")
        self.assertIn("Peengh most compared",home.select_one(".home-pick-card").text)
        self.assertTrue(home.select("#picks .match-card"))
        for card in home.select("#picks .match-card"):
            self.assertRegex(card.text,r"[23] stores")
        self.assertFalse({a["href"] for a in home.select(".home-gap-card")} &
                         {a["href"] for a in home.select("#picks .match-card > a,.home-ledger-phone")})

    @patch.dict(app.config,MIN_PICK_STORES=3)
    def test_activity_and_no_duplicate_gaps(self):
        home=self.page("/")
        self.assertIn("Popular by page views",home.select_one(".home-pick-card").text)
        self.assertTrue(home.select(".home-gap-card"))
        for card in home.select("#picks .match-card"):
            self.assertIn("3 stores",card.text)
        self.assertFalse({a["href"] for a in home.select(".home-gap-card")} &
                         {a["href"] for a in home.select("#picks .match-card > a,.home-ledger-phone")})
        self.page("/compare/galaxy-2-vs-galaxy-4")
        feature=self.page("/").select_one(".home-pick-card")
        self.assertIn("Peengh most compared",feature.text)
        self.assertIn("A44",feature.text)

    def test_fresh_stock_and_same_store(self):
        self.add_offer(1,1,27000,"8/256 PTA Approved New Black")
        self.add_offer(1,4,1000,stock=0)
        self.add_offer(1,4,2000,"8/256 PTA Approved New Blue",age="-2 years")
        self.add_offer(1,4,0,"8/256 PTA Approved New Green")
        self.add_offer(1,4,21000,"8/256 Non-PTA New")
        self.db.commit()
        prepare(self.db)
        row=self.db.execute("SELECT * FROM summaries WHERE product_id=1 AND pta_status='approved'").fetchone()
        self.assertEqual((row["stores"],row["low"],row["high"]),(3,27000,30200))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM summaries WHERE product_id=1").fetchone()[0],2)

    def test_filters_do_not_relax(self):
        self.add_offer(2,4,21000,"8/256 Non-PTA New")
        self.add_offer(3,4,27000,"8/256 New")
        self.db.commit()
        prepare(self.db)
        def find(**query):
            return recommend(self.db,parse_preferences(MultiDict(query)))["all"]
        self.assertEqual(find(pta="non_pta")[0]["price"],21000)
        self.assertEqual(find(pta="unknown")[0]["price"],27000)
        self.assertFalse(find(brand="Apple"))
        self.assertFalse(find(storage=512))
        self.assertEqual(len(find(storage=256,budget=50000)),3)
        self.assertFalse(find(needs="under 10k"))
        self.assertTrue(find(needs="camera battery gaming under 80k"))

    def test_observations(self):
        observe(self.db,1)
        self.db.execute("UPDATE offers SET price=28500 WHERE id=1")
        observe(self.db,1)
        self.db.execute("UPDATE offers SET price=25000,in_stock=0 WHERE id=1")
        observe(self.db,1)
        self.assertEqual(tuple(self.db.execute("SELECT COUNT(*),MIN(price) FROM verified_observations").fetchone()),(1,28500))

    def test_refresh_failure_and_explicit_sold_out(self):
        before=self.db.execute("SELECT last_checked FROM offers WHERE product_id=3").fetchone()[0]
        with patch("scrapers.utils.check_price",return_value={"error":"offline"}):
            self.assertEqual(self.client.post("/api/refresh-price/3").status_code,200)
        self.assertEqual(self.db.execute("SELECT last_checked FROM offers WHERE product_id=3").fetchone()[0],before)
        with patch("scrapers.utils.check_price",return_value={"in_stock":False}):
            resp=self.client.post("/api/refresh-price/3",headers={"HX-Request":"true"})
            self.assertEqual(resp.headers.get("HX-Refresh"),"true")
        self.assertEqual(self.db.execute("SELECT in_stock FROM offers WHERE product_id=3").fetchone()[0],0)

    def test_guides_publication(self):
        for slug in PAGES:
            self.assertEqual(self.client.get("/guides/"+slug).status_code,404)
        app.config["BUYING_PAGES"]=set(PAGES)
        sitemap=self.client.get("/sitemap.xml").text
        for slug in PAGES:
            path="/guides/"+slug
            if "iphone" in slug:
                self.assertNotIn(path,sitemap)
                self.assertEqual(self.client.get(path).status_code,404)
            else:
                self.assertIn(path,sitemap)
                self.assertEqual(len(self.page(path).select("h1")),1)

    def test_autocomplete_scope_and_empty_history(self):
        self.assertIsNotNone(self.page("/api/search-suggestions",q="A41").select_one('a[href="/mobiles/galaxy-1"]'))
        self.assertIn("No verified daily prices",self.page("/mobiles/galaxy-1").text)
        self.assertIn("exact_variant",self.client.get("/api/saved-phones?id=1&evidence=1").json[0])
        self.assertNotIn("exact_variant",self.client.get("/api/saved-phones?id=1").json[0])

    def test_search_save_and_compare(self):
        self.assertEqual(self.client.get("/search?q=camera+under+50k").status_code,302)
        self.assertIn("noindex",self.client.get("/search?q=A41").headers["X-Robots-Tag"])
        self.assertEqual(self.client.get("/api/saved-phones?id=1").json[0]["price"],30000)
        r=self.client.get("/compare/galaxy-2-vs-galaxy-1?pta=approved")
        self.assertEqual(r.status_code,301)
        self.assertIn("galaxy-1-vs-galaxy-2?pta=approved",r.location)
        page=self.page("/compare/galaxy-1-vs-galaxy-2",pta="approved")
        self.assertIn("256GB",page.text)
        self.assertIn("8GB",page.text)


class ItelVariantSeoTests(SiteTests):
    def setUp(self):
        super().setUp()
        self.db.execute("""INSERT INTO products(id,title,brand,slug,match_key,ram,storage)
            VALUES(100,'Itel City 200S 4GB 128GB','Itel','itel-city-200s-d922a0df','itel-city-200s','4GB','128GB')""")
        self.db.execute("""INSERT INTO offers(id,product_id,retailer_id,title,price,url,in_stock,last_checked,condition,pta_status)
            VALUES(1000,100,1,'Itel City 200S PTA Approved',35195,'https://store1.example/itel-family',1,datetime('now'),'unknown','approved')""")
        self.db.execute("""INSERT INTO offers(id,product_id,retailer_id,title,price,url,in_stock,last_checked,condition,pta_status)
            VALUES(1001,100,2,'Itel City 200s 4GB 128GB',38999,'https://store2.example/itel-exact',1,datetime('now'),'new','unknown')""")
        self.db.commit()

    def product_page(self, query=""):
        response = self.client.get("/mobiles/itel-city-200s-d922a0df" + query)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("noindex", response.headers.get("X-Robots-Tag", ""))
        return BeautifulSoup(response.data, "html.parser")

    def structured(self, page, kind):
        return next(json.loads(tag.string) for tag in page.select('script[type="application/ld+json"]')
                    if json.loads(tag.string).get("@type") == kind)

    def test_family_approved_and_exact_unknown_never_form_exact_approved_price(self):
        page = self.product_page()
        self.assertEqual(page.title.string, "itel City 200s 4GB/128GB Price in Pakistan | Peengh")
        description = page.select_one('meta[name="description"]')["content"]
        self.assertEqual(description, "Check itel City 200s prices in Pakistan, compare seller-reported PTA status and see which offers confirm 4GB RAM and 128GB storage.")
        self.assertEqual(page.select_one('meta[property="og:description"]')["content"], description)
        self.assertNotIn("Rs 35,195", description)
        self.assertIn("No confirmed PTA-approved price for 4GB/128GB", page.get_text(" ", strip=True))
        self.assertIn("They do not confirm the listed RAM/storage configuration", page.get_text(" ", strip=True))
        self.assertIn("check variant", page.get_text(" ", strip=True).lower())
        self.assertNotIn("offers", self.structured(page, "Product"))
        faq_text = json.dumps(self.structured(page, "FAQPage"))
        self.assertIn("No confirmed PTA-approved price for 4GB/128GB", faq_text)
        self.assertIn("model-level offers do not confirm", faq_text)
        self.assertNotIn("It currently has 1 in-stock store offer", faq_text)

    def test_exact_unknown_pta_is_separate_and_has_supported_markup(self):
        page = self.product_page("?pta=unknown")
        self.assertIn("Rs 38,999", page.get_text(" ", strip=True))
        product = self.structured(page, "Product")
        self.assertEqual(product["offers"]["lowPrice"], 38999)
        self.assertNotIn("Rs 35,195", json.dumps(product["offers"]))

    def test_exact_approved_offers_enable_price_metadata_and_aggregate_markup(self):
        self.db.execute("UPDATE offers SET pta_status='approved',condition='new',title='Itel City 200s 4GB 128GB PTA Approved' WHERE id=1000")
        self.db.execute("UPDATE offers SET price=36999,pta_status='approved',title='Itel City 200s 4GB 128GB PTA Approved' WHERE id=1001")
        self.db.commit()
        page = self.product_page()
        description = page.select_one('meta[name="description"]')["content"]
        self.assertIn("start at Rs 35,195 for listings marked PTA approved by sellers", description)
        self.assertNotIn("1 Store Price", page.title.string)
        product = self.structured(page, "Product")
        self.assertEqual(product["offers"]["lowPrice"], 35195)
        self.assertEqual(product["offers"]["highPrice"], 36999)
        self.assertEqual(product["offers"]["offerCount"], 2)

    def test_verified_to_unverified_transition_clears_price_and_offer_markup(self):
        self.db.execute("UPDATE offers SET pta_status='approved',condition='new',title='Itel City 200s 4GB 128GB PTA Approved'")
        self.db.commit()
        self.assertIn("offers", self.structured(self.product_page(), "Product"))
        self.db.execute("UPDATE offers SET in_stock=0")
        self.db.commit()
        page = self.product_page()
        self.assertEqual(page.select_one('meta[name="description"]')["content"], "No current in-stock price is listed for the itel City 200s in Pakistan. Check specifications and read Peengh’s review before buying.")
        self.assertIn("No prices available", page.get_text(" ", strip=True))
        self.assertNotIn("offers", self.structured(page, "Product"))
        self.assertNotIn("Lowest to highest", page.get_text(" ", strip=True))
