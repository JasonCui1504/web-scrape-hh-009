"""
search.py: optional DuckDuckGo lookups (free, no API key).

Used for two things:
  * resolve_school_url(): find a school's website when schools.csv leaves `url` blank.
  * site_search(): one "site:school.edu ..." query when the crawl found no priority-1
    person.

Search engines often block automated queries. After `search.max_failures` failures in a
row we stop searching for the rest of the run, so later schools don't each wait for a
timeout. The failure counter is shared by all threads, so it is guarded by a lock.
"""
import re
import threading
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from bs4 import BeautifulSoup

from .urls import host_in_families

_failure_lock = threading.Lock()
_consecutive_failures = 0


def _record_failure():
    global _consecutive_failures
    with _failure_lock:
        _consecutive_failures += 1


def _record_success():
    global _consecutive_failures
    with _failure_lock:
        _consecutive_failures = 0


def reset_search_state():
    """Forget earlier failures (e.g. between tests)."""
    _record_success()


def site_search(query, fetcher, config, max_results=10):
    """Run one DuckDuckGo HTML search. Returns (list_of_urls, error_message)."""
    settings = config["search"]
    with _failure_lock:
        if _consecutive_failures >= settings.get("max_failures", 2):
            return [], "search disabled for this run after repeated failures (engine blocking automated queries?)"

    response = fetcher.get(settings["engine_url"] + "?q=" + quote_plus(query))
    if response.status == 202 and not response.error:
        response.error = "HTTP 202 (search engine bot-check)"
    if response.error or not response.content:
        _record_failure()
        return [], response.error or "empty response"

    soup = BeautifulSoup(response.content, "lxml")
    urls = []
    for anchor in soup.select("a.result__a, a.result-link, h2 a"):
        href = anchor.get("href", "")
        # DuckDuckGo wraps results: //duckduckgo.com/l/?uddg=<real url, encoded>
        if "uddg=" in href:
            full = href if "://" in href else "https:" + href
            params = parse_qs(urlparse(full).query)
            href = unquote(params.get("uddg", [""])[0])
        if href.startswith("//"):
            href = "https:" + href
        if href.startswith("http") and "duckduckgo.com" not in href and href not in urls:
            urls.append(href)
        if len(urls) >= max_results:
            break

    if not urls and "anomaly" in response.content.decode("utf-8", "ignore").lower():
        _record_failure()
        return [], "search engine returned a bot-check page"
    _record_success()
    return urls, ""


def resolve_school_url(school_name, fetcher, config):
    """Find a school's homepage by searching its name. Returns (url, error_message)."""
    settings = config["search"]
    query = settings["resolve_query"].format(name=school_name)
    results, error = site_search(query, fetcher, config)

    aggregators = [domain.lower() for domain in settings["aggregator_domains"]]
    candidates = []
    for url in results:
        if not host_in_families(urlparse(url).netloc, aggregators):
            candidates.append(url)
    if not candidates:
        return "", error or "no non-aggregator search results"

    # Prefer .edu hosts and hosts that look medical; otherwise keep the search order.
    best_url = candidates[0]
    best_score = _homepage_score(candidates[0])
    for url in candidates[1:]:
        score = _homepage_score(url)
        if score > best_score:
            best_url = url
            best_score = score

    parts = urlparse(best_url)
    return f"{parts.scheme}://{parts.netloc}/", ""


def _homepage_score(url):
    host = urlparse(url).netloc.lower()
    score = 0
    if host.endswith(".edu"):
        score += 5
    if re.search(r"med|som|com|health", host):
        score += 2
    return score
