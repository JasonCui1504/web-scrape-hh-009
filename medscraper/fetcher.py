"""
fetcher.py: download web pages politely.

Three courtesy rules are enforced here, for every request the program makes:

1. robots.txt. Before visiting a site, read https://site/robots.txt, where the site
   lists pages robots may not visit, and obey it. If robots.txt can't be read
   (server error, network failure) we assume "don't crawl" to be safe.

2. Rate limiting. At most one request per host every `delay_seconds` (default 1s), or
   longer if robots.txt asks for a Crawl-delay. Several worker threads share one Fetcher,
   so this is enforced with a lock (see _wait_for_turn).

3. An honest User-Agent that names the bot and includes your contact email.

TLS (https certificate) checks are always on; we never turn them off.

About threads and locks
-----------------------
The program crawls several schools at once using threads (workers that run at the same
time and share memory). If two threads read-modify-write the same dict at the same
moment, updates can be lost. A threading.Lock fixes that: `with self._lock:` lets only
one thread at a time run the indented block. We hold locks only briefly and NEVER while
sleeping or downloading, so threads don't block each other for long.
"""
import os
import re
import threading
import time
from dataclasses import dataclass
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests


BOT_NAME = "MedSchoolContactsBot"     # the name robots.txt rules are matched against
MAX_REDIRECTS = 10

# Sign-in / single-sign-on pages. The bot never requests these: it reads public pages only.
# Matches hosts like login.x.edu, sso.x.edu, idp.x.edu and paths like /idp/, /saml2/,
# /oauth/, /adfs/, /cas/login, /Shibboleth.sso, /login, /signin.
LOGIN_URL_RE = re.compile(
    r"//(?:login|logon|signin|sso|idp|auth|cas|shib|shibboleth|weblogin|webauth|webaccess|adfs|myaccount)\d*\."
    r"|/(?:idp|saml2?|oauth2?|adfs|cas/login|shibboleth\.sso|auth/realms|login|logon|signin|sign-in|sso|"
    r"wp-login\.php|user/login|account/login)(?:[/?#.]|$)"
    r"|[?&](?:returnurl|return_url|redirect_uri|samlrequest)=",
    re.IGNORECASE)


def is_login_url(url):
    """True if `url` looks like a sign-in page."""
    return bool(LOGIN_URL_RE.search(url or ""))
CHUNK_SIZE = 65536                    # download in 64 KB pieces


@dataclass
class FetchResult:
    """What happened when we tried to download one URL."""
    url: str
    final_url: str = ""         # after redirects
    status: int = 0             # HTTP status code (200 = OK, 404 = not found, 403 = forbidden...)
    content: bytes = b""        # the page's HTML (empty if anything went wrong)
    content_type: str = ""
    error: str = ""             # human-readable problem, "" if none
    robots_blocked: bool = False
    login_redirect: bool = False  # a redirect pointed to a sign-in page (not visited)
    server: str = ""            # the Server header (helps spot Cloudflare etc.)


class Fetcher:
    """Shared by all worker threads. Use get(url) to download a page."""

    def __init__(self, config, contact_email):
        crawl = config["crawl"]
        self.user_agent = crawl["user_agent"].format(contact=contact_email)
        self.timeout = float(crawl["timeout"])
        self.delay = float(crawl["delay_seconds"])
        self.respect_robots = bool(crawl["respect_robots"])
        self.max_crawl_delay = float(crawl["max_crawl_delay"])
        self.max_bytes = int(crawl["max_page_bytes"])

        self._lock = threading.Lock()        # protects the dicts below
        self._next_allowed_time = {}         # host -> earliest time of the next request
        self._robots_by_site = {}            # "https://host" -> (RobotFileParser, note)
        self._robots_locks = {}              # "https://host" -> Lock (one robots.txt download per site)
        self.crawl_delay_by_host = {}        # host -> Crawl-delay from robots.txt
        self.backoff_by_host = {}            # host -> extra delay after a "slow down" (429/503)
        self._thread_data = threading.local()  # per-thread storage (each thread gets its own Session)

    # ---- plumbing -----------------------------------------------------------
    def _session(self):
        """A requests.Session for the current thread. Sessions reuse connections (faster)
        but aren't safe to share between threads, so each thread gets its own."""
        session = getattr(self._thread_data, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                "Accept-Language": "en-US,en;q=0.8",
            })
            session.max_redirects = 10
            self._thread_data.session = session
        return session

    def _wait_for_turn(self, host):
        """Sleep until we're allowed to send the next request to `host`.

        Under the lock we only RESERVE a time slot: "my request goes at time T, the next
        one may go at T + delay". Then we release the lock and sleep until T. Two threads
        asking for the same host therefore get slots `delay` seconds apart.
        """
        delay = max(self.delay, self.crawl_delay_by_host.get(host, 0.0), self.backoff_by_host.get(host, 0.0))
        with self._lock:
            now = time.monotonic()        # a clock that never jumps (unlike wall-clock time)
            my_slot = max(now, self._next_allowed_time.get(host, 0.0))
            self._next_allowed_time[host] = my_slot + delay
        if my_slot > now:
            time.sleep(my_slot - now)

    # ---- robots.txt ---------------------------------------------------------
    def _robots_rules(self, scheme, host):
        """Download and parse robots.txt for a site (once; later calls use the cache).
        Returns (RobotFileParser, note) where note explains a disallow-all decision."""
        site = f"{scheme}://{host}"
        with self._lock:
            if site in self._robots_by_site:
                return self._robots_by_site[site]
            if site not in self._robots_locks:
                self._robots_locks[site] = threading.Lock()
            site_lock = self._robots_locks[site]

        # Only one thread downloads a given site's robots.txt; others wait, then reuse it.
        with site_lock:
            with self._lock:
                if site in self._robots_by_site:
                    return self._robots_by_site[site]

            parser = robotparser.RobotFileParser()
            note = "ok"
            try:
                self._wait_for_turn(host)
                response = self._session().get(site + "/robots.txt", timeout=self.timeout, allow_redirects=True)
                status = response.status_code
                if status in (401, 403):
                    parser.disallow_all = True
                    note = f"robots.txt HTTP {status} (treated as disallow-all)"
                elif 400 <= status < 500:
                    parser.allow_all = True          # no robots.txt (404) = everything allowed
                elif status >= 500:
                    parser.disallow_all = True
                    note = f"robots.txt HTTP {status} (treated as disallow-all)"
                else:
                    parser.parse(response.text.splitlines())
                    crawl_delay = parser.crawl_delay(BOT_NAME) or parser.crawl_delay("*")
                    if crawl_delay:
                        self.crawl_delay_by_host[host] = min(float(crawl_delay), self.max_crawl_delay)
            except requests.RequestException as error:
                parser.disallow_all = True
                note = f"robots.txt unreachable ({type(error).__name__}); treated as disallow-all"

            with self._lock:
                self._robots_by_site[site] = (parser, note)
            return parser, note

    def allowed(self, url):
        """May we fetch this URL? Returns (True, "") or (False, reason)."""
        if not self.respect_robots:
            return True, ""
        parts = urlparse(url)
        parser, note = self._robots_rules(parts.scheme, parts.netloc.lower())
        if parser.can_fetch(BOT_NAME, url):
            return True, ""
        if note != "ok":
            return False, note
        return False, "disallowed by robots.txt"

    # ---- downloading --------------------------------------------------------
    def get(self, url, check_robots=True):
        """Download one page. Never raises; problems are described in result.error."""
        result = FetchResult(url=url)
        if is_login_url(url):
            result.error = "login page - skipped (public pages only)"
            result.login_redirect = True
            return result
        if check_robots:
            ok, reason = self.allowed(url)
            if not ok:
                result.robots_blocked = True
                result.error = reason
                return result

        host = urlparse(url).netloc.lower()
        for attempt in (1, 2):                 # one retry for network hiccups / "slow down"
            self._wait_for_turn(host)
            result.error = ""            # forget the previous attempt's problem
            result.content = b""
            response = None
            try:
                response = self._get_following_safe_redirects(url, result, check_robots)
                if response is None:
                    return result          # a redirect led somewhere we must not go
                retry = self._read_response(response, result, attempt, urlparse(response.url).netloc.lower())
            except requests.exceptions.SSLError as error:
                result.error = f"TLS error: {str(error)[:120]}"
                return result
            except requests.RequestException as error:
                result.error = f"{type(error).__name__}: {str(error)[:120]}"
                result.content = b""
                if attempt == 1 and not isinstance(error, requests.exceptions.TooManyRedirects):
                    time.sleep(2)
                    continue
                return result
            finally:
                if response is not None:
                    response.close()
            if retry:
                continue

            return result
        return result

    def _get_following_safe_redirects(self, url, result, check_robots):
        """Download `url`, following redirects ourselves (instead of letting `requests` do
        it) so every hop can be checked BEFORE it is visited:
          * a sign-in page (login.school.edu, /idp/, /saml/, ...) is never requested;
          * each new address must be allowed by robots.txt;
          * each request waits its turn for the rate limit.
        Returns the final response, or None if a redirect was refused (result.error says why).
        """
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            host = urlparse(current).netloc.lower()
            if current != url:
                self._wait_for_turn(host)
            # (connect timeout, read timeout); stream=True lets us stop reading huge pages.
            response = self._session().get(current, timeout=(min(10.0, self.timeout), self.timeout),
                                           stream=True, allow_redirects=False)
            if response.status_code not in (301, 302, 303, 307, 308) or "Location" not in response.headers:
                return response

            next_url = urljoin(current, response.headers["Location"])
            response.close()
            result.status = response.status_code
            result.final_url = next_url
            if is_login_url(next_url):
                result.error = "redirected to a login page - skipped (public pages only)"
                result.login_redirect = True
                return None
            if check_robots:
                ok, reason = self.allowed(next_url)
                if not ok:
                    result.robots_blocked = True
                    result.error = reason
                    return None
            current = next_url
        result.error = "too many redirects"
        return None

    def _read_response(self, response, result, attempt, host):
        """Fill `result` from `response`. Returns True if the caller should retry."""
        result.status = response.status_code
        result.final_url = response.url
        result.content_type = response.headers.get("Content-Type", "")
        result.server = response.headers.get("Server", "")
        if "cf-ray" in response.headers:
            result.server += " cf-ray"                     # a Cloudflare marker

        # 429 Too Many Requests / 503 Unavailable: wait as asked, slow down, retry once.
        if response.status_code in (429, 503) and attempt == 1:
            retry_after = response.headers.get("Retry-After", "")
            wait_seconds = min(float(retry_after), 30.0) if retry_after.isdigit() else 10.0
            self.backoff_by_host[host] = max(self.backoff_by_host.get(host, 0), 3.0)
            time.sleep(wait_seconds)
            return True

        if response.status_code != 200:
            result.error = f"HTTP {response.status_code}"
            if response.status_code in (403, 503, 429):
                # Is this a "prove you're human" page? We don't try to get past those.
                start_of_page = response.raw.read(20000, decode_content=True) or b""
                challenge = rb"Just a moment|cf-chl|challenge-platform|captcha|Attention Required"
                if re.search(challenge, start_of_page, re.IGNORECASE):
                    result.error = (f"HTTP {response.status_code} bot challenge (e.g. Cloudflare)"
                                    f" - needs manual follow-up")
            return False

        content_type = result.content_type.lower()
        if content_type and "html" not in content_type and "xml" not in content_type:
            result.error = f"not HTML ({content_type.split(';')[0]})"
            return False

        chunks = []
        total = 0
        for chunk in response.iter_content(CHUNK_SIZE):
            chunks.append(chunk)
            total += len(chunk)
            if total > self.max_bytes:          # stop reading absurdly large pages
                break
        result.content = b"".join(chunks)
        return False


class JSRenderer:
    """Optional: open pages in a real (invisible) Chromium browser via Playwright, so
    staff lists that are built by JavaScript become visible. Used only with --js.

    Playwright objects must stay on the thread that created them, so each worker thread
    starts its own browser the first time it needs one.
    """

    def __init__(self, user_agent, timeout, browser_path=""):
        self.browser_path = browser_path or os.environ.get("PLAYWRIGHT_CHROMIUM_PATH", "")
        try:
            import playwright.sync_api  # noqa: F401  (only checking that it is installed)
        except ImportError:
            raise SystemExit("--js needs Playwright. Install it with:\n"
                             "    python -m pip install playwright\n"
                             "    python -m playwright install chromium")
        self.user_agent = user_agent
        self.timeout = timeout
        self._thread_data = threading.local()

    def render(self, url):
        """Return the page's HTML after its JavaScript has run."""
        data = self._thread_data
        if not hasattr(data, "context"):
            from playwright.sync_api import sync_playwright
            data.playwright = sync_playwright().start()
            data.browser = data.playwright.chromium.launch(executable_path=self.browser_path or None)
            data.context = data.browser.new_context(user_agent=self.user_agent)

        page = data.context.new_page()
        try:
            page.route("**/*", _skip_heavy_resources_and_logins)
            try:
                page.goto(url, wait_until="networkidle", timeout=self.timeout * 1000)
            except Exception:
                pass                      # a slow page still has useful HTML
            if is_login_url(page.url):
                return ""                 # the browser was sent to a sign-in page: ignore it
            return page.content()
        finally:
            page.close()


def _skip_heavy_resources_and_logins(route):
    """While rendering: don't download images, video or fonts (faster, politer), and
    never open a sign-in page, even if the site's JavaScript redirects there."""
    if route.request.resource_type in ("image", "media", "font"):
        route.abort()
    elif route.request.resource_type == "document" and is_login_url(route.request.url):
        route.abort()
    else:
        route.continue_()
