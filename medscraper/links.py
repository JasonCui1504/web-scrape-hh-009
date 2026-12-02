"""
links.py: score the links on a page so the crawler visits the most promising first.

Each link gets a number:
  * For every keyword in config.yaml "link_keywords" found in the link TEXT, add its
    weight ("Leadership" +10, "Graduate Medical Education" -20...).
  * For every keyword found in the link's URL PATH, add 60% of its weight.
  * Long link texts (story headlines) get their score cut to 40%.
  * If the link text contains most of the school's distinctive name words (e.g.
    "Chicago College of Osteopathic Medicine"), add a bonus.

The crawler (crawler.py) puts links in a priority queue keyed by this score.
"""
import re
from urllib.parse import unquote, urljoin, urlparse

from .text_tools import norm_ws
from .urls import normalize_url

PATH_WEIGHT = 0.6           # keywords in the URL count a bit less than in the link text
LONG_ANCHOR_FACTOR = 0.4    # score multiplier for headline-length link texts


class LinkScorer:
    def __init__(self, config):
        # (compiled keyword regex, weight). The lookarounds mean "not inside a longer word".
        self.keywords = []
        for keyword, weight in config["link_keywords"].items():
            regex = re.compile(r"(?<![a-z0-9])" + re.escape(keyword.lower()) + r"(?![a-z0-9])")
            self.keywords.append((regex, float(weight)))

        self.bad_link_patterns = []
        for pattern in config["bad_link_regex"]:
            self.bad_link_patterns.append(re.compile(pattern, re.IGNORECASE))

        self.long_anchor_words = config["crawl"].get("long_anchor_words", 8)
        self.school_name_bonus = config["crawl"].get("school_name_bonus", 8)

    def is_bad(self, url):
        """True if the URL matches bad_link_regex (PDFs, news, login pages, social media...)."""
        for regex in self.bad_link_patterns:
            if regex.search(url):
                return True
        return False

    def score(self, link_text, url, school_words=()):
        """How promising is this link? Higher = visit sooner."""
        text = norm_ws(link_text).lower()
        parts = urlparse(url)
        # "/about/deans-office" -> " about deans office" so keywords can match.
        path_text = re.sub(r"[-_/.+%]+", " ", unquote(parts.path + " " + parts.query).lower())

        text_score = 0.0
        for regex, weight in self.keywords:
            if regex.search(text):
                text_score += weight
        path_score = 0.0
        for regex, weight in self.keywords:
            if regex.search(path_text):
                path_score += weight
        total = text_score + PATH_WEIGHT * path_score

        if len(text.split()) > self.long_anchor_words and total > 0:
            total *= LONG_ANCHOR_FACTOR      # a headline/teaser, not a menu item

        if school_words:
            hits = 0
            for word in school_words:
                if re.search(r"\b" + re.escape(word) + r"\b", text):
                    hits += 1
            needed = max(2, (len(school_words) + 1) // 2)    # at least half, and at least 2
            if hits >= needed:
                total += self.school_name_bonus
        return total

    def links(self, soup, page_url, school_words=()):
        """All usable links on a page as a list of (absolute_url, score, short_text)."""
        results = []
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"].strip()
            if not href or href.startswith("#"):
                continue
            if re.match(r"^(mailto|tel|javascript|data):", href, re.IGNORECASE):
                continue
            url = normalize_url(urljoin(page_url, href))      # make relative links absolute
            if not url or self.is_bad(url):
                continue
            # Use the visible text plus the title/aria-label attributes (icons often have
            # no visible text but say "Leadership" in aria-label).
            text = " ".join([anchor.get_text(" "), anchor.get("title", "") or "",
                             anchor.get("aria-label", "") or ""])
            results.append((url, self.score(text, url, school_words), norm_ws(text)[:80]))
        return results
