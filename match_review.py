"""Retailer matching audit and non-destructive, offline repair.

python match_review.py                       # read-only, JSON to stdout
python match_review.py --output checked.db   # create a new reviewed SQLite copy
Never writes to the input DB. Do not replace a DB while its writers are active.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3
from urllib.parse import unquote

from catalogue import canonical_product_title, standard_model_name
from database import DATABASE, slugify
from integrity import AGE_HOURS, inspect_offer, memory, prepare
from matching import evidence, family_coverage, family_key, grouping_key
from pricing import refresh_product_price_summary


def review(conn):
    conn.row_factory=sqlite3.Row
    candidates=defaultdict(list)
    unresolved=[]
    rows=conn.execute("""SELECT o.id,o.product_id,o.title,o.url,o.retailer_id,o.condition,
        r.slug store,p.title target,p.ram target_ram,p.storage target_storage,
        p.brand,p.model_id,p.device_category FROM offers o JOIN products p ON p.id=o.product_id
        JOIN retailers r ON r.id=o.retailer_id
        WHERE o.in_stock=1 AND r.is_active=1 AND typeof(o.price)='integer'
        AND o.price BETWEEN 500 AND 5000000 AND
        julianday('now')-julianday(coalesce(o.last_checked,o.scraped_at)) BETWEEN -0.0035 AND ?/24.0
        ORDER BY o.id""",(AGE_HOURS,))
    for row in rows:
        r=dict(row)
        reason=inspect_offer(r["title"],r["target"],r["target_ram"],r["target_storage"],r["condition"],r["url"])
        if reason!="conflict":
            continue
        key,confidence=evidence(r)
        ram,storage=key[2:4]
        # Confirm memory twice, in the source text and the retailer's own URL.
        # Only rehome two independent retailers agreeing on the same new variant.
        if (confidence=="low" or not ram or not storage or not r["model_id"]
                or not family_key(r["target"]) or family_key(r["target"])!=family_key(r["title"])
                or memory(unquote(r["url"]))!=(ram,storage)
                or r["condition"] not in ("new","unknown",None,"")
                or (ram,storage)==memory(f'{r["target_ram"]} {r["target_storage"]}')
                or inspect_offer(r["title"],r["target"],f"{ram}GB",f"{storage}GB",
                                 r["condition"],r["url"]) not in {"family","exact"}):
            unresolved.append(r["id"])
            continue
        candidates[(r["model_id"],grouping_key(r),ram,storage)].append(r)
    fixes=[]
    for (model,key,ram,storage),items in candidates.items():
        first=items[0]
        ids=[r["id"] for r in items]
        name=canonical_product_title(standard_model_name(first["target"],first["brand"]),f"{ram}GB",f"{storage}GB")
        slug=slugify(name)
        # A pre-existing variant, ambiguous edition or colliding slug needs review.
        exists=conn.execute("""SELECT 1 FROM products WHERE match_key=? OR slug=? OR
             (model_id=? AND ram=? AND storage=?)""",(key,slug,model,f"{ram}GB",f"{storage}GB")).fetchone()
        if (exists or len({r["retailer_id"] for r in items})<2
                or len({r["product_id"] for r in items})!=1
                or len({r["retailer_id"] for r in items})!=len(items)
                or family_key(name)!=family_key(first["title"])):
            unresolved.extend(ids)
            continue
        fixes.append(dict(title=name,brand=first["brand"],model=model,slug=slug,key=key,
                          ram=f"{ram}GB",storage=f"{storage}GB",category=first["device_category"],
                          old_id=first["product_id"],offer_ids=ids,stores=[r["store"] for r in items]))
    return {"corroborated_splits":fixes,"hold_for_review":sorted(unresolved)}


def repair_copy(conn):
    """Use only inside the new output snapshot. All changes are atomic."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan=review(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS offer_match_log (
            offer_id INTEGER, old_product_id INTEGER, new_product_id INTEGER,
            evidence TEXT, changed_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(offer_id,old_product_id,new_product_id))""")
        for fix in plan["corroborated_splits"]:
            dest=conn.execute("""INSERT INTO products(title,brand,slug,match_key,model_id,device_category,ram,storage)
                VALUES(:title,:brand,:slug,:key,:model,:category,:ram,:storage)""",fix).lastrowid
            for oid in fix["offer_ids"]:
                changed=conn.execute("UPDATE offers SET product_id=? WHERE id=? AND product_id=?",
                                     (dest,oid,fix["old_id"])).rowcount
                if changed!=1:
                    raise RuntimeError("Source changed during reconciliation")
                conn.execute("INSERT INTO offer_match_log(offer_id,old_product_id,new_product_id,evidence) VALUES(?,?,?,?)",
                             (oid,fix["old_id"],dest,json.dumps(fix,sort_keys=True)))
            for product_id in (dest,fix["old_id"]):
                refresh_product_price_summary(conn,product_id,infer=False)
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Foreign key validation failed")
        conn.commit()
        return plan
    except BaseException:
        conn.rollback()
        raise


def coverage(conn):
    conn.row_factory=sqlite3.Row
    prepare(conn)
    def distinct(group):
        return len({r["retailer_id"] for r in group})
    by_product=defaultdict(list)
    for row in conn.execute("""SELECT e.*,p.slug,p.title product,r.slug store
              FROM eligible e JOIN products p ON p.id=e.product_id
              JOIN retailers r ON r.id=e.retailer_id ORDER BY e.id"""):
        by_product[row["product_id"]].append(dict(row))
    groups=list(by_product.values())
    families=list(family_coverage(conn).values())
    def approved(rows):
        return [r for r in rows if r["pta_status"]=="approved"]
    def stores(rows):
        return sorted(set(r["store"] for r in rows))
    def eligible_for(n):
        return [dict(id=g[0]["product_id"],product=g[0]["product"],slug=g[0]["slug"],
                     stores=stores(approved(g)),lowest=min(r["price"] for r in approved(g)))
                for g in groups if distinct(approved(g))>=n]
    def eligible_models(minimum):
        return conn.execute("""SELECT COUNT(DISTINCT COALESCE(p.model_id,-p.id))
            FROM summaries s JOIN products p ON s.product_id=p.id
            WHERE s.pta_status='approved' AND s.stores>=? AND p.device_category='smartphones'""",
            (minimum,)).fetchone()[0]
    return dict(approved_smartphone_models_at_two=eligible_models(2),
        approved_smartphone_models_at_three=eligible_models(3),as_of_utc=conn.execute("SELECT datetime('now')").fetchone()[0],fresh_hours=AGE_HOURS,
        priced_product_ids=len(groups),eligible_offers=sum(map(len,groups)),
        active_stores=len({r["retailer_id"] for g in groups for r in g}),
        single_store_by_retailer=Counter(g[0]["store"] for g in groups if distinct(g)==1),
        by_distinct_store_count=Counter(distinct(g) for g in groups),
        approved_count_in_three_plus=Counter(distinct(approved(g)) for g in groups if distinct(g)>=3),
        approved_store_count=Counter(distinct(approved(g)) for g in groups),
        by_pta=Counter(r["pta_status"] for g in groups for r in g),
        model_groups=len(families),model_groups_three_plus=sum(distinct(g)>=3 for g in families),
        models_split_across_ids=sum(len({r["product_id"] for r in g})>1 and distinct(g)>1 for g in families),
        exact_two=sum(distinct([r for r in approved(g) if r["evidence"]=="exact"])>=2 for g in groups),
        exact_three=sum(distinct([r for r in approved(g) if r["evidence"]=="exact"])>=3 for g in groups),
        two_store_candidates=eligible_for(2),three_store_candidates=eligible_for(3),
        retailer_breakdown={store:dict(Counter(r["pta_status"] for g in groups for r in g if r["store"]==store))
                            for store in sorted({r["store"] for g in groups for r in g})},
        three_plus=[dict(id=g[0]["product_id"],product=g[0]["product"],
                         retailers={s:stores([r for r in g if r["pta_status"]==s])
                                    for s in sorted({r["pta_status"] for r in g})})
                    for g in groups if distinct(g)>=3])


def run(source,output=None):
    source=Path(source).resolve(strict=True)
    db=sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)
    try:
        result={"plan":review(db),"before":coverage(db)}
        if output:
            output=Path(output)
            # Exclusive creation prevents overwriting either input or a previous report.
            output.open("xb").close()
            copy=sqlite3.connect(output)
            try:
                db.backup(copy)
                copy.execute("PRAGMA foreign_keys=ON")
                result["applied"]=repair_copy(copy)
                result["after"]=coverage(copy)
                if copy.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                    raise ValueError("Integrity check failed")
            except BaseException:
                copy.close()
                output.unlink(missing_ok=True)
                raise
            finally:
                copy.close()
        return result
    finally:
        db.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",default=DATABASE)
    parser.add_argument("--output",help="New, non-existent path for the reconciled SQLite copy")
    args=parser.parse_args()
    print(json.dumps(run(args.database,args.output),indent=2))
