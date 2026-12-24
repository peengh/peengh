"""Shared catalogue evidence. A model specification is not a retailer price promise."""
from functools import lru_cache
import json
import os
import re
from urllib.parse import urlsplit

from retailer_claims import claim

AGE_HOURS = max(1, int(os.environ.get("PEENGH_FRESH_HOURS", "48")))
BLOCK = re.compile(r"\b(?:dummy|replica|refurbished|pre[- ]?owned|used|open box|renewed|bundle|deposit|down payment|per month|monthly|instal+ments?|buy now pay later|exchange only|on contract|lease only|case for|cover for|screen protector|tempered glass|earbuds?|earphones?|power bank|charger only|hub|iphone duo)\b|/\s*month", re.I)
PROMO = re.compile(r"\b(?:with\s+)?(?:(?:one|two|[12])\s+years?(?:\s+(?:official|brand))?(?:\s+warranty)?|(?:official|brand|local)\s+warranty|warranty|homecart|at 0 ?%? markup|free (?:shipping|delivery)|PTA approved|non[- ]?pta|\d+% off|cashback)\b",re.I)
CAP = re.compile(r"(?<!\d)(\d{1,4})\s*(GB|TB)\b", re.I)


@lru_cache(maxsize=8192)
def clean(title):
    title = re.sub(r"(\d)(Pro|Ultra|Plus|Max)\b",r"\1 \2",title or "",flags=re.I)
    title=re.sub(r"\b(?:official\s+)?pta\s+aproved\b|\baproved\b|\b(?:[12]|one|two)\s*years?\b(?:\s+(?:official|brand))?\s*(?:warranty\b)?|\b(?:at\s+)?0\s*%?\s*markup\b(?:\s+on)?(?:\s+upto\s+\d+\s+months?)?", " ",title,flags=re.I)
    title=re.sub(r"\bon\s*(?=(?:\d+\s*GB\s*)*$)"," ",title,flags=re.I)
    title = " ".join(PROMO.sub(" ",re.sub("promax","Pro Max",title,flags=re.I)).split()).strip(" -|,")
    if title.lower().startswith("itel "):
        title = re.sub(r"(?<=\d)S\b", "s", title)
        title = re.sub(r"\b(A(?:50|100))c\b", r"\1C", title)
    return title


def capacities(value):
    return [int(n)*(1024 if unit.lower()=="tb" else 1) for n,unit in CAP.findall(str(value or ""))]


def memory(text):
    text = str(text or "")
    text = re.sub(r"\b([1-9]|1[0-9]|2[0-4])\s*(?:gb)?\s*\+\s*(32|64|128|256|512|1024|2048)\s*gb\b",r"\1GB \2GB",text,flags=re.I)
    text = re.sub(r"\b(32|64|128|256|512|1024|2048)\s*gb\s*\+\s*([1-9]|1[0-9]|2[0-4])\s*gb\b",r"\1GB \2GB",text,flags=re.I)
    if re.search(r"\b(?:extended|virtual|expandable|dynamic)\b|\d+\s*(?:gb)?\s*\+\s*\d+\s*gb\b",text,re.I):
        values={n for n in capacities(text) if n>=32}
        return None, next(iter(values)) if len(values)==1 else None
    pair = re.search(r"\b(\d{1,2})\s*(?:GB)?\s*/\s*(\d{2,4})\s*(?:GB)?\b",text,re.I)
    if pair and int(pair[1])<=24 and int(pair[2])>=32:
        others=set(capacities(text[:pair.start()]+ " " +text[pair.end():]))
        if not others:
            return int(pair[1]),int(pair[2])
        return None,None
    values = capacities(text)
    ram = {x for x in values if 0<x<=24}
    space = {x for x in values if x>=32}
    return (next(iter(ram)) if len(ram)==1 and not re.search("virtual|extended|expandable",text,re.I) else None,
            next(iter(space)) if len(space)==1 else None)


def norm(value):
    return re.sub(r"(\d)\s*(gb|tb|mp|mah|hz)\b",lambda m:m[1]+{"gb":"GB","tb":"TB","mp":"MP","mah":"mAh","hz":"Hz"}[m[2].lower()],str(value).strip(),flags=re.I)


@lru_cache(maxsize=8192)
def _specs(raw,ram,storage,display,battery,camera):
    try:
        data=json.loads(raw or "{}")
    except (ValueError,TypeError):
        data={}
    fields={}
    def flatten(obj):
        for key,value in obj.items():
            if isinstance(value,dict):
                flatten(value)
            elif isinstance(value,(str,int,float)) and value:
                fields[key.lower().strip().replace(" ","_")]=norm(value)
    if isinstance(data,dict):
        flatten(data)
    for key,alias in {"chipset":"processor","storage":"internal_storage","ram":"physical_ram","os":"operating_system","camera":"main_camera","network":"network_support","charging":"charging_speed","extended_ram":"virtual_ram"}.items():
        if alias in fields and key not in fields:
            fields[key]=fields[alias]
    for k,v in (("display",display),("battery",battery),("camera",camera)):
        if v and not fields.get(k):
            fields[k]=norm(v)
    for key,extra in (("display",["display_size","display_technology","resolution","refresh_rate"]),("camera",["front_camera","video"])):
        values=[fields.get(key,"")]
        values.extend(("Front: " if k=="front_camera" else "")+fields[k] for k in extra if fields.get(k) and fields[k] not in values[0])
        if any(values):
            fields[key]=" · ".join(filter(None,values))
    raw_ram=fields.get("ram","")
    extended=re.search(r"(\d+)\s*(?:GB)?\s*\+\s*(\d+)\s*GB",raw_ram,re.I)
    if extended and re.search(r"extend|virtual|dynamic|expand",raw_ram,re.I):
        fields["ram"]=extended[1]+"GB"
        fields["extended_ram"]=extended[2]+"GB"
    elif re.search(r"extend|virtual|expand|\+",raw_ram,re.I):
        fields.pop("ram",None)
        fields["memory_note"]=raw_ram+" (physical RAM unconfirmed)"
    elif ram:
        fields["ram"]=norm(ram)
    if storage and len(set(capacities(storage)))==1:
        fields["storage"]=norm(storage)
    return tuple(fields.items())


def specs(p):
    return dict(_specs(*(p.get(k) or "" for k in ("specs_json","ram","storage","display","battery","camera"))))


def resolve(p):
    values=specs(p)
    p["resolved"]=values
    for k in ("ram","storage","display","battery","camera","chipset","extended_ram","gpu","os","network","charging"):
        p[k]=values.get(k,"")
    return p


def model_code(title):
    # Do not infer identity from the size of storage, a year or a camera spec.
    title=re.sub(r"\b\d+\s*/\s*\d+\s*(?:gb)?\b"," ",clean(title).lower())
    m=re.search(r"\b(iphone|redmi(?:\s+note)?|pixel|galaxy\s*[aszfm]|[aszfm]|nord|note)\s*(\d{1,3}[a-z]?)\b",title)
    if not m:
        return ""
    return re.sub(r"galaxy|\s","",m[1])+m[2]


def fits_memory(title, ram, storage):
    a,b=memory(title)
    return (not ram or (a or 0)>=ram) and (not storage or (b or 0)>=storage)


def qualifiers(title):
    title=re.sub(r"\b(\d{1,4})\s*(?:GB)?\s*(?:RAM\s*)?\+\s*(\d{1,4})\s*GB\b",r"\1GB \2GB",title or "",flags=re.I)
    return tuple(sorted(re.findall(r"\b(?:[45]g|lte|pro|max|ultra|plus|lite|neo|air|se|fe|global|china|japan|usa|uae|hk|international|dual[ -]?sim|single[ -]?sim|e-?sim)\b",clean(title).lower().replace("+"," plus "))))


@lru_cache(maxsize=16384)
def inspect_offer(title,product,ram,storage,condition,url):
    try:
        u=urlsplit(url or "")
        if u.scheme not in ("http","https") or not u.hostname or u.username:
            return "invalid URL"
    except ValueError:
        return "invalid URL"
    if BLOCK.search(title or "") or BLOCK.search(product or "") or condition not in (None,"","new","unknown"):
        return "review"
    a,b=memory(title)
    r,s=memory(" ".join([ram or "",storage or ""]))
    if (a and r and a!=r) or (b and s and b!=s):
        return "conflict"
    # A model code such as A55 is shared by different manufacturers.
    # Import at call time because the matcher also uses the memory parser.
    from matching import model_parts, MODES, normal
    from catalogue import BRAND_ALIASES, classify_condition
    if condition=="new" and re.search(r"\bvgo\s*tel\s+new\s+\d",title or "",re.I):
        condition=classify_condition(title)
    source,target=model_parts(title),model_parts(product)
    known={k.casefold() for k in BRAND_ALIASES}
    if source[0]!=target[0] and source[0] in known and target[0] in known:
        return "conflict"
    left,right=model_code(title),model_code(product)
    if left and right and left!=right:
        return "conflict"
    # Legacy title cleanup expanded "8+256 GB" into "8 PLUS ... 256GB".
    # Ignore only this artifact, confirmed by the incoming capacity pair.
    if a and b and re.search(rf"\b{a}\s*(?:GB)?\s*\+\s*{b}\s*GB\b",title,re.I):
        product=re.sub(rf"(?<=\w) {a} PLUS (?=.*\b{b}\s*GB\b)"," ",product,flags=re.I)
    if a and b and re.search(rf"\b{a}\s*GB\s*RAM\s*\+\s*{b}\s*GB\b",title,re.I):
        product=re.sub(rf"\bPLUS\s+(?={a}\s*GB\s+{b}\s*GB\b)","",product,flags=re.I)
    x,y=qualifiers(title),qualifiers(product)
    if any(a in x and b in y or b in x and a in y for a,b in
           (("dual sim","single sim"),("global","china"),("usa","japan"))):
        return "conflict"
    mode_sets=[{normal(m) for m in MODES.findall(t)} for t in (title,product)]
    for options in ({"4g","lte","5g"},{"global","usa","japan","china","uae","hk","international","local"},
                    {"dualsim","singlesim","esim"}):
        left_modes,right_modes=(m&options for m in mode_sets)
        if "lte" in left_modes:left_modes=left_modes-{"lte"}|{"4g"}
        if "lte" in right_modes:right_modes=right_modes-{"lte"}|{"4g"}
        if left_modes and right_modes and left_modes!=right_modes:
            return "conflict"
    critical={"pro","max","ultra","plus","lite","neo","air","se","fe"}
    if set(x)&critical != set(y)&critical or ("4g" in x and "5g" in y) or ("5g" in x and "4g" in y):
        return "conflict"
    target=model_parts(product)
    same_model=source==target and bool(source[1]) and any(c.isdigit() for c in source[1])
    if source[0]==target[0] and source[1]!=target[1]:
        # A year, SIM count or an edition in brackets can be absent from a
        # legacy parent title. Only allow the shorter name as a family quote.
        def base(value):
            return model_parts(re.sub(r"\((?:20\d{2}|\d sim|special edition|global version|sa)\)"," ",value,flags=re.I))[:2]
        if base(title)!=base(product):
            return "conflict"
    if title and product and same_model and a and b and a==r and b==s and x==y and condition=="new" and not re.search(r"instal+ment|markup|bank offer",title,re.I):
        return "exact"
    return "family"


def prepare(conn, *, slugs=None, search=None):
    """Request-local projections. Never rewrite historical rows or catalogue IDs."""
    conn.create_function("fits_memory",3,fits_memory,deterministic=True)
    conn.create_function("offer_check",6,inspect_offer,deterministic=True)
    conn.create_function("clean_title",1,clean,deterministic=True)
    conn.create_function("claim",4,lambda title,store,url,feed:claim(title,store,url,feed)[0],deterministic=True)
    has_meta=conn.execute("SELECT 1 FROM sqlite_master WHERE name='listing_evidence'").fetchone()
    meta_join="" if not has_meta else """LEFT JOIN listing_evidence l ON l.offer_id=o.id
        AND l.raw_title=o.title AND l.raw_url=o.url AND datetime(l.checked)=datetime(o.last_checked)"""
    feed="NULL" if not has_meta else """CASE WHEN json_valid(l.evidence_json)
          THEN json_extract(l.evidence_json,'$.pta_status') END"""
    # A retailer-wide guarantee is a retailer claim, never independent IMEI verification.
    # Narrow the join for autocomplete and comparison. Bind all request data.
    scope=""
    if slugs is not None or search is not None:
        conn.execute("CREATE TEMP TABLE scope(id INTEGER PRIMARY KEY)")
        if slugs is not None:
            conn.executemany("INSERT OR IGNORE INTO scope SELECT id FROM products WHERE slug=?",[(v,) for v in slugs])
        else:
            tokens=re.findall(r"[^_\W]+",search.lower())[:12]
            if tokens:
                field="lower(replace(replace(brand || ' ' || clean_title(title),' ',''),'-',''))"
                conn.execute("INSERT INTO scope SELECT id FROM products WHERE "+
                             " AND ".join([field+" LIKE ?"]*len(tokens)),["%"+t+"%" for t in tokens])
        scope="AND o.product_id IN (SELECT id FROM scope)"
    conn.executescript(f"""
    CREATE TEMP TABLE eligible AS
      WITH checked AS (
        SELECT o.*,offer_check(o.title,p.title,p.ram,p.storage,o.condition,o.url) AS evidence,
               claim(o.title,r.slug,o.url,{feed}) AS declared
        FROM main.offers o JOIN main.products p ON p.id=o.product_id
        JOIN retailers r ON r.id=o.retailer_id {meta_join}
        WHERE o.in_stock=1 {scope}
          AND NOT (r.slug='alfamall' AND (lower(o.url) LIKE '%instalment%' OR lower(o.url) LIKE '%installment%')) AND r.is_active=1 AND typeof(o.price)='integer' AND o.price BETWEEN 500 AND 5000000
          AND julianday('now')-julianday(coalesce(o.last_checked,o.scraped_at)) BETWEEN -0.0035 AND {AGE_HOURS}/24.0
      )
      SELECT id,product_id,retailer_id,title,price,url,in_stock,scraped_at,last_checked,warranty,condition,evidence,
        CASE WHEN pta_status='non_pta' THEN 'non_pta' WHEN declared IN ('approved','non_pta') THEN declared
             WHEN pta_status='likely_approved' THEN 'likely_approved' ELSE 'unknown' END AS pta_status, NULL AS selection
      FROM checked WHERE evidence IN ('family','exact');
    CREATE INDEX temp.eligible_lookup ON eligible(product_id,pta_status,retailer_id,price);
    """)
    from live_variants import project
    has_details=project(conn,bool(scope))
    conn.executescript("""
    CREATE TEMP TABLE summaries AS
      WITH stores AS (
        SELECT product_id,pta_status,retailer_id,MIN(price) price,MIN(evidence='exact') exact
        FROM eligible GROUP BY product_id,pta_status,retailer_id
      )
      SELECT product_id,pta_status,MIN(price) low,CASE WHEN MIN(exact) THEN MAX(price) ELSE MIN(price) END high,
        COUNT(*) stores,MIN(exact) exact,
        ROW_NUMBER() OVER(PARTITION BY product_id ORDER BY CASE pta_status WHEN 'approved' THEN 1
        WHEN 'likely_approved' THEN 2 WHEN 'non_pta' THEN 3 ELSE 4 END) seq
      FROM stores GROUP BY product_id,pta_status;
    CREATE UNIQUE INDEX temp.summary_lookup ON summaries(product_id,seq);
    """)
    replaced={"title","lowest_price","highest_price","price_offer_count","price_pta_status"}
    cols=",".join('p."'+row[1]+'"' for row in conn.execute("PRAGMA main.table_info(products)") if row[1] not in replaced)
    conn.execute(f"""CREATE TEMP VIEW listed AS SELECT {cols},clean_title(p.title) AS title,
        coalesce(s.low,0) lowest_price,coalesce(s.high,0) highest_price,coalesce(s.stores,0) price_offer_count,
        coalesce(s.pta_status,'unknown') price_pta_status,coalesce(s.exact,0) exact_variant
        FROM main.products p LEFT JOIN summaries s ON s.product_id=p.id AND s.seq=1""")

    if has_details:
        conn.execute("""CREATE TEMP VIEW verified_history AS
            SELECT h.product_id,h.retailer_id,h.offer_id,h.pta_status,h.date,h.price,h.ram,h.storage
            FROM main.detail_history h WHERE EXISTS (
            SELECT 1 FROM confirmed d WHERE d.product_id=h.product_id AND d.variant=h.variant)
            """ + ("""UNION ALL SELECT v.* FROM main.verified_observations v
                JOIN main.products p ON p.id=v.product_id WHERE v.ram=p.ram AND v.storage=p.storage AND v.price>0
                AND (v.pta_status!='approved' OR v.product_id NOT IN (SELECT product_id FROM confirmed))"""
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='verified_observations'").fetchone() else ""))
        return
    # Legacy history has no evidence of condition, stock or variant at observation.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='verified_observations'").fetchone():
        conn.execute("""CREATE TEMP VIEW verified_history AS
            SELECT v.* FROM main.verified_observations v JOIN main.products p ON p.id=v.product_id
            WHERE v.ram=p.ram AND v.storage=p.storage AND v.price>0""")
    else:
        conn.execute("CREATE TEMP VIEW verified_history AS SELECT * FROM main.price_history WHERE 0")
