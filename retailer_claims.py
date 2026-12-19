"""Retailer statements, separate from variant identity and price inference."""
from functools import lru_cache
import re
from urllib.parse import urlsplit, unquote

PRICEOYE="https://priceoye.pk/mobiles/samsung/samsung-galaxy-a25/questions"


def explicit_status(value):
    words=re.sub(r"[\W_]+"," ",str(value or "").casefold()).strip()
    if re.search(r"\b(?:non ?pta|not pta|not officially pta|without pta|pta (?:not approved|unapproved|not registered|unregistered|blocked|not paid))\b",words):
        return "non_pta"
    if re.search(r"\b(?:pta (?:approved|registered)|official pta aproved)\b",words):
        return "approved"
    return "unknown"


@lru_cache(maxsize=8192)
def claim(title,store,url,declared=""):
    """A positive policy is valid only on its own storefront and product scope.

    A negative declaration beats any positive or store-wide signal.
    """
    try:
        page=urlsplit(url or "")
        host=page.hostname or ""
        if page.scheme not in ("http","https") or not host or page.username or page.password:
            return "unknown",""
    except ValueError:
        return "unknown",""
    text=explicit_status(title)
    direct=str(declared if declared is not None else "").strip().lower().replace("-","_").replace(" ","_")
    if explicit_status(declared)=="non_pta" or re.search(r"\b(?:non[- ]?compliant|pta (?:tax )?(?:unpaid|not paid))\b",title or "",re.I):
        return "non_pta","listing"
    if text=="non_pta" or explicit_status(unquote(page.path))=="non_pta" or direct in {"non_pta","not_approved","pta_not_approved","no","false","0"}:
        return "non_pta","listing"
    if re.search(r"\bpta\s*(?:approval pending|approved\s*\?|status unknown|unverified|not verified)",title or "",re.I):
        return "unknown",""
    if re.search(r"\b(?:patch(?:ed)?|cpid|jv|refurbished|used|pre[ -]?owned|open box|pta pending|pta unknown|approval pending|not officially approved)\b",title or "",re.I):
        return "unknown",""
    if text=="approved":
        return "approved","listing"
    if direct in {"approved","pta_approved","yes","true","1"}:
        return "approved","feed"
    if store=="priceoye" and host in {"priceoye.pk","www.priceoye.pk"} and page.path.startswith("/mobiles/"):
        return "approved",PRICEOYE
    return "unknown",""
