"""One-time import of the reviewed Dec 19 evidence, or recheck its URLs for fresh quotes."""

import argparse
import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from database import get_db, init_db
from integrity import AGE_HOURS
from live_variants import publish, refresh, schema
from matching import model_parts
from scrapers.variant_evidence import key
from variant_catalogue import register, registered

MANIFEST = Path(__file__).with_name("audited_comparisons.json")
DIGEST = "dd52bd0e2aa8e5fce540d08574315f28a9799ad3327422e976c73c0e6654458d"


def read_audit():
    data = MANIFEST.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != DIGEST:
        raise ValueError("Audit file changed. Import cancelled.")
    return json.loads(data)["comparisons"]


def apply(db, *, recheck=False, now=None):
    items = read_audit()
    schema(db)
    if recheck:
        with db:
            register(db, items)
        return refresh(db)
    now = now or datetime.now(timezone.utc)
    pages = defaultdict(list)
    for item in items:
        for q in item["offers"]:
            times = [q["checked"]]
            if q["store"] == "telex":
                proof = q["option_check"]
                if not proof["verified"] or (
                    proof["sku"],
                    proof["url"],
                    proof["display_price"],
                ) != (q["sku"], q["url"], q["price"]):
                    raise ValueError("TeleX selected option mismatch")
                times.extend([q["collection_checked"], proof["checked"]])
            if not all(
                -timedelta(minutes=5)
                <= now - datetime.fromisoformat(t)
                < timedelta(hours=AGE_HOURS)
                for t in times
            ):
                raise ValueError(
                    "Evidence outside freshness window. Use --refresh to check retailers."
                )
            q["brand"], q["model"] = model_parts(q["title"])[:2]
            if "/".join(map(str, key(q))) != item["key"]:
                raise ValueError("Wrong variant")
            q.update(
                reason="",
                page_checked=q["checked"],
                checked=min(times),
                processor=q["fields"].get("Chipset")
                or q["fields"].get("Processor", ""),
            )
            pages[q["store"], q["raw_url"]].append(q)
    with db:
        db.execute("BEGIN IMMEDIATE")
        for batch in pages.values():
            for q in batch:
                if db.execute(
                    """SELECT 1 FROM detail_pairs WHERE store=? AND variant=? AND julianday(checked)>julianday(?)""",
                    (
                        q["store"],
                        json.dumps((*key(q), "new", "approved")),
                        q["checked"],
                    ),
                ).fetchone():
                    raise ValueError("Refusing to replace newer checks")
                if db.execute(
                    """SELECT 1 FROM offers o JOIN retailers r ON r.id=o.retailer_id
                    WHERE r.slug=? AND o.url=? AND julianday(coalesce(last_checked,scraped_at))>julianday(?)""",
                    (q["store"], q["raw_url"], q["page_checked"]),
                ).fetchone():
                    raise ValueError("Newer source data exists. Use --refresh.")
        register(db, items)
        rows = registered(db)
        batch = {k: (qs, qs[0]["checked"]) for k, qs in pages.items()}
        return publish(db, rows, batch, expected=items)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Fetch current evidence instead of using the dated prices",
    )
    args = parser.parse_args()
    if (
        not os.environ.get("DATABASE_PATH")
        or not Path(os.environ["DATABASE_PATH"]).is_file()
    ):
        parser.error(
            "Set DATABASE_PATH to a working copy of the existing Peengh database"
        )
    read_audit()
    init_db()
    db = get_db()
    try:
        print("Verification result", apply(db, recheck=args.refresh))
    finally:
        db.close()
