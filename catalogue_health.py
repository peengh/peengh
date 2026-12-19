"""Read-only local report. Run python catalogue_health.py > health.json."""
import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from database import DATABASE
from integrity import AGE_HOURS,prepare,inspect_offer,clean,memory,specs
from matching import evidence


def report(c):
    c.row_factory=sqlite3.Row
    prepare(c)
    data={}
    for row in c.execute("""SELECT r.slug,MAX(datetime(COALESCE(o.last_checked,o.scraped_at))) last_check,
      COUNT(o.id) listings,COUNT(o.id)-COUNT(DISTINCT o.url) duplicate_urls,
      SUM(CASE WHEN o.in_stock AND o.price>0 THEN 1 ELSE 0 END) stocked,
      COUNT(e.id) eligible,COUNT(CASE WHEN o.pta_status='unknown' THEN 1 END) unknown_pta,
      COUNT(CASE WHEN o.price NOT BETWEEN 500 AND 5000000 THEN 1 END) invalid_price,
      COUNT(CASE WHEN julianday('now')-julianday(coalesce(o.last_checked,o.scraped_at))>? THEN 1 END) stale
      FROM retailers r LEFT JOIN offers o ON o.retailer_id=r.id LEFT JOIN eligible e ON e.id=o.id GROUP BY r.id""",(AGE_HOURS/24,)):
        data[row["slug"]]=dict(row)
    models=defaultdict(list)
    proposals=[]
    missing=defaultdict(int)
    for row in c.execute("SELECT * FROM products"):
        sp=specs(dict(row))
        for field in ("ram","storage","camera","battery","chipset","display"):
            missing[field]+=int(not sp.get(field))
        if clean(row["title"])!=row["title"]:
            proposals.append(dict(id=row["id"],action="review title",original=row["title"],candidate=clean(row["title"])))
    for row in c.execute("""SELECT o.*,p.title model,p.ram,p.storage,r.slug FROM offers o
        JOIN products p ON p.id=o.product_id JOIN retailers r ON r.id=o.retailer_id"""):
        result=inspect_offer(row["title"],row["model"],row["ram"],row["storage"],row["condition"],row["url"])
        key,level=evidence({"title":row["title"]})
        models[key[:2]].append((row["product_id"],row["id"],key,level))
        if result!="exact":
            proposals.append(dict(product=row["product_id"],offer=row["id"],action=result,confidence=level,
                                  title=row["title"],retailer=row["slug"]))
    for records in models.values():
        if len(set(r[0] for r in records))<2:
            continue
        for i,(pid,oid,key,level) in enumerate(records):
            for other,offer,k,confidence in records[:i]:
                if pid==other:
                    continue
                mismatch=any(a and b and a!=b for a,b in zip(key[2:5],k[2:5]))
                action="conflicting attributes" if mismatch else "review"
                if key==k and level==confidence=="high":
                    action="proposed match"
                proposals.append(dict(products=[pid,other],offers=[oid,offer],action=action))
    def number(sql):
        return c.execute(sql).fetchone()[0]
    counts={key:number(sql) for key,sql in {
        "models":"select count(distinct model_id) from products",
        "known_model_ram_storage_keys":"select count(*) from (select distinct model_id,ram,storage from products where ram!='' and storage!='')",
        "raw_offers":"select count(*) from offers",
        "active_retailers":"select count(distinct retailer_id) from eligible",
        "eligible_offers":"select count(*) from eligible",
        "active_products":"select count(distinct product_id) from eligible",
        "unlinked_products":"select count(*) from products p where not exists(select 1 from offers o where o.product_id=p.id)",
        "ambiguous_active_offers":"select count(*) from eligible where evidence='family'",
        "exact_offers":"select count(*) from eligible where evidence='exact'",
        "exact_two":"select count(distinct product_id) from summaries where exact and stores>=2 and pta_status in ('approved','non_pta')",
        "exact_three":"select count(distinct product_id) from summaries where exact and stores>=3 and pta_status in ('approved','non_pta')",
        "same_status_two":"select count(distinct product_id) from summaries where stores>=2 and pta_status in ('approved','non_pta')",
        "same_status_three":"select count(distinct product_id) from summaries where stores>=3 and pta_status in ('approved','non_pta')",
        "orphan_offers":"select count(*) from offers o left join products p on p.id=o.product_id where p.id is null"
    }.items()}
    runs=[]
    if number("select count(*) from sqlite_master where name='retailer_runs'"):
        runs=[dict(r) for r in c.execute("select * from retailer_runs order by id desc limit 90")]
    jumps=[dict(r) for r in c.execute("""WITH changes AS (SELECT product_id,retailer_id,pta_status,date,price,
       lag(price) over(partition by product_id,retailer_id,pta_status order by date) prior FROM price_history WHERE price>0)
       SELECT * FROM changes WHERE abs(price-prior)>prior*0.30 ORDER BY date DESC LIMIT 100""")]
    return dict(as_of_utc=c.execute("select datetime('now')").fetchone()[0],max_hours=AGE_HOURS,
                counts=counts,missing_fields=missing,retailers=data,recent_runs=runs,
                historical_anomalies_for_review=jumps,dry_run=proposals)


if __name__=="__main__":
    connection=sqlite3.connect(Path(DATABASE).resolve().as_uri()+"?mode=ro",uri=True)
    print(json.dumps(report(connection),indent=2))
    connection.close()
