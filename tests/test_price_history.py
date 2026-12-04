import unittest

from app import build_price_history_context


class PriceHistoryContextTests(unittest.TestCase):
    def test_empty_history_does_not_create_chart(self):
        context = build_price_history_context([], 100000)
        self.assertFalse(context["has_chart"])
        self.assertEqual(context["records"], 0)

    def test_single_record_is_labelled_without_fake_trend(self):
        context = build_price_history_context([{"date": "2026-12-03", "price": 100000}], 100000)
        self.assertFalse(context["has_chart"])
        self.assertEqual(context["coverage_label"], "Daily price history")
        self.assertEqual(context["date_label"], "03 Dec 2026")
        self.assertEqual(context["trend"], "at")

    def test_chart_uses_only_supplied_records(self):
        context = build_price_history_context([
            {"date": "2026-12-01", "price": 100000},
            {"date": "2026-12-03", "price": 90000},
        ], 95000)
        self.assertTrue(context["has_chart"])
        self.assertEqual(context["records"], 2)
        self.assertEqual(context["average"], 95000)
        self.assertEqual(context["lowest"], 90000)
        self.assertEqual(context["highest"], 100000)
        self.assertEqual(context["coverage_label"], "Daily price history")

    def test_flat_history_does_not_show_a_fake_chart(self):
        context = build_price_history_context([
            {"date": "2026-12-01", "price": 100000},
            {"date": "2026-12-02", "price": 100000},
        ], 100000)
        self.assertFalse(context["has_chart"])
        self.assertEqual(context["records"], 2)


if __name__ == "__main__":
    unittest.main()
