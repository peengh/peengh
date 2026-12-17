import unittest
from datetime import datetime, timezone

from bs4 import BeautifulSoup
from flask import render_template

from app import app, format_pkt_timestamp
from database import get_db
from smart_finder import BUDGET_OPTIONS


class HomepageContentTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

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
        self.assertIsNotNone(soup.select_one('footer a[href="/about"]'))
        self.assertIsNotNone(soup.select_one('footer a[href="/contact"]'))
        actions = soup.select("#picks .pick-actions > *")
        self.assertEqual([a.get_text(" ", strip=True) for a in actions],
                         ["Buying Guides", "Saved", "More filters →"])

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
        for focus in ("camera", "performance", "battery", "value"):
            for budget in budgets:
                with self.subTest(focus=focus, budget=budget):
                    response = self.client.get("/", query_string={"focus": focus, "budget": budget})
                    self.assertEqual(response.status_code, 200)

    def test_default_description_is_retailer_neutral(self):
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        description = soup.find("meta", attrs={"name": "description"})["content"]
        self.assertNotIn("TeleX", description)
        self.assertNotIn("Mega.pk", description)


class ComparisonAndSavedPhoneTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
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
        response = self.client.get("/guides/redmi-13-camera-review-pakistan-under-50000")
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

    def test_review_is_linked_from_guides_and_sitemap(self):
        path = "/guides/redmi-13-camera-review-pakistan-under-50000"
        self.assertIn(path, self.client.get("/guides").get_data(as_text=True))
        self.assertIn(path, self.client.get("/sitemap.xml").get_data(as_text=True))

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
