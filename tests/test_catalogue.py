import unittest

from catalogue import model_generation, newest_first_sort_key


class CatalogueSortingTests(unittest.TestCase):
    def test_model_generation_ignores_ram_and_storage(self):
        self.assertEqual(model_generation("Apple iPhone 18 Pro 12GB 1TB", "Apple"), 18)
        self.assertEqual(model_generation("Realme GT Neo 7 12GB 256GB", "Realme"), 7)
        self.assertEqual(model_generation("Realme C100X 8GB 128GB", "Realme"), 100)
        self.assertIsNone(model_generation("Apple iPhone Duo 1TB", "Apple"))

    def test_newer_generations_appear_first(self):
        products = [
            {"title": "Apple iPhone 17 8GB 256GB", "brand": "Apple", "lowest_price": 300000},
            {"title": "Apple iPhone 18 12GB 128GB", "brand": "Apple", "lowest_price": 250000},
        ]
        products.sort(key=newest_first_sort_key)
        self.assertIn("iPhone 18", products[0]["title"])

    def test_price_breaks_generation_ties_and_is_the_fallback(self):
        products = [
            {"title": "Apple iPhone 18 128GB", "brand": "Apple", "lowest_price": 250000},
            {"title": "Apple iPhone 18 Pro 1TB", "brand": "Apple", "lowest_price": 500000},
            {"title": "Apple iPhone Duo 512GB", "brand": "Apple", "lowest_price": 700000},
        ]
        products.sort(key=newest_first_sort_key)
        self.assertIn("18 Pro", products[0]["title"])
        self.assertIn("Duo", products[-1]["title"])


if __name__ == "__main__":
    unittest.main()
