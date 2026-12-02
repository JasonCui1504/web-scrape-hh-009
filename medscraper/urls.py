"""
urls.py: small helpers for web addresses.

Terms used below, for https://www.med.umich.edu/about/leadership?x=1#top :
    scheme  = "https"
    host    = "www.med.umich.edu"   (called "netloc" by Python's urlparse)
    path    = "/about/leadership"
    query   = "x=1"
    fragment= "top"                 (only scrolls within a page; ignored)
"""
import re
from urllib.parse import urlparse, urlunparse

# Two-part endings where the "site" is three labels long (e.g. ox.ac.uk).
# US schools are .edu, so this rarely matters.
MULTI_PART_SUFFIXES = {"co.uk", "ac.uk", "org.uk", "com.au", "edu.au", "k12.us"}

# Query parameters that only track clicks and don't change the page.
TRACKING_PARAM_RE = re.compile(r"^(utm_|fbclid|gclid|mc_|_ga)", re.IGNORECASE)


def registrable_domain(host):
    """The 'site family' of a host: www.med.umich.edu -> umich.edu.

    The crawler may visit any host in the same family as the school's start URL
    (medicine.umich.edu, www.umich.edu...) but never leaves it.
    """
    host = (host or "").lower().split(":")[0].strip(".")     # drop any :port
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in MULTI_PART_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def host_in_families(host, families):
    """True if `host` equals, or is a subdomain of, one of the `families`.
    host_in_families("med.umich.edu", {"umich.edu"}) -> True
    host_in_families("umich.edu.evil.com", {"umich.edu"}) -> False"""
    host = (host or "").lower().split(":")[0]
    for family in families:
        if host == family or host.endswith("." + family):
            return True
    return False


def normalize_url(url):
    """Clean a URL so the same page always produces the same string (used to avoid
    visiting a page twice). Returns None for non-web links (mailto:, javascript:...).

    https://WWW.X.edu:443/a//b/?utm_source=y#top  ->  https://www.x.edu/a/b
    """
    try:
        parts = urlparse(url.strip())
    except Exception:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    host = parts.netloc.lower()
    if parts.scheme == "http" and host.endswith(":80"):
        host = host[:-3]
    if parts.scheme == "https" and host.endswith(":443"):
        host = host[:-4]

    path = re.sub(r"/{2,}", "/", parts.path or "/")     # "//" -> "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    kept_params = []
    for param in parts.query.split("&"):
        if param and not TRACKING_PARAM_RE.match(param):
            kept_params.append(param)
    query = "&".join(kept_params)

    return urlunparse((parts.scheme, host, path, "", query, ""))


def add_scheme(url):
    """Make sure a URL from schools.csv starts with http(s)://  ("x.edu" -> "https://x.edu")."""
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url
