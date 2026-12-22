import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import image_cache
from image_cache import cache_retailer_image, local_retailer_image


class RetailerImageCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = patch.object(image_cache, "IMAGE_DIRECTORY", Path(tmp.name))
        directory.start()
        self.addCleanup(directory.stop)
        self.url = "https://images.priceoye.pk/apple-iphone-17-pro-500x500.webp"

    def response(self, content_type="image/webp"):
        content = b"RIFF" + b"\0" * 4 + b"WEBP" + b"\0" * 1016
        return Mock(
            headers={"Content-Type": content_type}, content=content,
            raise_for_status=Mock(),
        )

    def test_download_is_validated_cached_and_reused(self):
        session = Mock()
        session.get.return_value = self.response()
        local = cache_retailer_image(self.url, "https://priceoye.pk/product", session)
        self.assertTrue(local.startswith("/static/images/retailers/"))
        self.assertTrue(local.endswith(".webp"))
        self.assertEqual(local_retailer_image(self.url), local)
        self.assertEqual(session.get.call_count, 1)
        self.assertEqual(cache_retailer_image(self.url, session=session), local)
        self.assertEqual(session.get.call_count, 1)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    def test_uncached_hotlinks_are_not_returned_to_templates(self):
        self.assertIsNone(local_retailer_image(self.url))
        other = "https://cdn.example.com/phone.webp"
        self.assertEqual(local_retailer_image(other), other)

    def test_non_image_response_is_rejected(self):
        session = Mock()
        session.get.return_value = self.response("text/html")
        with self.assertRaises(ValueError):
            cache_retailer_image(self.url, session=session)
        self.assertIsNone(local_retailer_image(self.url))


if __name__ == "__main__":
    unittest.main()
