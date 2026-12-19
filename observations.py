"""Additive schema. Legacy observations have no stock proof and stay untouched."""
from datetime import datetime
from zoneinfo import ZoneInfo
from integrity import inspect_offer, AGE_HOURS
from retailer_claims import claim

PK = ZoneInfo("Asia/Karachi")


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS comparison_counts (
        product_id INTEGER PRIMARY KEY, views INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS verified_observations (
        product_id INTEGER NOT NULL, retailer_id INTEGER NOT NULL, offer_id INTEGER NOT NULL,
        pta_status TEXT NOT NULL, date TEXT NOT NULL, price INTEGER NOT NULL CHECK(price>0),
        ram TEXT NOT NULL, storage TEXT NOT NULL,
        PRIMARY KEY(product_id,pta_status,date,retailer_id,ram,storage))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS listing_evidence (
        offer_id INTEGER PRIMARY KEY, raw_title TEXT, raw_url TEXT, evidence_json TEXT, checked TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS retailer_runs (
        id INTEGER PRIMARY KEY, retailer TEXT, checked TEXT DEFAULT CURRENT_TIMESTAMP,
        discovered INTEGER, accepted INTEGER, rejected INTEGER, outcome TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_offers_active ON offers(product_id,pta_status,retailer_id,price) WHERE in_stock=1 AND price>0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_offers_source ON offers(retailer_id,url)")


def observe(conn, offer_id):
    row=conn.execute("""SELECT o.*,p.title AS model,p.ram,p.storage
        ,r.slug AS store,CASE WHEN json_valid(l.evidence_json) THEN json_extract(l.evidence_json,'$.pta_status') END AS declared
        FROM offers o JOIN products p ON p.id=o.product_id JOIN retailers r ON o.retailer_id=r.id
        LEFT JOIN listing_evidence l ON l.offer_id=o.id AND l.raw_url=o.url AND l.raw_title=o.title
            AND datetime(l.checked)=datetime(o.last_checked)
        WHERE o.id=? AND r.is_active=1 AND typeof(o.price)='integer'
        AND julianday('now')-julianday(coalesce(o.last_checked,o.scraped_at)) BETWEEN -0.0035 AND ?/24.0""",
        (offer_id,AGE_HOURS)).fetchone()
    if not row or not row["in_stock"] or not 500<=row["price"]<=5000000:
        return
    if inspect_offer(row["title"],row["model"],row["ram"],row["storage"],row["condition"],row["url"])!="exact":
        return
    status=claim(row["title"],row["store"],row["url"],row["declared"])[0]
    if row["pta_status"]=="non_pta":
        status="non_pta"
    # Estimates can change without a new observation. Never backfill those as approvals.
    if status not in {"approved","non_pta"}:
        return
    observed=datetime.fromisoformat(row["last_checked"] or row["scraped_at"])
    if observed.tzinfo is None:
        observed=observed.replace(tzinfo=ZoneInfo("UTC"))
    conn.execute("""INSERT INTO verified_observations
        (product_id,retailer_id,offer_id,pta_status,date,price,ram,storage) VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT DO UPDATE SET price=excluded.price,offer_id=excluded.offer_id
        WHERE excluded.price<verified_observations.price""",
        (row["product_id"],row["retailer_id"],offer_id,status,
         observed.astimezone(PK).date().isoformat(),row["price"],row["ram"],row["storage"]))
