import hashlib
from pathlib import Path
from urllib.parse import urlsplit

import requests

IMAGE_DIRECTORY = Path(__file__).resolve().parent / "static" / "images" / "retailers"
RETAILER_HOSTS = {
    "images.priceoye.pk", "priceoye.pk", "www.priceoye.pk",
    "zong.com.pk", "www.zong.com.pk",
}
EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png",
    "image/webp": ".webp", "image/avif": ".avif",
}


def is_retailer_hotlink(image_url):
    try:
        return urlsplit(str(image_url or "")).hostname in RETAILER_HOSTS
    except ValueError:
        return False


def _filename_stem(image_url):
    return hashlib.sha256(image_url.encode("utf-8")).hexdigest()[:32]


def local_retailer_image(image_url):
    if not is_retailer_hotlink(image_url):
        return image_url
    for extension in set(EXTENSIONS.values()):
        path = IMAGE_DIRECTORY / f"{_filename_stem(image_url)}{extension}"
        if path.is_file():
            return f"/static/images/retailers/{path.name}"
    return None


def cache_retailer_image(image_url, source_url="", session=None):
    cached = local_retailer_image(image_url)
    if cached:
        return cached
    parts = urlsplit(image_url)
    if parts.scheme != "https" or parts.hostname not in RETAILER_HOSTS:
        raise ValueError("Unsupported retailer image URL")
    response = (session or requests).get(
        image_url,
        headers={
            "Referer": source_url or "https://www.peengh.com/",
            "User-Agent": "Peengh/1.0 (+https://www.peengh.com; image cache)",
        },
        timeout=(10, 40),
        allow_redirects=False,
    )
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
    if content_type not in EXTENSIONS:
        raise ValueError(f"Unsupported retailer image type: {content_type or 'unknown'}")
    content = response.content
    if not 1024 <= len(content) <= 8_000_000:
        raise ValueError(f"Retailer image has invalid size: {len(content)} bytes")
    valid_magic = (
        content_type == "image/jpeg" and content.startswith(b"\xff\xd8\xff")
        or content_type == "image/png" and content.startswith(b"\x89PNG\r\n\x1a\n")
        or content_type == "image/webp" and content.startswith(b"RIFF") and content[8:12] == b"WEBP"
        or content_type == "image/avif" and content[4:8] == b"ftyp" and content[8:12] in {b"avif", b"avis"}
    )
    if not valid_magic:
        raise ValueError("Retailer image content does not match its declared type")
    IMAGE_DIRECTORY.mkdir(parents=True, exist_ok=True)
    path = IMAGE_DIRECTORY / f"{_filename_stem(image_url)}{EXTENSIONS[content_type]}"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(content)
    temporary.replace(path)
    return f"/static/images/retailers/{path.name}"
