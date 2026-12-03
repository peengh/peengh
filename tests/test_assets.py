import os
import unittest

from app import app


class StaticAssetTests(unittest.TestCase):
    def test_stylesheet_url_changes_with_file_modification_time(self):
        with app.test_client() as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)

        version = int(os.path.getmtime(os.path.join(app.static_folder, "css", "peengh.css")))
        self.assertIn(f'/static/css/peengh.css?v={version}', html)


if __name__ == "__main__":
    unittest.main()
