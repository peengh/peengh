import json
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from bs4 import BeautifulSoup
from flask import render_template

from app import app, format_pkt_timestamp
from database import get_db
from smart_finder import BUDGET_OPTIONS, PRIORITY_OPTIONS
from reviews import REVIEWS


class CataloguePageTests(unittest.TestCase):
    """Keep the original raw-offer assertions independent of real listing expiry."""
    def setUp(self):
        import tempfile
        from pathlib import Path
        import database
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = patch.object(database,"DATABASE",str(Path(tmp.name)/"catalogue.db"))
        db.start()
        self.addCleanup(db.stop)
        database.init_db()
        conn = get_db()
        self.addCleanup(conn.close)
        for retailer in range(1,4):
            conn.execute("INSERT INTO retailers(id,slug,name,domain) VALUES(?,?,?,?)",
                (retailer, f"store{retailer}", f"Store {retailer}", f"store{retailer}.example"))
        for i in range(1,10):
            name=f"Samsung Galaxy A{40+i}"
            conn.execute("""INSERT INTO products(id,title,brand,slug,match_key,ram,storage,camera,battery,display)
                VALUES(?,?,'Samsung',?,?,'8GB','256GB','50MP OIS','5000mAh','AMOLED 120Hz')""",
                (i,name,f"galaxy-a{40+i}",str(i)))
            for retailer in range(1,4):
                conn.execute("""INSERT INTO offers(product_id,retailer_id,title,price,url,in_stock,condition,pta_status)
                    VALUES (?,?,?,?,?,1,'new','approved')""",(i,retailer,name+" 8/256 PTA Approved New",i*35000+retailer*1000,
                    f"https://store{retailer}.example/phone/{i}"))
        conn.commit()
        self.client = app.test_client()


class HomepageContentTests(CataloguePageTests):

    def test_most_compared_label_and_pkt_freshness(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Peengh most compared", html)
        self.assertNotIn("Peengh trending pick", html)
        self.assertRegex(html, r"Prices updated \d{1,2} \w{3} \d{4}, \d{2}:\d{2} PKT")

    def test_price_gap_cards_do_not_duplicate_peengh_picks(self):
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        picks = {link["href"] for link in soup.select("#picks .match-card > a, .home-ledger-phone")}
        gaps = {card["href"] for card in soup.select(".home-gaps .home-gap-card")}
        self.assertTrue(picks)
        self.assertTrue(gaps)
        self.assertTrue(picks.isdisjoint(gaps))

    def test_primary_navigation_and_picks_actions(self):
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        expected = ["Mobiles", "Compare", "Peengh Picks", "Smart Finder"]
        desktop = soup.select('nav[aria-label="Primary"] a')
        mobile = soup.select('header div[x-show="mobileMenu"] a')
        self.assertEqual([a.get_text(" ", strip=True) for a in desktop], expected)
        self.assertEqual([a.get_text(" ", strip=True) for a in mobile], expected)
        self.assertEqual(desktop[2]["href"], "/picks")
        self.assertEqual(mobile[2]["href"], "/picks")
        self.assertIsNotNone(soup.select_one('footer a[href="/picks"]'))
        self.assertIsNotNone(soup.select_one('footer a[href="/about"]'))
        self.assertIsNotNone(soup.select_one('footer a[href="/contact"]'))
        actions = soup.select("#picks .pick-actions > *")
        self.assertEqual([a.get_text(" ", strip=True) for a in actions],
                         ["Reviews", "Saved", "More filters →"])

    @patch.dict(app.config, MIN_PICK_STORES=3)
    def test_featured_trending_and_picks_have_three_approved_stores(self):
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        links = soup.select('.home-pick-card a[href^="/mobiles/"], '
                            '#picks .match-card > a[href^="/mobiles/"], .home-ledger-phone')
        slugs = {link["href"].removeprefix("/mobiles/") for link in links}
        self.assertTrue(slugs)
        conn = get_db()
        try:
            for slug in slugs:
                with self.subTest(slug=slug):
                    count = conn.execute("""
                        SELECT COUNT(DISTINCT o.retailer_id) FROM offers o
                        JOIN products p ON p.id=o.product_id
                        WHERE p.slug=? AND o.in_stock=1 AND o.price>0
                          AND o.pta_status='approved'
                    """, (slug,)).fetchone()[0]
                    self.assertGreaterEqual(count, 3)
        finally:
            conn.close()

    def test_all_homepage_focus_and_budget_combinations(self):
        budgets = [None] + [amount for amount, _label in BUDGET_OPTIONS]
        for focus in PRIORITY_OPTIONS:
            for budget in budgets:
                with self.subTest(focus=focus, budget=budget):
                    response = self.client.get("/", query_string={"focus": focus, "budget": budget})
                    self.assertEqual(response.status_code, 200)

    def test_default_description_is_retailer_neutral(self):
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        description = soup.find("meta", attrs={"name": "description"})["content"]
        self.assertNotIn("TeleX", description)
        self.assertNotIn("Mega.pk", description)

    def test_reviews_remain_on_homepage_when_filters_have_no_exact_match(self):
        response = self.client.get("/", query_string={"focus": "camera", "budget": 30000})
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertIn("Showing other PTA-approved phones", soup.get_text(" ", strip=True))
        self.assertTrue(soup.select("#picks .match-card"))
        cards = soup.select("#picks .home-review-shelf .home-gap-card")
        self.assertEqual(len(cards), len(REVIEWS))
        for review in REVIEWS:
            self.assertIn(f'/picks/reviews/{review["slug"]}', {card["href"] for card in cards})


class ComparisonAndSavedPhoneTests(CataloguePageTests):
    def setUp(self):
        super().setUp()
        soup = BeautifulSoup(self.client.get("/compare").get_data(as_text=True), "html.parser")
        self.slugs = [option["value"] for option in soup.select('select[name="first"] option[value]') if option["value"]][:2]
        self.assertEqual(len(self.slugs), 2)

    def test_compare_chooser_and_valid_comparison(self):
        first, second = self.slugs
        response = self.client.get("/compare", query_string={
            "first": second, "second": first, "go": 1,
        })
        self.assertEqual(response.status_code, 302)
        a, b = sorted(self.slugs)
        self.assertTrue(response.location.endswith(f"/compare/{a}-vs-{b}"))
        self.assertEqual(self.client.get(response.location).status_code, 200)

    def test_search_redirects_budget_and_comparison_queries(self):
        response = self.client.get("/search", query_string={"q": "best phone under 80k"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/smart-finder?", response.location)
        self.assertIn("needs=best+phone+under+80k", response.location)
        response = self.client.get("/search", query_string={"q": "Alpha vs Beta"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/compare?", response.location)
        self.assertIn("first=Alpha", response.location)
        self.assertIn("second=Beta", response.location)

    def test_saved_phone_api_returns_current_positive_prices_by_pta_category(self):
        conn = get_db()
        try:
            marks = ",".join("?" for _ in self.slugs)
            rows = conn.execute(f"""
                SELECT p.id,p.title,p.slug,o.pta_status,MIN(o.price) AS price
                FROM products p JOIN offers o ON p.id=o.product_id
                WHERE p.slug IN ({marks}) AND o.in_stock=1 AND o.price>0
                  AND o.pta_status IN ('approved','non_pta')
                GROUP BY p.id,o.pta_status
            """, self.slugs).fetchall()
            ids = [row["id"] for row in rows]
        finally:
            conn.close()
        self.assertTrue(ids)
        response = self.client.get("/api/saved-phones", query_string=[("id", n) for n in ids])
        self.assertEqual(response.status_code, 200)
        actual = response.get_json()
        expected = [dict(row) for row in rows]
        self.assertEqual(actual, expected)
        self.assertTrue(all(row["price"] > 0 and row["pta_status"] in ("approved", "non_pta")
                            for row in actual))
        self.assertEqual(self.client.get("/api/saved-phones?id=0&id=-1").get_json(), [])

    def test_saved_phone_privacy_and_compare_sitemap(self):
        privacy = self.client.get("/privacy").get_data(as_text=True)
        self.assertIn("Saved Phones and Target Prices", privacy)
        self.assertIn("local storage", privacy)
        self.assertIn("No email or push notifications are sent", privacy)
        self.assertNotIn("No messages are sent", privacy)
        sitemap = self.client.get("/sitemap.xml").get_data(as_text=True)
        self.assertIn("<loc>https://www.peengh.com/compare</loc>", sitemap)


class GuideAndBrandContentTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_review_has_seo_metadata_without_displaying_seo_fields(self):
        response = self.client.get("/picks/reviews/redmi-13-camera-review-pakistan-under-50000")
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(soup.title.string, "Best Camera Phone Under Rs 50,000 in Pakistan | Redmi 13")
        self.assertEqual(
            soup.find("meta", attrs={"name": "description"})["content"],
            "Looking for the best camera phone under Rs 50,000 in Pakistan? See why the PTA-approved Redmi 13 4G is Peengh’s daylight pick, with photo samples.",
        )
        body = soup.body.get_text(" ", strip=True)
        for text in ("SEO fields for Peengh", "SEO title", "Meta description", "URL slug"):
            self.assertNotIn(text, body)
        self.assertEqual(len(soup.select("article figure img")), 2)
        self.assertIn("CC BY-SA 4.0", body)

    def test_battery_review_preserves_evidence_and_excludes_publishing_notes(self):
        path = "/picks/reviews/redmi-15c-4g-vs-sego-epic-vs-dcode-cygnal-ultra-battery-life"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(soup.title.string, "Redmi 15C 4G vs Sego Epic vs Dcode Cygnal Ultra Battery Life")
        self.assertEqual(len(soup.select("article table")), 2)
        body = soup.body.get_text(" ", strip=True)
        for text in ("20 hours and 57 minutes", "three-way race remains open", "We didn’t test the phones ourselves"):
            self.assertIn(text, body)
        for text in ("SEO title", "Publish checklist", "Image brief"):
            self.assertNotIn(text, body)
        for link in soup.select('article a[href^="http"]'):
            self.assertEqual(link.get("target"), "_blank")
            self.assertIn("noopener", link.get("rel", []))
        finder = soup.select_one('article a[href^="/smart-finder"]')
        self.assertIsNotNone(finder)
        self.assertIn("priorities=battery", finder["href"])

    def test_galaxy_a07_review_preserves_samples_credits_and_metadata(self):
        path = "/picks/reviews/samsung-galaxy-a07-camera-review-pakistan-under-50000"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(soup.title.string, "Samsung Galaxy A07 4G Camera Review | Peengh Pakistan")
        self.assertEqual(len(soup.select("article figure img")), 3)
        body = soup.body.get_text(" ", strip=True)
        for text in ("Peengh did not test a handset", "three to four seconds", "CC BY-SA 4.0"):
            self.assertIn(text, body)
        for link in soup.select('article a[href^="http"]'):
            self.assertEqual(link.get("target"), "_blank")
            self.assertIn("noopener", link.get("rel", []))
        self.assertIsNotNone(soup.select_one('article a[href^="/smart-finder"]'))
        self.assertIn(path, self.client.get("/").get_data(as_text=True))

    def test_comparison_review_seo_variant_caveats_and_internal_links(self):
        path = "/picks/reviews/samsung-galaxy-a07-vs-redmi-15c-4g-pakistan"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("noindex", response.get_data(as_text=True).lower())
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(len(soup.select("article h1")), 1)
        self.assertEqual(len(soup.select('link[rel="canonical"]')), 1)
        self.assertEqual(soup.select_one('link[rel="canonical"]')["href"], "https://www.peengh.com" + path)
        article = json.loads(soup.select_one('script[type="application/ld+json"]').string)
        self.assertEqual(article["author"]["name"], "Peengh Reviews")
        self.assertEqual(article["datePublished"], "2026-12-23")
        body = soup.get_text(" ", strip=True)
        for text in ("Rs 0", "Rs 1,501", "did not use it as a 4GB/128GB price", "New condition and warranty are also unconfirmed"):
            self.assertIn(text, body)
        self.assertNotIn("Rs 2,004", body)
        finder = soup.select_one('article a[href^="/smart-finder"]')["href"]
        self.assertIn("budget=50000", finder)
        self.assertIn("pta=approved", finder)
        self.assertEqual(self.client.get("/sitemap.xml").get_data(as_text=True).count(path + "</loc>"), 1)
        for product_slug, anchor in (("samsung-galaxy-a07-4gb-128gb", "Galaxy A07 camera review and samples"), ("xiaomi-redmi-15c-4gb-128gb", "Redmi 15C battery test results")):
            product = self.client.get("/mobiles/" + product_slug).get_data(as_text=True)
            self.assertIn(path, product)
            self.assertIn(anchor, product)
        camera = self.client.get("/picks/reviews/samsung-galaxy-a07-camera-review-pakistan-under-50000").get_data(as_text=True)
        battery = self.client.get("/picks/reviews/redmi-15c-4g-vs-sego-epic-vs-dcode-cygnal-ultra-battery-life").get_data(as_text=True)
        self.assertIn(path, camera)
        self.assertIn(path, battery)

    def test_picks_hub_links_to_reviews_guides_and_itel_article(self):
        response = self.client.get("/picks")
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertIsNotNone(soup.select_one('a[href="/picks/reviews"]'))
        self.assertIsNotNone(soup.select_one('a[href="/guides"]'))
        self.assertIsNotNone(soup.select_one('a[href="/picks/reviews/itel-city-200s-review-pakistan"]'))
        self.assertEqual(self.client.get("/sitemap.xml").get_data(as_text=True).count("/picks</loc>"), 1)

    def test_itel_review_metadata_images_prices_and_internal_links(self):
        path = "/picks/reviews/itel-city-200s-review-pakistan"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("noindex", response.get_data(as_text=True).lower())
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(len(soup.select("article h1")), 1)
        self.assertEqual(soup.select_one('link[rel="canonical"]')["href"], "https://www.peengh.com" + path)
        article = json.loads(soup.select_one('script[type="application/ld+json"]').string)
        self.assertEqual(article["author"]["name"], "Peengh Reviews")
        self.assertEqual(article["datePublished"], "2026-12-24")
        description = "Read Peengh’s itel City 200s review for Pakistan. Weigh the 120Hz display, 50MP camera, physical RAM and charging trade-offs before buying."
        self.assertEqual(soup.select_one('meta[name="description"]')["content"], description)
        self.assertEqual(soup.select_one('meta[property="og:description"]')["content"], description)
        hero = soup.select_one("article figure img")
        self.assertNotIn("loading", hero.attrs)
        self.assertEqual((hero["width"], hero["height"]), ("1350", "1350"))
        self.assertEqual(len(soup.select("article h1")), 1)
        body = soup.get_text(" ", strip=True)
        for text in ("Rs 35,195", "Rs 36,999", "family-level", "has not independently tested", "Image credit: itel Pakistan"):
            self.assertIn(text, body)
        self.assertNotIn("39,999", body)
        finder = soup.select_one('article a[href^="/smart-finder"]')["href"]
        for parameter in ("budget=40000", "priorities=camera", "pta=approved"):
            self.assertIn(parameter, finder)
        for image in soup.select("article figure img"):
            with self.client.get(image["src"]) as image_response:
                self.assertEqual(image_response.status_code, 200)
        sitemap = self.client.get("/sitemap.xml").get_data(as_text=True)
        self.assertEqual(sitemap.count(path + "</loc>"), 1)
        product = self.client.get("/mobiles/itel-city-200s-d922a0df").get_data(as_text=True)
        self.assertNotIn("Itel City 200S", product)
        self.assertIn(path, product)
        self.assertIn(path, self.client.get("/").get_data(as_text=True))

    def test_reviews_are_in_picks_and_sitemap_but_not_buying_guides(self):
        index = self.client.get("/picks/reviews").get_data(as_text=True)
        guides = self.client.get("/guides").get_data(as_text=True)
        sitemap = self.client.get("/sitemap.xml").get_data(as_text=True)
        self.assertIn("/picks/reviews</loc>", sitemap)
        for review in REVIEWS:
            path = f'/picks/reviews/{review["slug"]}'
            with self.subTest(path=path):
                self.assertIn(path, index)
                self.assertIn(path, sitemap)
                self.assertNotIn(path, guides)
        legacy = self.client.get("/guides/redmi-13-camera-review-pakistan-under-50000")
        self.assertEqual(legacy.status_code, 301)
        self.assertTrue(legacy.location.endswith("/picks/reviews/redmi-13-camera-review-pakistan-under-50000"))
        self.assertNotIn("/guides/redmi-13-camera-review-pakistan-under-50000</loc>", sitemap)

    def test_urdu_branding_and_about_copy(self):
        about = self.client.get("/about").get_data(as_text=True)
        self.assertIn("خریدو، سوچ سمجھ کر", about)
        self.assertIn("Overpay karna mana hai.", about)
        finder = BeautifulSoup(self.client.get("/smart-finder").get_data(as_text=True), "html.parser")
        self.assertEqual(finder.select_one(".font-urdu").get_text(strip=True), "خریدو، سوچ سمجھ کر")
        self.assertIn("logo-transparent.png", str(finder))


class FreshnessFormattingTests(unittest.TestCase):
    def test_pkt_formatter_handles_naive_and_aware_timestamps(self):
        self.assertEqual(format_pkt_timestamp("2026-12-05 01:00:00"), "5 Dec 2026, 06:00 PKT")
        self.assertEqual(format_pkt_timestamp("2026-12-05T01:00:00+00:00"), "5 Dec 2026, 06:00 PKT")

    def test_checked_age_appears_below_each_offer_price(self):
        offer = {
            "retailer_name": "PriceOye",
            "price": 44999,
            "is_lowest": True,
            "last_checked": datetime.now(timezone.utc).isoformat(),
            "scraped_at": None,
            "pta_status": "approved",
            "warranty": "unknown",
            "condition": "unknown",
            "in_stock": True,
            "url": "https://priceoye.pk/",
        }
        with app.test_request_context("/"):
            html = render_template(
                "partials/price_table.html", offers=[offer], price_pta_status="approved"
            )
        self.assertEqual(html.count("Checked Just now"), 2)
        self.assertNotIn("Updated Just now", html)


if __name__ == "__main__":
    unittest.main()
