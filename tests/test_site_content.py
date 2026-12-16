import unittest
from datetime import datetime, timezone

from bs4 import BeautifulSoup
from flask import render_template

from app import app, format_pkt_timestamp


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
        picks = {link["href"] for link in soup.select(".home-ledger-phone")}
        gaps = {card["href"] for card in soup.select(".home-gap-card")}
        self.assertTrue(picks)
        self.assertTrue(gaps)
        self.assertTrue(picks.isdisjoint(gaps))

    def test_default_description_is_retailer_neutral(self):
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        description = soup.find("meta", attrs={"name": "description"})["content"]
        self.assertNotIn("TeleX", description)
        self.assertNotIn("Mega.pk", description)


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
