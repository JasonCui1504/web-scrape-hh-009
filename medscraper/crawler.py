"""
crawler.py: crawl ONE school's website and collect the people on it.

The crawl is a "best-first search" over web pages, the same idea as using a priority
queue in a graph search (106B): pages are nodes, links are edges, and instead of
visiting pages in the order found (BFS) we always visit the most PROMISING page next.

    queue = {start page (huge score), common addresses like /leadership (medium score)}
    while the queue isn't empty and we're under the page budget:
        page = queue.pop_best()
        download it (politely); find people on it
        score every link on it; add good ones to the queue

Afterwards, if no priority-1 person was found, we optionally try one site search.
Then duplicates are merged and the school's report line is written.

crawl_school() never raises an exception: one broken website must not stop the run.
"""
import heapq
import logging
import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .fetcher import is_login_url
from .results import build_rows
from .search import resolve_school_url, site_search
from .settings import REPORT_COLUMNS
from .urls import add_scheme, host_in_families, normalize_url, registrable_domain

log = logging.getLogger("scraper")

SEED_SCORE = 1000          # start pages are always visited first
FALLBACK_SEARCH_SCORE = 5  # pretend-score for pages found by the site search
JS_RETRY_MIN_SCORE = 8     # with --js, also re-render high-scoring pages that had no people

# Words in a school's name too common to identify it ("University", "Medicine"...).
COMMON_NAME_WORDS = {"university", "college", "school", "of", "the", "at", "and", "medicine", "medical",
                     "for", "in", "health", "sciences", "science", "center", "campus", "&", "-"}


@dataclass
class CrawlContext:
    """Everything a crawl needs that is shared by all schools (built once in scraper.py)."""
    config: dict
    rules: object               # rules.Rules
    extractor: object           # page_reader.Extractor
    scorer: object              # links.LinkScorer
    fetcher: object             # fetcher.Fetcher
    renderer: object = None     # fetcher.JSRenderer when --js is used, else None
    infer_emails: bool = False
    date: str = ""
    stop_event: Optional[object] = None   # threading.Event set when the user presses Ctrl+C


class PageQueue:
    """A priority queue of pages to visit, highest score first.

    Python's heapq is a MIN-heap (smallest item first), so we store -score to get the
    highest score first. The counter breaks ties: equal scores come out in the order they
    were added (first come, first served), and it stops Python from ever comparing two
    URLs. `seen` makes sure each URL is queued at most once.
    """

    def __init__(self):
        self._heap = []
        self._counter = 0
        self.seen = set()

    def push(self, url, score, depth, reason):
        self._counter += 1
        heapq.heappush(self._heap, (-score, self._counter, url, depth, reason))
        self.seen.add(url)

    def pop(self):
        """Remove and return (url, score, depth, reason) for the best page."""
        negative_score, _order, url, depth, reason = heapq.heappop(self._heap)
        return url, -negative_score, depth, reason

    def __len__(self):
        return len(self._heap)


def crawl_school(school, context):
    """Crawl one school. Returns (contact_rows, report_row). Never raises."""
    crawler = SchoolCrawler(school, context)
    try:
        return crawler.run()
    except Exception as error:
        log.debug("school %s failed", school.get("name"), exc_info=True)
        report = crawler.report
        report["status"] = "error"
        report["notes"] = f"{type(error).__name__}: {error}"[:300]
        report["n_contacts"] = 0
        report["n_priority1"] = 0
        return [], report


class SchoolCrawler:
    def __init__(self, school, context):
        self.school = school
        self.context = context
        self.config = context.config
        self.crawl_settings = context.config["crawl"]

        # The report row for schools_report.csv (filled in as we go).
        self.report = {}
        for column in REPORT_COLUMNS:
            self.report[column] = ""
        self.report["name"] = school.get("name", "")
        self.report["state"] = school.get("state", "")
        self.report["degree"] = school.get("degree", "")
        self.report["url"] = school.get("url", "")
        self.report["alt_url"] = school.get("alt_url", "")
        self.notes = []                       # joined with " | " into the report's notes

        self.queue = PageQueue()
        self.families = set()                 # allowed site families, e.g. {"umich.edu"}
        self.seed_hosts = set()               # hosts of the start URL(s)
        self.sections_by_host = {}            # host -> ["/academics/medicine/"] for deep start URLs
        self.school_words = _distinctive_words(school.get("name", ""))

        self.people = []                      # every Person found on every page
        self.office_emails = []
        self.pages_fetched = 0
        self.visited = set()                  # final URLs already processed
        self.blocked_hosts = set()            # hosts that showed a bot challenge, etc.
        self.probed_sections = set()
        self.robots_blocked = 0
        self.http_errors = Counter()          # "HTTP 404" -> how many times
        self.js_pages = []
        self.start_page_ok = False
        self.start_page_errors = []
        self.pages_with_people = 0
        self.start_url = ""
        self.interrupted = False              # True if Ctrl+C stopped this school early
        self.login_pages_skipped = 0          # links that redirected to a sign-in page

    # ------------------------------------------------------------------ #
    def run(self):
        start_url = self._start_url()
        if not start_url:
            return [], self.report             # status "no_url" already set

        self.start_url = start_url
        self._queue_start_pages(start_url)
        self._crawl_loop()
        if (self.config["search"]["enabled"] and not self._found_priority_one() and self.start_page_ok
                and not self.interrupted):
            self._fallback_search()

        rows = build_rows(self.people, self.school, self.report["url"] or start_url, self.config,
                          self.context.date, infer=self.context.infer_emails, families=self.families)
        self._finish_report(rows)
        return rows, self.report

    # ------------------------------------------------------------------ #
    def _start_url(self):
        """The school's URL from schools.csv, or one found by search. "" if none."""
        url = add_scheme(self.school.get("url"))
        if url:
            return url
        if not self.config["search"]["enabled"]:
            self._set_no_url("no url and search disabled")
            return ""
        url, error = resolve_school_url(self.school["name"], self.context.fetcher, self.config)
        if not url:
            self._set_no_url(f"url lookup failed: {error}")
            return ""
        self.notes.append(f"url found via search: {url} (verify)")
        self.report["url"] = url
        return url

    def _set_no_url(self, note):
        self.report["status"] = "no_url"
        self.report["notes"] = note
        self.report["n_contacts"] = 0
        self.report["n_priority1"] = 0

    def _queue_start_pages(self, start_url):
        """Queue the start page(s) and the common "probe" addresses."""
        seeds = []
        for url in (start_url, add_scheme(self.school.get("alt_url"))):
            if url:
                normalized = normalize_url(url)
                if normalized:
                    seeds.append(normalized)

        # The "section" of each start URL: the part of the site that belongs to the
        # medical school. https://uni.edu/academics/medicine/leadership/ -> /academics/medicine
        # ("" = the whole host). Links inside a section get a small bonus later.
        whole_hosts = set()
        for seed in seeds:
            parts = urlparse(seed)
            self.families.add(registrable_domain(parts.netloc))
            self.seed_hosts.add(parts.netloc)
            section = section_path(parts.path)
            if section == "":
                whole_hosts.add(parts.netloc)
            else:
                self.sections_by_host.setdefault(parts.netloc, []).append(section + "/")
        # If any start URL is a host's homepage, the whole host counts as the school's.
        for host in whole_hosts:
            self.sections_by_host.pop(host, None)

        for i, seed in enumerate(seeds):
            self._queue(seed, SEED_SCORE - i, 0, "seed")

        # Try the common addresses (/leadership, /about/administration...) inside each section.
        for seed in seeds:
            parts = urlparse(seed)
            origin = f"{parts.scheme}://{parts.netloc}"
            base_path = section_path(parts.path)
            for probe_path in self.config["probe_paths"]:
                self._queue(origin + base_path + probe_path, self.crawl_settings["probe_score"], 1, "probe")

    def _queue(self, url, score, depth, reason):
        """Add a page to the queue if it's new, on the school's site, and not a bad link."""
        url = normalize_url(url)
        if not url or url in self.queue.seen:
            return
        if not host_in_families(urlparse(url).netloc, self.families):
            return
        if self.context.scorer.is_bad(url) or is_login_url(url):
            return
        self.queue.push(url, score, depth, reason)

    # ------------------------------------------------------------------ #
    def _crawl_loop(self):
        stop_event = self.context.stop_event
        while len(self.queue) > 0 and self.pages_fetched < self.crawl_settings["max_pages"]:
            if stop_event is not None and stop_event.is_set():
                self.interrupted = True
                break

            url, score, depth, reason = self.queue.pop()
            host = urlparse(url).netloc
            if host in self.blocked_hosts:
                continue

            result = self.context.fetcher.get(url)
            if result.login_redirect:
                self.login_pages_skipped += 1     # never visited; doesn't use up the page budget
                continue
            self.pages_fetched += 1
            if "bot challenge" in (result.error or ""):
                self.blocked_hosts.add(host)      # every page there will be the same; stop trying

            if result.robots_blocked:
                self.robots_blocked += 1
                if "unreachable" in result.error or "HTTP 5" in result.error:
                    self.blocked_hosts.add(host)  # robots.txt unreadable -> don't crawl that host
                if reason == "seed":
                    self.start_page_errors.append(f"{url}: {result.error}")
                continue

            if result.error or not result.content:
                self._record_fetch_error(url, result, reason)
                continue

            final_url = normalize_url(result.final_url or url)
            if final_url in self.visited:
                continue                           # two URLs redirected to the same page
            self.visited.add(final_url)

            final_host = urlparse(final_url).netloc
            if reason == "seed":
                self.start_page_ok = True
                if not host_in_families(final_host, self.families):
                    # The school's address redirects to a new domain: allow that one too.
                    self.families.add(registrable_domain(final_host))
                    self.seed_hosts.add(final_host)
                    self.notes.append(f"seed redirected to {final_host}")
            elif not host_in_families(final_host, self.families):
                continue                           # redirected off the school's site

            self._process_page(result.content, final_url, depth, reason, score)

    def _record_fetch_error(self, url, result, reason):
        if reason != "probe":                      # failed guesses (/leadership 404) are normal
            if result.error:
                kind = result.error.split(":")[0]
            else:
                kind = "empty"
            self.http_errors[kind] += 1
        if reason == "seed":
            hint = ""
            if (result.status == 403 and "bot challenge" not in result.error
                    and re.search(r"cloudflare|akamai|cf-ray|incapsula", result.server, re.IGNORECASE)):
                hint = " (likely bot protection)"
            self.start_page_errors.append(f"{url}: {result.error}{hint}")

    def _process_page(self, content, page_url, depth, reason, score):
        """Find people on one downloaded page and queue its good links."""
        context = self.context
        soup = BeautifulSoup(content, "lxml")
        links = context.scorer.links(soup, page_url, self.school_words)   # before the page is cleaned up
        page = context.extractor.extract(soup, page_url)

        # --js: re-open the page in a real browser if it looks JavaScript-built.
        if context.renderer is not None and (page.js_shell or (not page.people and score >= JS_RETRY_MIN_SCORE)):
            try:
                rendered_html = context.renderer.render(page_url)
                rendered_soup = BeautifulSoup(rendered_html, "lxml")
                links = links + context.scorer.links(rendered_soup, page_url, self.school_words)
                rendered_page = context.extractor.extract(rendered_soup, page_url)
                if len(rendered_page.people) >= len(page.people):
                    page = rendered_page
                self.js_pages.append(page_url)
            except Exception as error:
                self.notes.append(f"js render failed {page_url}: {type(error).__name__}")
        elif page.js_shell and not page.skipped_context:
            self.js_pages.append(page_url)

        if page.people:
            self.pages_with_people += 1
        self.people.extend(page.people)
        for email in page.office_emails:
            if email not in self.office_emails and self._useful_office_email(email):
                self.office_emails.append(email)

        max_depth = self.crawl_settings["max_depth"]

        # A high-scoring section page (e.g. /education/medical-school): also try the common
        # addresses underneath it (/education/medical-school/leadership ...).
        section_paths = self.config.get("section_probe_paths") or []
        min_section_score = self.crawl_settings.get("section_probe_min_score", 10)
        if (section_paths and reason == "link" and score >= min_section_score
                and page_url not in self.probed_sections and depth < max_depth):
            self.probed_sections.add(page_url)
            base = page_url.rstrip("/")
            for path in section_paths:
                self._queue(base + path, self.crawl_settings["probe_score"], depth + 1, "probe")

        if depth >= max_depth:
            return
        for link_url, link_score, _text in links:
            if link_score < self.crawl_settings["min_link_score"]:
                continue
            self._queue(link_url, link_score + self._link_bonus(link_url), depth + 1, "link")

    def _useful_office_email(self, email):
        """Keep shared inboxes on the school's own domain that aren't about topics we
        exclude anyway (GME, CME, alumni, communications... see office_email_skip_regex)."""
        username, _at, domain = email.partition("@")
        if not host_in_families(domain, self.families):
            return False                      # e.g. lcme@aamc.org, x@hospital.org
        for pattern in self.config.get("office_email_skip_regex") or []:
            if re.search(pattern, username, re.IGNORECASE):
                return False
        return True

    def _link_bonus(self, url):
        """Prefer links on the school's own host, and inside its section of a big site."""
        parts = urlparse(url)
        if parts.netloc not in self.seed_hosts:
            return 0
        bonus = 2
        sections = self.sections_by_host.get(parts.netloc)
        if sections:
            inside_section = False
            for prefix in sections:
                if (parts.path.rstrip("/") + "/").startswith(prefix):
                    inside_section = True
            bonus += 3 if inside_section else -2
        return bonus

    # ------------------------------------------------------------------ #
    def _found_priority_one(self):
        for person in self.people:
            if not person.name:
                continue
            for title in person.titles:
                if title.priority == 1:
                    return True
        return False

    def _fallback_search(self):
        """One "site:school.edu ..." search; read the top few results on the school's site."""
        search_settings = self.config["search"]
        if len(self.families) == 1:
            domain = sorted(self.families)[0]
        else:
            domain = registrable_domain(urlparse(self.start_url).netloc)
        query = search_settings["fallback_query"].format(domain=domain, name=self.school.get("name", ""))
        results, error = site_search(query, self.context.fetcher, self.config,
                                     max_results=search_settings["fallback_results"] * 2)

        pages_used = 0
        for url in results:
            normalized = normalize_url(url)
            if not normalized or normalized in self.visited:
                continue
            if not host_in_families(urlparse(normalized).netloc, self.families):
                continue
            if self.context.scorer.is_bad(normalized):
                continue
            if pages_used >= search_settings["fallback_results"]:
                break
            pages_used += 1
            result = self.context.fetcher.get(normalized)
            if result.login_redirect:
                self.login_pages_skipped += 1
                continue
            self.pages_fetched += 1
            if result.robots_blocked:
                self.robots_blocked += 1
                continue
            if result.error or not result.content:
                continue
            final_url = normalize_url(result.final_url or normalized)
            self.visited.add(final_url)
            self._process_page(result.content, final_url, self.crawl_settings["max_depth"], "search",
                               FALLBACK_SEARCH_SCORE)

        note = f"search fallback: {pages_used} result page(s)"
        if error:
            note += f" ({error})"
        if self._found_priority_one():
            note += "; found priority-1"
        self.notes.append(note)

    # ------------------------------------------------------------------ #
    def _finish_report(self, rows):
        report = self.report
        report["n_contacts"] = len(rows)
        priority_one = set()
        named_rows = 0
        for row in rows:
            if row.get("name"):
                named_rows += 1
                if str(row.get("priority")) == "1":
                    priority_one.add((row["name"], row["title"]))
        report["n_priority1"] = len(priority_one)
        report["top_contacts"] = _top_contacts(rows)
        report["pages_fetched"] = self.pages_fetched
        report["office_emails"] = "; ".join(self.office_emails[:5])

        if not self.start_page_ok and not self.people:
            report["status"] = "error"
            errors = self.start_page_errors if self.start_page_errors else ["unknown"]
            self.notes.insert(0, "could not fetch start page: " + "; ".join(errors))
        elif report["n_priority1"]:
            report["status"] = "ok"
        elif named_rows:
            report["status"] = "partial"
        else:
            report["status"] = "no_contacts"

        if self.interrupted:
            # Mark it "error" so `--only-from ... --status error` picks it up again later.
            report["status"] = "error"
            self.notes.insert(0, "interrupted (Ctrl+C) before finishing - rerun this school")
        if self.robots_blocked:
            self.notes.append(f"{self.robots_blocked} URL(s) blocked by robots.txt")
        if self.login_pages_skipped:
            self.notes.append(f"{self.login_pages_skipped} link(s) led to a login page - not visited")
        if self.http_errors:
            parts = []
            for kind, count in self.http_errors.most_common(4):
                parts.append(f"{kind} x{count}")
            self.notes.append("fetch errors: " + ", ".join(parts))
        if self.js_pages:
            message = "JS-rendered page(s) detected"
            if self.context.renderer is None:
                message += " - rerun with --js"
            message += f": {self.js_pages[0]}"
            if len(self.js_pages) > 1:
                message += f" (+{len(self.js_pages) - 1} more)"
            self.notes.append(message)
        if report["status"] in ("partial", "no_contacts") and not self.js_pages and self.pages_with_people == 0:
            self.notes.append("no person cards recognized on any fetched page - set url to the leadership page")
        report["notes"] = " | ".join(self.notes)


CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}
TOP_CONTACTS_SHOWN = 3


def _top_contact_sort_key(row):
    """Best first: lowest priority number, then highest confidence, then has an email."""
    return (int(row["priority"]), CONFIDENCE_ORDER.get(row.get("confidence"), 3), row.get("email") == "")


def _top_contacts(rows):
    """A short preview for the report, e.g.
    "Stephany Smith - Director of Undergraduate Medical Education <stephany.smith@...>; ..."
    The full list is always in contacts.csv."""
    named = [row for row in rows if row.get("name")]
    named.sort(key=_top_contact_sort_key)
    previews = []
    for row in named[:TOP_CONTACTS_SHOWN]:
        title = row.get("title", "").split(" | ")[0]
        if len(title) > 70:
            title = title[:67] + "..."
        text = f"{row['name']} - {title}"
        if row.get("email"):
            text += f" <{row['email']}>"
        previews.append(text)
    return "; ".join(previews)


# Last parts of a URL path that name a single PAGE (a leadership list, a directory, a
# language) rather than the medical school's section of the site.
PAGE_NAME_RE = re.compile(
    r"^(?:leadership|leadership-team|our-leadership|administration|administrators|directory|staff|people|"
    r"team|our-team|faculty-staff|faculty-and-staff|contact|contact-us|about|about-us|who-we-are|"
    r"deans?-office|office-of-the-dean|home|index|default|en|en-us)$", re.IGNORECASE)


def section_path(path):
    """The medical school's section of a site, from a start URL's path ("" = whole site).

        /academics/colleges-schools/medicine/leadership/  -> /academics/colleges-schools/medicine
        /medicine/index.html                              -> /medicine
        /administration/   or   /en   or   /            -> ""
    """
    parts = []
    for part in (path or "").split("/"):
        if part:
            parts.append(part)
    if parts and re.search(r"\.(?:html?|php|aspx?|cfm|jsp)$", parts[-1], re.IGNORECASE):
        parts.pop()                       # a file name like index.html
    while parts and PAGE_NAME_RE.match(parts[-1]):
        parts.pop()                       # a page like /leadership, not a section
    if not parts:
        return ""
    return "/" + "/".join(parts)


def _distinctive_words(school_name):
    """Up to 6 words that identify a school: "Chicago College of Osteopathic Medicine"
    -> ["chicago", "osteopathic"]. Links containing most of them get a bonus."""
    words = []
    for word in re.findall(r"[a-z][a-z.'-]+", school_name.lower()):
        if word not in COMMON_NAME_WORDS and len(word) > 2:
            words.append(word)
    return words[:6]
