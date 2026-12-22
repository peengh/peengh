import json
import os
import unittest

from bs4 import BeautifulSoup

from app import app
from image_cache import is_retailer_hotlink


class StaticAssetTests(unittest.TestCase):
    def test_stylesheet_url_changes_with_file_modification_time(self):
        with app.test_client() as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)

        version = int(os.path.getmtime(os.path.join(app.static_folder, "css", "peengh.css")))
        self.assertIn(f'/static/css/peengh.css?v={version}', html)

    def test_product_images_do_not_use_zong_or_priceoye_hotlinks(self):
        with app.test_client() as client:
            paths = ["/", "/mobiles"]
            for path in paths:
                soup = BeautifulSoup(client.get(path).get_data(as_text=True), "html.parser")
                for image in soup.select("img"):
                    sources = [image.get("src", ""), *json.loads(image.get("data-fallbacks", "[]"))]
                    self.assertFalse(any(is_retailer_hotlink(source) for source in sources), (path, sources))


if __name__ == "__main__":
    unittest.main()
