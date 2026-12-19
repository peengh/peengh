"""Resolve complete independent quotes to stable catalogue variants without moving raw offers."""

import hashlib
import json
import re

from catalogue import canonical_brand
from integrity import BLOCK, memory
from matching import TERMS, model_parts, normal


def register(db, comparisons):
    """Persist discovery URLs only. A source record is never a sellable offer."""
    for item in comparisons:
        for q in item["offers"]:
            db.execute(
                """INSERT INTO detail_sources(store,url,title,model)
             VALUES(?,?,?,?) ON CONFLICT(store,url) DO UPDATE SET title=excluded.title,model=excluded.model""",
                (q["store"], q["raw_url"], q["title"], item["model"]),
            )


def registered(db):
    # Negative IDs keep product-detail sources separate from ordinary category offer IDs.
    return [
        dict(r)
        for r in db.execute("""SELECT -s.id id, NULL product_id,r.id retailer_id,s.store,
      s.title,s.url,s.model,NULL price,'unknown' pta_status,NULL stamp,NULL ram,NULL storage
      FROM detail_sources s JOIN retailers r ON r.slug=s.store WHERE r.is_active=1 ORDER BY s.id""")
    ]


def resolve(db, variant, group, scope):
    brand, model, ram, storage, network, sim, *_ = json.loads(variant)
    key = (brand, model)
    chips = {q["chip"] for q, r, t in group.values() if q.get("chip")}
    if len(chips) > 1:
        return
    chip = next(iter(chips), "")
    urls = [r["url"] for q, r, t in group.values()]
    linked = {
        r[0]
        for r in db.execute(
            "SELECT product_id FROM offers WHERE url IN ("
            + ",".join("?" * len(urls))
            + ")",
            urls,
        )
    }
    bound = db.execute(
        "SELECT product_id,chip FROM variant_links WHERE variant=?", (variant,)
    ).fetchone()
    if bound and bound["chip"] and chip and chip != bound["chip"]:
        return
    choices = []
    parents = []
    for p in db.execute(
        """SELECT p.*,EXISTS(SELECT 1 FROM offers o WHERE o.product_id=p.id AND o.in_stock=1) active
      FROM products p WHERE lower(brand)=?""",
        (brand,),
    ):
        b, m, modes = model_parts(p["title"])
        if (
            (b, m) != key
            or set(modes) - {network, sim}
            or TERMS.search(p["title"])
            or BLOCK.search(p["title"])
        ):
            continue
        if p["id"] in linked:
            parents.append(p)
        if memory((p["ram"] or "") + " " + (p["storage"] or "")) != (ram, storage):
            continue
        if any(a and a != b for a, b in zip(memory(p["title"]), (ram, storage))):
            continue
        spec = json.loads(p["specs_json"] or "{}") or {}
        cpu = normal(spec.get("chipset"))
        if (
            chip
            and cpu
            and re.search("exynos|helio|dimensity|snapdragon", cpu)
            and chip not in cpu
        ):
            continue
        if bound:
            if p["id"] == bound[0] and scope in (None, p["id"]):
                return p
            continue
        if p["active"] or p["id"] in linked:
            choices.append(p)
    if scope is not None or bound:
        return
    preferred = [p for p in choices if p["id"] in linked]
    choices = preferred or choices
    if len(choices) > 1:
        return
    if choices:
        pid = choices[0]["id"]
        if db.execute(
            "SELECT 1 FROM variant_links WHERE product_id=?", (pid,)
        ).fetchone():
            return
    else:
        name = next(
            (r.get("model") for q, r, t in group.values() if r.get("model")), None
        )
        if not name and parents:
            from catalogue import standard_model_name

            name = standard_model_name(parents[0]["title"], parents[0]["brand"])
        if not name or model_parts(name)[:2] != key:
            return
        parent = next(
            (p for p in parents if p["image_url"]), parents[0] if parents else {}
        )
        ramstr, space = f"{ram}GB", f"{storage}GB"
        title = f"{name} {network.upper()} {ramstr} {space}"
        slug = re.sub(
            "[^a-z0-9]+", "-", f"{name} {ramstr} {space} {network} {sim}".lower()
        ).strip("-")
        specs = {"ram": ramstr, "storage": space}
        for q, r, t in group.values():
            if q.get("chip") and q.get("processor"):
                specs["chipset"] = q["processor"]
                break
        pid = db.execute(
            """INSERT INTO products(title,slug,brand,match_key,ram,storage,model_id,image_url,specs_json)
             VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                title,
                slug,
                canonical_brand(name.split()[0]),
                "V3:detail:" + hashlib.sha256(variant.encode()).hexdigest(),
                ramstr,
                space,
                parent["model_id"] if parent else None,
                parent["image_url"] if parent else None,
                json.dumps(specs),
            ),
        ).lastrowid
    db.execute("INSERT INTO variant_links VALUES (?,?,?)", (variant, pid, chip))
    return db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
