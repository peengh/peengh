import unittest

from smart_finder import PRIORITY_OPTIONS, _parse_money, parse_preferences, rank_phones


class QueryArgs(dict):
    def getlist(self, key):
        value = self.get(key, [])
        return value if isinstance(value, list) else [value]


class SmartFinderParsingTests(unittest.TestCase):
    def test_pakistani_budget_formats(self):
        cases = {
            "Best camera phone under Rs 150,000": 150000,
            "Best phone under 150k": 150000,
            "Phone under 1.5 lakh": 150000,
            "Phone under 1.5 lac": 150000,
            "Budget 80 thousand rupees": 80000,
            "Best phone under 150000": 150000,
            "Budget is 150000": 150000,
            "Rs 80,000 camera phone, 256GB storage": 80000,
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(_parse_money(query), expected)

    def test_storage_and_ram_are_not_mistaken_for_budget(self):
        self.assertIsNone(_parse_money("Phone with 256GB storage"))
        self.assertIsNone(_parse_money("Under 8GB RAM"))
        self.assertIsNone(_parse_money("Under 256GB storage"))

    def test_non_pta_intent_is_specific(self):
        prefs = parse_preferences(QueryArgs(needs="Non-PTA phone under 150k"))
        self.assertEqual(prefs["pta"], "non_pta")
        self.assertEqual(prefs["budget_max"], 150000)

    def test_comparison_finder_link_preserves_budget_and_approved_filter(self):
        prefs = parse_preferences(QueryArgs(find="1", budget="50000", priorities="camera", use="everyday", pta="approved"))
        self.assertEqual(prefs["budget_max"], 50000)
        self.assertEqual(prefs["pta"], "approved")
        phone = dict(self.phone if hasattr(self, "phone") else {
            "id": 1, "model_id": 1, "title": "Demo phone", "slug": "demo", "brand": "Demo",
            "specs_json": "{}", "approved_price": 50001, "likely_approved_price": 40000,
            "non_pta_price": 30000, "unknown_price": 20000,
        })
        self.assertEqual(rank_phones([phone], prefs)["all"], [])

    def test_both_pta_categories_are_detected_before_non_pta_keyword(self):
        prefs = parse_preferences(QueryArgs(needs="Show both PTA and non-PTA"))
        self.assertEqual(prefs["pta"], "both")


class SmartFinderRankingTests(unittest.TestCase):
    def setUp(self):
        self.phone = {
            "id": 1,
            "model_id": 1,
            "title": "Demo Samsung phone",
            "slug": "demo-samsung-phone",
            "brand": "Samsung",
            "specs_json": (
                '{"ram":"8 GB","storage":"256 GB","camera":"50 MP",'
                '"battery":"5000 mAh","display":"AMOLED 120Hz",'
                '"chipset":"Snapdragon 7 Gen 3"}'
            ),
            "approved_price": 100000,
            "likely_approved_price": 95000,
            "non_pta_price": 80000,
            "unknown_price": 90000,
        }
        self.preferences = {
            "pta": "approved", "brand": "any", "budget_min": None,
            "budget_max": None, "storage": None, "priorities": [],
            "use": "everyday",
        }

    def test_non_pta_filter_does_not_return_approved_offer(self):
        prefs = dict(self.preferences, pta="non_pta")
        result = rank_phones([self.phone], prefs)
        self.assertEqual([p["pta_status"] for p in result["all"]], ["non_pta"])

    def test_both_mode_separates_all_four_statuses(self):
        prefs = dict(self.preferences, pta="both")
        result = rank_phones([self.phone], prefs)
        self.assertEqual(result["approved"][0]["pta_status"], "approved")
        self.assertEqual(result["likely_approved"][0]["pta_status"], "likely_approved")
        self.assertEqual(result["non_pta"][0]["pta_status"], "non_pta")
        self.assertEqual(result["unknown"][0]["pta_status"], "unknown")

    def test_no_priorities_is_a_balanced_ranking(self):
        specialist = dict(
            self.phone,
            id=2,
            model_id=2,
            title="Camera specialist",
            specs_json=(
                '{"ram":"12 GB","storage":"512 GB",'
                '"camera":"200 MP + 50 MP periscope + 50 MP ultra wide",'
                '"battery":"3000 mAh","display":"LCD 60Hz","chipset":"Unisoc"}'
            ),
        )
        default = rank_phones([self.phone, specialist], self.preferences)["all"]
        selected = rank_phones(
            [self.phone, specialist],
            dict(self.preferences, priorities=list(PRIORITY_OPTIONS)),
        )["all"]
        self.assertEqual([phone["id"] for phone in default], [1, 2])
        self.assertEqual(
            [phone["id"] for phone in default],
            [phone["id"] for phone in selected],
        )


if __name__ == "__main__":
    unittest.main()
