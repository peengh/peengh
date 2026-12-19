"""Match current product options across sellers while preserving raw listings."""

import json
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import urldefrag

import requests

from integrity import AGE_HOURS, BLOCK, memory
from matching import evidence, family_key, model_parts
from scrapers.detail_quotes import allowed
from scrapers.variant_evidence import (
    COLLECTION,
    collection,
    hardware_check,
    key,
    read_quotes,
    selected,
)
from variant_catalogue import registered, resolve


def schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS detail_sources(
      id INTEGER PRIMARY KEY, store TEXT, url TEXT, title TEXT, model TEXT, UNIQUE(store,url));
    CREATE TABLE IF NOT EXISTS variant_links(
      variant TEXT PRIMARY KEY,product_id INTEGER UNIQUE REFERENCES products(id),chip TEXT);
    CREATE TABLE IF NOT EXISTS detail_pairs(
      product_id INTEGER, retailer_id INTEGER, offer_id INTEGER, origin INTEGER, store TEXT,
      raw_title TEXT, raw_url TEXT, raw_checked TEXT, raw_price INTEGER, raw_status TEXT,
      target TEXT, ram TEXT, storage TEXT, variant TEXT, price INTEGER, url TEXT,
      selection TEXT, proof TEXT, checked TEXT, PRIMARY KEY(product_id,retailer_id));
    CREATE TABLE IF NOT EXISTS detail_history(
      product_id INTEGER, retailer_id INTEGER, offer_id INTEGER, pta_status TEXT, date TEXT,
      price INTEGER, ram TEXT, storage TEXT, variant TEXT,
      PRIMARY KEY(product_id,retailer_id,date,variant));
    CREATE TABLE IF NOT EXISTS unavailable_details(
      offer_id INTEGER PRIMARY KEY, raw_url TEXT, raw_checked TEXT, raw_title TEXT, checked TEXT);
    """)


def sources(db):
    return [
        dict(r)
        for r in db.execute(
            """SELECT o.id,o.product_id,o.retailer_id,r.slug store,
            o.title,o.url,o.price,o.pta_status,coalesce(o.last_checked,o.scraped_at) stamp
            ,p.ram,p.storage FROM offers o JOIN retailers r ON r.id=o.retailer_id
            JOIN products p ON p.id=o.product_id
            WHERE o.in_stock=1 AND r.is_active=1 AND o.price BETWEEN 500 AND 5000000
            AND coalesce(o.condition,'unknown') IN ('','unknown','new')
            AND julianday('now')-julianday(coalesce(o.last_checked,o.scraped_at)) BETWEEN -0.0035 AND ?/24.0
            ORDER BY o.id""",
            (AGE_HOURS,),
        )
        if allowed(r["store"], r["url"]) and not BLOCK.search(r["title"])
    ]


def candidates(rows, limit):
    groups = defaultdict(list)
    for r in rows:
        family = family_key(r["title"])
        if family:
            groups[family].append(r)

    def priority(group):
        stores = {r["store"] for r in group}
        return (not {"mega", "priceoye"} <= stores, -len(stores), group[0]["id"])

    seen = set()
    for group in sorted(groups.values(), key=priority):
        if len({r["store"] for r in group}) < 2:
            continue
        for r in sorted(group, key=lambda x: x["store"] not in {"mega", "priceoye"}):
            key = r["store"], urldefrag(r["url"])[0]
            if key in seen:
                continue
            if limit is not None and len(seen) >= limit:
                return
            seen.add(key)
            yield key


def compatible(title, q):
    brand, model, modes = model_parts(title)
    ram, storage = memory(title)
    return (
        (brand, model) == (q["brand"], q["model"])
        and not set(modes) - {q["network"], q["sim"]}
        and ram in (None, q["ram"])
        and storage in (None, q["storage"])
        and evidence({"title": title})[1] != "low"
    )


def compatible_memory(row, q):
    # A generic category price must never land on a different capacity.
    if (q["brand"], q["model"]) != model_parts(row["title"])[:2]:
        return False
    for a, b in (
        memory(row["title"]),
        memory((row["ram"] or "") + " " + (row["storage"] or "")),
    ):
        if (a and q["ram"] and a != q["ram"]) or (
            b and q["storage"] and b != q["storage"]
        ):
            return False
    return True


def assemble(db, rows, pages, scope=None):
    groups = defaultdict(dict)
    unavailable = []
    hardware_check([q for quotes, _ in pages.values() for q in quotes])
    for r in rows:
        k = r["store"], urldefrag(r["url"])[0]
        if k not in pages:
            continue
        quotes, stamp = pages[k]
        if (
            r["id"] > 0
            and r["store"] in {"priceoye", "mega"}
            and not any(compatible_memory(r, q) for q in quotes)
        ):
            unavailable.append((r["id"], r["url"], r["stamp"], r["title"], stamp))
        for q in quotes:
            if (
                q["reason"]
                or not q["new"]
                or q["pta"] != "approved"
                or not q["sku"]
                or not q["ram"]
                or not q["storage"]
                or q["network"] not in ("4g", "5g")
                or q["sim"] not in ("dualsim", "singlesim")
                or r["pta_status"] == "non_pta"
                or r["store"] != q["store"]
                or not compatible(r["title"], q)
                or not allowed(q["store"], q["url"])
                or not compatible(q["title"], q)
                or (
                    q["store"] == "telex"
                    and not q.get("option_check", {}).get("verified")
                )
            ):
                continue
            variant = json.dumps((*key(q), "new", "approved"))
            group = groups[variant]
            prior = group.get(r["store"])
            if prior is None or (q["price"], q["sku"]) < (
                prior[0]["price"],
                prior[0]["sku"],
            ):
                group[r["store"]] = (q, r, q.get("checked", stamp))
    pairs = []
    # No order-dependent choice if two network or SIM editions compete for one family record.
    editions = Counter(
        tuple(json.loads(k)[:4]) for k, g in groups.items() if len(g) >= 2
    )
    for variant, group in sorted(groups.items()):
        if len(group) < 2 or editions[tuple(json.loads(variant)[:4])] > 1:
            continue
        p = resolve(db, variant, group, scope)
        if not p:
            continue
        pid = p["id"]
        for q, r, stamp in group.values():
            label = (
                f"{q['ram']}GB RAM / {q['storage']}GB · {q['network'].upper()} · "
                + ("Dual SIM" if q["sim"] == "dualsim" else "Single SIM")
            )
            if q["option"]:
                label = "Select " + label + " · " + q["option"]
            pairs.append(
                (
                    pid,
                    r["retailer_id"],
                    r["id"],
                    r["product_id"],
                    r["store"],
                    r["title"],
                    r["url"],
                    r["stamp"],
                    r["price"],
                    r["pta_status"],
                    p["title"],
                    p["ram"],
                    p["storage"],
                    variant,
                    q["price"],
                    q["url"],
                    label,
                    json.dumps(q),
                    stamp,
                )
            )
    return pairs, unavailable


def publish(db, rows, pages, *, product_id=None, expected=None):
    """Atomic replacement, never refresh the timestamp of missing sources."""
    with db:
        pairs, unavailable = assemble(db, rows, pages, product_id)
        if expected is not None:
            wanted = {
                (i["key"], o["store"], o["price"], o["url"], o["sku"])
                for i in expected
                for o in i["offers"]
            }
            actual = {
                (
                    "/".join(map(str, json.loads(p[13])[:6])),
                    p[4],
                    p[14],
                    p[15],
                    json.loads(p[17])["sku"],
                )
                for p in pairs
            }
            if actual != wanted:
                raise ValueError(
                    f"Incomplete or ambiguous catalogue mapping: {wanted - actual}"
                )
        if expected is not None:
            db.executemany(
                "DELETE FROM detail_pairs WHERE product_id=?",
                [(pid,) for pid in {p[0] for p in pairs}],
            )
        elif product_id is None:
            db.execute("DELETE FROM detail_pairs")
            db.execute("DELETE FROM unavailable_details")
        else:
            pairs = [p for p in pairs if p[0] == product_id]
            db.execute("DELETE FROM detail_pairs WHERE product_id=?", (product_id,))
            db.executemany(
                "DELETE FROM unavailable_details WHERE offer_id=?",
                [(r["id"],) for r in rows],
            )
        db.executemany(
            "INSERT OR REPLACE INTO unavailable_details VALUES (?,?,?,?,?)", unavailable
        )
        db.executemany(
            "INSERT INTO detail_pairs VALUES (" + ",".join(["?"] * 19) + ")", pairs
        )
        db.execute(
            """INSERT INTO detail_history
            SELECT product_id,retailer_id,offer_id,'approved',date(checked,'+5 hours'),price,ram,storage,variant
            FROM detail_pairs WHERE julianday('now')-julianday(checked) BETWEEN -0.0035 AND ?/24.0
            AND (? IS NULL OR product_id=?)
            ON CONFLICT DO UPDATE SET price=excluded.price,offer_id=excluded.offer_id
            WHERE excluded.price<detail_history.price""",
            (AGE_HOURS, product_id, product_id),
        )
    return len({p[0] for p in pairs})


def refresh(db, limit=None, fetch=None, *, product_id=None, registered_only=False):
    schema(db)
    fetch = fetch or requests.get
    rows = registered(db)
    known = {(r["store"], r["url"]) for r in rows}
    if not registered_only:
        rows.extend(r for r in sources(db) if (r["store"], r["url"]) not in known)
    if product_id is not None:
        ids = {
            r[0]
            for r in db.execute(
                "SELECT offer_id FROM detail_pairs WHERE product_id=?", (product_id,)
            )
        }
        rows = [r for r in rows if r["id"] in ids]
    pages = {}
    blocked = set()
    errors = Counter()
    last = {}

    def get(store, url):
        if store in blocked or not allowed(store, url):
            raise ValueError("unavailable host")
        delay = last.get(store, 0) + 2 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        try:
            resp = fetch(
                url,
                timeout=(5, 16),
                allow_redirects=False,
                headers={
                    "User-Agent": "Peengh/1.0 (+https://www.peengh.com; price comparison)"
                },
            )
            if resp.status_code in (403, 429):
                blocked.add(store)
            if resp.status_code != 200 or resp.url != url:
                raise ValueError("unexpected response")
            return resp.content, datetime.now(timezone.utc).isoformat()
        except requests.RequestException:
            blocked.add(store)
            raise
        finally:
            last[store] = time.monotonic()

    failures = (
        requests.RequestException,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
    )
    targets = list(candidates(rows, limit))
    approved = {}
    stamps = {}
    if any(s == "telex" for s, u in targets):
        url = COLLECTION
        while url and url not in stamps:
            try:
                body, stamps[url] = get("telex", url)
                members, url = collection(body, url)
                approved.update(members)
            except failures as exc:
                errors["collection " + type(exc).__name__] += 1
                break
    for store, url in targets:
        if store in blocked:
            continue
        try:
            body, stamp = get(store, url)
            quotes = read_quotes(store, url, body, approved)
            for q in quotes:
                q["page_checked"] = stamp
            pages[store, url] = (quotes, stamp)
        except failures as exc:
            errors[store + " " + type(exc).__name__] += 1
    quotes = [q for batch, _ in pages.values() for q in batch]
    hardware_check(quotes)
    others = {key(q) for q in quotes if not q["reason"] and q["store"] != "telex"}
    seen = set()
    for q in sorted(quotes, key=lambda q: (q["price"], q["sku"])):
        if (
            q["store"] != "telex"
            or q["reason"]
            or key(q) not in others
            or key(q) in seen
        ):
            continue
        seen.add(key(q))
        try:
            body, when = get("telex", q["url"])
            if not selected(q, body):
                raise ValueError("unverified selection")
            q["option_check"] = dict(
                verified=True,
                sku=q["sku"],
                url=q["url"],
                display_price=q["price"],
                checked=when,
            )
            q["collection_checked"] = stamps[q["source"]]
            q["checked"] = min(q["collection_checked"], q["page_checked"], when)
        except failures as exc:
            errors["selection " + type(exc).__name__] += 1
    return dict(
        pages=len(pages),
        comparisons=publish(db, rows, pages, product_id=product_id),
        errors=dict(errors),
    )


def project(db, scoped):
    """One coherent cohort per approved comparison. An expired leg invalidates the pair."""
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='detail_pairs'"
    ).fetchone()
    if not exists:
        return False
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='detail_sources'"
    ).fetchone():
        db.execute("CREATE TEMP TABLE detail_sources(id,store,url,title)")
    scope = "AND d.product_id IN (SELECT id FROM scope)" if scoped else ""
    db.executescript(f"""
        DELETE FROM eligible WHERE id IN (
          SELECT u.offer_id FROM unavailable_details u JOIN main.offers o ON o.id=u.offer_id
          WHERE u.raw_url=o.url AND u.raw_title=o.title AND u.raw_checked=coalesce(o.last_checked,o.scraped_at)
          AND julianday('now')-julianday(u.checked) BETWEEN -0.0035 AND {AGE_HOURS}/24.0);
        CREATE TEMP TABLE confirmed AS
        WITH valid AS (
          SELECT d.* FROM detail_pairs d LEFT JOIN main.offers o ON d.offer_id=o.id
          JOIN retailers r ON r.id=d.retailer_id JOIN main.products p ON p.id=d.product_id
          WHERE r.is_active=1 AND r.slug=d.store AND (
          (d.offer_id<0 AND EXISTS (SELECT 1 FROM detail_sources s WHERE s.id=-d.offer_id
             AND s.url=d.raw_url AND s.title=d.raw_title AND s.store=d.store)
             AND NOT EXISTS (SELECT 1 FROM main.offers x WHERE x.url=d.raw_url AND x.retailer_id=r.id
             AND julianday(coalesce(x.last_checked,x.scraped_at))>julianday(d.checked)
             AND (x.in_stock=0 OR x.pta_status='non_pta' OR x.condition NOT IN ('unknown','','new'))))
          OR (o.retailer_id=r.id AND o.product_id=d.origin
          AND o.in_stock=1 AND o.title=d.raw_title AND o.url=d.raw_url AND o.price=d.raw_price
          AND o.pta_status IS d.raw_status AND coalesce(o.condition,'unknown') IN ('','unknown','new')
          AND coalesce(o.last_checked,o.scraped_at)=d.raw_checked))
          AND p.title=d.target AND p.ram=d.ram AND p.storage=d.storage
          AND julianday('now')-julianday(d.checked) BETWEEN -0.0035 AND {AGE_HOURS}/24.0
          {scope})
        SELECT * FROM valid WHERE product_id IN (
          SELECT product_id FROM valid GROUP BY product_id HAVING count(DISTINCT store)>=2 AND count(DISTINCT variant)=1);
        DELETE FROM eligible WHERE (pta_status='approved' AND product_id IN (SELECT product_id FROM confirmed))
          OR EXISTS (SELECT 1 FROM confirmed c WHERE c.product_id=eligible.product_id AND c.retailer_id=eligible.retailer_id);
        INSERT INTO eligible(id,product_id,retailer_id,title,price,url,in_stock,scraped_at,last_checked,
                            warranty,condition,evidence,pta_status,selection)
        SELECT offer_id,product_id,retailer_id,target,price,url,1,checked,checked,'unknown','new',
               'exact','approved',selection FROM confirmed;
    """)
    return True
