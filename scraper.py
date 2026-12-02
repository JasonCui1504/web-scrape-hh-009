#!/usr/bin/env python3
"""
Medical-school contact finder.

Crawls US medical school websites (public pages only, robots.txt honored) and
extracts people who hold education / curriculum / ed-tech / operations roles,
plus general school leadership. All rules live in config.yaml.

Quick start:
    python scraper.py --schools schools.csv --contact you@example.edu --n 10 --seed 3
    python scraper.py --explain "Associate Dean for Undergraduate Medical Education"
    python scraper.py --schools schools.csv --dry-run --n 5

Dependencies: requests, beautifulsoup4, lxml, pyyaml (Playwright optional via --js,
openpyxl optional for the .xlsx export).
"""
from __future__ import annotations

import argparse
import copy
import csv
import datetime as _dt
import heapq
import itertools
import logging
import os
import random
import re
import shutil
import sys
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from urllib import robotparser
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse, urlunparse

import requests
import yaml
from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import CData, Comment, Declaration, Doctype, ProcessingInstruction

__version__ = "1.0.0"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(HERE, "config.yaml")
log = logging.getLogger("scraper")

CONF_ORDER = {"low": 0, "medium": 1, "high": 2}

ALL_COLUMNS = [
    "school", "state", "degree", "name", "credentials", "title", "role_category",
    "priority", "email", "email_source", "office_email", "phone", "profile_url",
    "confidence", "source_url", "school_url", "date_pulled",
]
REPORT_COLUMNS = [
    "name", "state", "degree", "url", "alt_url", "status", "n_contacts",
    "n_priority1", "pages_fetched", "office_emails", "notes",
]
STATUSES = ["ok", "partial", "no_contacts", "no_url", "error"]

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


class ConfigError(Exception):
    pass


def deep_merge(base, over):
    """Recursively merge dict `over` onto `base` (lists/scalars replace)."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_yaml(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def load_config(path=None, profile=None, overrides=None):
    """Load the shipped config.yaml, overlay `path` (if a different file),
    then the named profile, then CLI overrides; validate and return."""
    cfg = _read_yaml(DEFAULT_CONFIG_PATH)
    if path and os.path.abspath(path) != os.path.abspath(DEFAULT_CONFIG_PATH):
        cfg = deep_merge(cfg, _read_yaml(path))
    if profile:
        profiles = cfg.get("profiles") or {}
        if profile not in profiles:
            raise ConfigError(f"unknown profile '{profile}'. Available: {', '.join(profiles) or '(none)'}")
        cfg = deep_merge(cfg, profiles[profile] or {})
        cfg["_profile"] = profile
    if overrides:
        cfg = deep_merge(cfg, overrides)
    validate_config(cfg)
    return cfg


def validate_config(cfg):
    errs = []

    def typed(key, typ, parent=cfg, label=None):
        label = label or key
        if key not in parent:
            errs.append(f"missing key: {label}")
            return None
        if not isinstance(parent[key], typ):
            errs.append(f"{label}: expected {typ.__name__ if isinstance(typ, type) else typ}, got {type(parent[key]).__name__}")
            return None
        return parent[key]

    def regexes(lst, label):
        for i, p in enumerate(lst or []):
            if not isinstance(p, str):
                errs.append(f"{label}[{i}]: must be a string")
                continue
            try:
                re.compile(p, re.I)
            except re.error as e:
                errs.append(f"{label}[{i}] bad regex {p!r}: {e}")

    for key in ("leadership_words", "title_words", "exclude_regex", "keep_regex", "non_title_regex",
                "non_name_words", "credentials", "generic_email_regex", "bad_link_regex", "probe_paths",
                "context_exclude_regex", "section_probe_paths"):
        typed(key, list)
    for key in ("leadership_words", "title_words", "exclude_regex", "keep_regex", "non_title_regex",
                "generic_email_regex", "bad_link_regex", "context_exclude_regex"):
        regexes(cfg.get(key), key)
    for key in ("non_name_words", "credentials"):
        for i, w in enumerate(cfg.get(key) or []):
            if not isinstance(w, str):
                errs.append(f"{key}[{i}]: {w!r} must be a string (quote YAML words like on/off/yes/no)")
    for i, p in enumerate((cfg.get("probe_paths") or []) + (cfg.get("section_probe_paths") or [])):
        if not isinstance(p, str) or not p.startswith("/"):
            errs.append(f"probe_paths[{i}]: must be a string starting with '/'")

    cats = typed("role_categories", list)
    if cats is not None:
        if not cats:
            errs.append("role_categories: must not be empty")
        names = set()
        for i, c in enumerate(cats):
            lab = f"role_categories[{i}]"
            if not isinstance(c, dict):
                errs.append(f"{lab}: must be a mapping")
                continue
            n = c.get("name")
            if not isinstance(n, str) or not n:
                errs.append(f"{lab}.name: required string")
            elif n in names:
                errs.append(f"{lab}.name: duplicate '{n}'")
            names.add(n)
            if not isinstance(c.get("priority"), int) or isinstance(c.get("priority"), bool) or c.get("priority") < 1:
                errs.append(f"{lab}.priority: required integer >= 1")
            inc = c.get("include_regex")
            if not isinstance(inc, list) or not inc:
                errs.append(f"{lab}.include_regex: required non-empty list")
            else:
                regexes(inc, f"{lab}.include_regex")
            if "require_leadership_word" in c and not isinstance(c["require_leadership_word"], bool):
                errs.append(f"{lab}.require_leadership_word: must be true/false")

    lk = typed("link_keywords", dict)
    if lk:
        for k, v in lk.items():
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                errs.append(f"link_keywords['{k}']: score must be a number")

    crawl = typed("crawl", dict)
    if crawl is not None:
        for k, t, lo in (("max_pages", int, 1), ("max_depth", int, 0), ("workers", int, 1),
                         ("delay_seconds", (int, float), 0), ("timeout", (int, float), 1),
                         ("min_link_score", (int, float), None), ("probe_score", (int, float), None),
                         ("max_crawl_delay", (int, float), 0), ("js_text_threshold", int, 0),
                         ("max_page_bytes", int, 10000)):
            v = crawl.get(k)
            if v is None or isinstance(v, bool) or not isinstance(v, t):
                errs.append(f"crawl.{k}: required number")
            elif lo is not None and v < lo:
                errs.append(f"crawl.{k}: must be >= {lo}")
        if not isinstance(crawl.get("respect_robots"), bool):
            errs.append("crawl.respect_robots: must be true/false")
        ua = crawl.get("user_agent")
        if not isinstance(ua, str) or "{contact}" not in ua:
            errs.append("crawl.user_agent: required string containing '{contact}'")

    ex = typed("extraction", dict)
    if ex is not None:
        for k in ("title_only_max_priority", "max_titles_per_person", "max_block_chars"):
            if not isinstance(ex.get(k), int) or isinstance(ex.get(k), bool):
                errs.append(f"extraction.{k}: required integer")
        if not isinstance(ex.get("emit_title_only_rows"), bool):
            errs.append("extraction.emit_title_only_rows: must be true/false")

    out = typed("output", dict)
    if out is not None:
        cols = out.get("columns")
        if not isinstance(cols, list) or not cols:
            errs.append("output.columns: required non-empty list")
        else:
            bad = [c for c in cols if c not in ALL_COLUMNS]
            if bad:
                errs.append(f"output.columns: unknown {bad}; allowed: {ALL_COLUMNS}")
        pr = out.get("priorities")
        if not isinstance(pr, list) or not pr or not all(isinstance(x, int) and not isinstance(x, bool) for x in pr):
            errs.append("output.priorities: required non-empty list of integers")
        if out.get("min_confidence") not in CONF_ORDER:
            errs.append(f"output.min_confidence: one of {list(CONF_ORDER)}")
        if out.get("row_mode") not in ("person", "person_title"):
            errs.append("output.row_mode: 'person' or 'person_title'")
        if not isinstance(out.get("dir"), str):
            errs.append("output.dir: required string")

    s = typed("search", dict)
    if s is not None:
        for k in ("engine_url", "resolve_query", "fallback_query"):
            if not isinstance(s.get(k), str):
                errs.append(f"search.{k}: required string")
        if not isinstance(s.get("aggregator_domains"), list):
            errs.append("search.aggregator_domains: required list")
        if not isinstance(s.get("fallback_results"), int):
            errs.append("search.fallback_results: required integer")
        if not isinstance(s.get("enabled"), bool):
            errs.append("search.enabled: must be true/false")

    inf = typed("infer_emails", dict)
    if inf is not None:
        if not isinstance(inf.get("enabled"), bool):
            errs.append("infer_emails.enabled: must be true/false")
        if not isinstance(inf.get("min_examples"), int):
            errs.append("infer_emails.min_examples: required integer")

    if "profiles" in cfg and not isinstance(cfg["profiles"], dict):
        errs.append("profiles: must be a mapping of name -> overrides")
    if errs:
        raise ConfigError("config validation failed:\n  - " + "\n  - ".join(errs))


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #

SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "object", "embed", "head",
             "meta", "link", "select", "option", "input", "textarea", "button", "canvas", "video",
             "audio", "map", "math"}
BLOCK_TAGS = {"address", "article", "aside", "blockquote", "dd", "details", "dialog", "div", "dl",
              "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
              "h5", "h6", "header", "hgroup", "li", "main", "nav", "ol", "p", "pre", "section",
              "summary", "table", "tbody", "thead", "tfoot", "tr", "td", "th", "ul", "caption",
              "body", "html", "center", "picture"}
NO_ADJ_BREAK = {"sup", "sub", "small", "abbr", "wbr", "img"}
FIELD_CLASS_RE = re.compile(
    r"(?:^|[-_\s])(?:name|title|position|role|job|jobtitle|email|e-mail|phone|tel|dept|department|"
    r"credentials?|degree|subtitle|designation|org)(?:$|[-_\s])", re.I)
_STRING_SKIP = (Comment, CData, Declaration, Doctype, ProcessingInstruction)


def norm_ws(s):
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ").replace("​", "")).strip()


def _is_blockish(tag):
    if tag.name in BLOCK_TAGS:
        return True
    cls = tag.get("class")
    if cls:
        cls = " ".join(cls) if isinstance(cls, list) else str(cls)
        if FIELD_CLASS_RE.search(cls):
            return True
    return False


def _walk(node, parts):
    prev_tag = None
    for c in node.children:
        if isinstance(c, Tag):
            n = c.name
            if n in SKIP_TAGS:
                continue
            if n in ("br", "hr"):
                parts.append("\x00")
                prev_tag = None
                continue
            if _is_blockish(c):
                parts.append("\x00")
                _walk(c, parts)
                parts.append("\x00")
                prev_tag = None
            else:
                # Two inline tags touching with no whitespace between them are
                # almost always laid out as separate lines via CSS.
                if prev_tag is not None and n not in NO_ADJ_BREAK and prev_tag.name not in NO_ADJ_BREAK:
                    parts.append("\x00")
                _walk(c, parts)
                prev_tag = c
        elif isinstance(c, NavigableString):
            if isinstance(c, _STRING_SKIP):
                continue
            s = str(c)
            parts.append(s)
            if s.strip():
                prev_tag = None


def text_lines(el):
    """Visible text of `el` split into display lines (block/br boundaries)."""
    if el is None:
        return []
    if isinstance(el, NavigableString):
        t = norm_ws(str(el))
        return [t] if t and not isinstance(el, _STRING_SKIP) else []
    parts = []
    if _is_blockish(el):
        parts.append("\x00")
    _walk(el, parts)
    return [x for x in (norm_ws(p) for p in "".join(parts).split("\x00")) if x]


EMAIL_RE = re.compile(r"(?<![\w.+-])([A-Za-z0-9][A-Za-z0-9._%+\-]*@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,24})(?![\w-])")
BAD_EMAIL_TLD = re.compile(r"\.(png|jpe?g|gif|svg|webp|css|js)$", re.I)
PHONE_RE = re.compile(r"(?<![\d\-])(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?(\d{3})[\s.\-](\d{4})(?![\d])")
_AT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*", re.I)
_DOT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*", re.I)
_WORD_AT_RE = re.compile(r"\b([A-Za-z0-9][\w.+-]*)\s+at\s+([A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)+)\b", re.I)


def deobfuscate(text):
    t = _AT_RE.sub("@", text)
    t = _DOT_RE.sub(".", t)

    def word(m):
        dom = re.sub(r"\s+dot\s+", ".", m.group(2), flags=re.I)
        if re.search(r"\.(edu|org|com|net|gov|us)$", dom, re.I):
            return m.group(1) + "@" + dom
        return m.group(0)

    return _WORD_AT_RE.sub(word, t)


def emails_in_text(text):
    out = []
    for m in EMAIL_RE.finditer(deobfuscate(text or "")):
        e = m.group(1).strip(".").lower()
        if not BAD_EMAIL_TLD.search(e) and e not in out:
            out.append(e)
    return out


def extract_emails(el):
    """Emails in mailto links and visible text (incl. [at]/[dot] obfuscation)."""
    out = []
    if el is None:
        return out
    if isinstance(el, NavigableString):
        return emails_in_text(str(el))
    anchors = [el] if el.name == "a" else []
    anchors += el.find_all("a", href=True)
    for a in anchors:
        href = (a.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            addr = unquote(href[7:]).split("?")[0]
            for e in emails_in_text(addr):
                if e not in out:
                    out.append(e)
    for e in emails_in_text(" \n ".join(text_lines(el))):
        if e not in out:
            out.append(e)
    return out


def extract_phones(el):
    out = []
    if el is None:
        return out
    if isinstance(el, Tag):
        anchors = ([el] if el.name == "a" else []) + el.find_all("a", href=True)
        for a in anchors:
            href = (a.get("href") or "").strip()
            if href.lower().startswith("tel:"):
                m = PHONE_RE.search(unquote(href[4:]))
                if m:
                    p = f"({m.group(1)}) {m.group(2)}-{m.group(3)}"
                    if p not in out:
                        out.append(p)
        lines = text_lines(el)
    else:
        lines = text_lines(el)
    for line in lines:
        for m in PHONE_RE.finditer(line):
            before = line[max(0, m.start() - 12):m.start()].lower()
            if "fax" in before:
                continue
            p = f"({m.group(1)}) {m.group(2)}-{m.group(3)}"
            if p not in out:
                out.append(p)
    return out


def name_tokens(name):
    toks = [re.sub(r"[^a-z]", "", t.lower()) for t in re.split(r"\s+", name or "")]
    return [t for t in toks if t and t not in ("jr", "sr", "ii", "iii", "iv")]


def name_key(name):
    toks = name_tokens(name)
    full = [t for t in toks if len(t) > 1] or toks
    if not full:
        return ""
    return f"{full[0]}|{full[-1]}"


def email_matches_name(local, name):
    toks = [t for t in name_tokens(name)]
    if len(toks) < 2:
        return False
    first = toks[0] if len(toks[0]) > 1 or len(toks) < 3 else toks[1]
    raw_last = re.split(r"\s+", name.strip())[-1]
    lasts = {toks[-1]} | {re.sub(r"[^a-z]", "", p.lower()) for p in re.split(r"[-']", raw_last)}
    lasts = {x for x in lasts if len(x) >= 2}
    loc = re.sub(r"[^a-z]", "", (local or "").lower())
    if not loc:
        return False
    for last in lasts:
        if last in loc:
            rest = loc.replace(last, "", 1)
            if not rest:
                return True
            if first and (first in rest or rest[0] == first[0] or rest[-1] == first[0]):
                return True
    if first and len(first) >= 3 and loc.startswith(first):
        rest = loc[len(first):]
        if rest and any(last.startswith(rest) for last in lasts):
            return True
    return False


def registrable(host):
    host = (host or "").lower().split(":")[0].strip(".")
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in {"co.uk", "ac.uk", "org.uk", "com.au", "edu.au", "k12.us"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def host_in(host, families):
    host = (host or "").lower().split(":")[0]
    return any(host == f or host.endswith("." + f) for f in families)


_TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|_ga)", re.I)


def normalize_url(url):
    try:
        p = urlparse(url.strip())
    except Exception:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    netloc = p.netloc.lower()
    if netloc.endswith(":80") and p.scheme == "http":
        netloc = netloc[:-3]
    if netloc.endswith(":443") and p.scheme == "https":
        netloc = netloc[:-4]
    path = re.sub(r"/{2,}", "/", p.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    q = "&".join(x for x in p.query.split("&") if x and not _TRACKING.match(x))
    return urlunparse((p.scheme, netloc, path, "", q, ""))


# --------------------------------------------------------------------------- #
# Rules: classification, name / title recognition
# --------------------------------------------------------------------------- #

HONORIFIC_RE = re.compile(r"^(?:(?:dr|prof|professor|mr|mrs|ms|mx|miss|rev|sir|dame)\.?\s+)+", re.I)
LABEL_RE = re.compile(r"^(?:name|contact|title|position|role|job title|director|lead)\s*:\s*", re.I)
SUFFIX_RE = re.compile(r"^(?:jr|sr|ii|iii|iv|v)\.?$", re.I)
PARTICLES = {"de", "del", "della", "der", "di", "da", "dos", "das", "du", "la", "le", "van", "von", "bin",
             "ben", "al", "el", "y", "e", "st", "st.", "ter", "ten", "den", "mac"}
NAME_TOKEN_RE = re.compile(r"^[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’\-\.]*$")
GENERIC_CRED_RE = re.compile(r"^[A-Z][A-Za-z]{0,3}[A-Z][A-Za-z]{0,4}(?:-[A-Z]{1,3})?$")
SENTENCE_RE = re.compile(
    r"\b(?:is|was|were|are|will|has|have|had|serves|served|joined|joins|leads|led|oversees|said|says|"
    r"please|you|your|we|our|named|appointed|announces?|welcomes?|congratulat\w*|click|visit|learn|"
    r"read|view|meet|my|he|she|his|her|they|their)\b", re.I)
CONNECT_END = re.compile(r"(?:\b(?:of|for|and|in|&)|[,:\-–—])$", re.I)
CONNECT_START = re.compile(r"^(?:of|for|and|in|&)\b", re.I)
SEP_RE = re.compile(r"\s+[-–—|•·]\s+|\s*[–—|•·]\s*|:\s+|\t+")
OFFICE_PHRASE_RE = re.compile(r"\b(?:office|offices)\s+(?:of|for)\s+(?:the\s+)?[A-Za-z&' ]+", re.I)
LEADING_CRED_RE = None  # built per Rules (depends on credentials list)
NON_NAME_SUFFIX_RE = re.compile(r"(?:tion|tions|sion|sions|ment|ments|ness|ship|ships|ology|ologies|ities|ics|ance|ances|ives|ists|ings)$", re.I)
PROFILE_LINK_RE = re.compile(r"\b(?:profile|bio|biography|read more|learn more|more info|full bio|view|details)\b", re.I)


@dataclass
class Classification:
    category: str = ""
    priority: int = 0
    matched: str = ""
    excluded_by: str = ""
    kept_by: str = ""
    leadership_word: str = ""

    @property
    def ok(self):
        return bool(self.category) and not self.excluded_by


class Rules:
    """Compiled version of the config's classification and recognition rules."""

    def __init__(self, cfg):
        self.cfg = cfg
        I = re.I

        def wrap(p):
            return re.compile(r"(?<![A-Za-z])(?:" + p + r")(?![A-Za-z])", I)

        self.leader = [(p, wrap(p)) for p in cfg["leadership_words"]]
        self.title_words = [(p, wrap(p)) for p in list(cfg["title_words"]) + list(cfg["leadership_words"])]
        self.exclude = [(p, re.compile(p, I)) for p in cfg["exclude_regex"]]
        self.keep = [(p, re.compile(p, I)) for p in cfg["keep_regex"]]
        self.non_title = [(p, re.compile(p, I)) for p in cfg["non_title_regex"]]
        self.context_exclude = [(p, re.compile(p, I)) for p in cfg["context_exclude_regex"]]
        self.generic_email = [re.compile(p, I) for p in cfg["generic_email_regex"]]
        self.non_name = {w.lower() for w in cfg["non_name_words"]}
        self.creds = {c.replace(".", "") for c in cfg["credentials"]}
        self.categories = []
        for c in sorted(cfg["role_categories"], key=lambda c: c["priority"]):
            self.categories.append({
                "name": c["name"], "priority": c["priority"],
                "require": bool(c.get("require_leadership_word", False)),
                "include": [(p, re.compile(p, I)) for p in c["include_regex"]],
            })
        ex = cfg["extraction"]
        self.title_only_max_priority = ex["title_only_max_priority"]
        self.max_titles = ex["max_titles_per_person"]
        self.max_block_chars = ex["max_block_chars"]
        self.emit_title_only = ex["emit_title_only_rows"]
        self._cache_title = {}
        self._cache_name = {}

    # ---- classification ---------------------------------------------------
    def classify(self, title):
        t = norm_ws(title)
        res = Classification()
        for p, rx in self.leader:
            if rx.search(t):
                res.leadership_word = p
                break
        for p, rx in self.keep:
            if rx.search(t):
                res.kept_by = p
                break
        if not res.kept_by:
            for p, rx in self.exclude:
                if rx.search(t):
                    res.excluded_by = p
                    return res
        for cat in self.categories:
            if cat["require"] and not res.leadership_word:
                continue
            for p, rx in cat["include"]:
                if rx.search(t):
                    res.category, res.priority, res.matched = cat["name"], cat["priority"], p
                    return res
        return res

    def matches_target(self, text, max_priority=4):
        for cat in self.categories:
            if cat["priority"] > max_priority:
                continue
            if any(rx.search(text) for _, rx in cat["include"]):
                return True
        return False

    def explain(self, title):
        t = norm_ws(title)
        out = [f"Title: {t!r}"]
        looks = self.is_title(t)
        out.append(f"  looks like a job title to the extractor: {'yes' if looks else 'NO'}"
                   + ("" if looks else " (needs a title/leadership word, <=20 words, not a sentence, not non_title_regex)"))
        for p, rx in self.non_title:
            if rx.search(t):
                out.append(f"    non_title_regex matched: {p}")
        c = self.classify(t)
        out.append(f"  leadership word: {c.leadership_word or '(none)'}")
        if c.kept_by:
            out.append(f"  keep_regex matched (exclusions bypassed): {c.kept_by}")
        if c.excluded_by:
            out.append(f"  EXCLUDED by exclude_regex: {c.excluded_by}")
            out.append("  RESULT: dropped")
            return "\n".join(out)
        for cat in self.categories:
            hits = [p for p, rx in cat["include"] if rx.search(t)]
            req = " (requires leadership word)" if cat["require"] else ""
            if hits and cat["require"] and not c.leadership_word:
                out.append(f"  [{cat['priority']}] {cat['name']}{req}: include matched {hits} but no leadership word -> skipped")
            elif hits:
                out.append(f"  [{cat['priority']}] {cat['name']}{req}: matched {hits}")
            else:
                out.append(f"  [{cat['priority']}] {cat['name']}{req}: no match")
        if c.category:
            out.append(f"  RESULT: {c.category} (priority {c.priority}) via {c.matched!r}")
        else:
            out.append("  RESULT: no category -> dropped")
        return "\n".join(out)

    # ---- recognition ------------------------------------------------------
    def is_title(self, text):
        t = norm_ws(text)
        if t in self._cache_title:
            return self._cache_title[t]
        r = self._is_title(t)
        if len(self._cache_title) < 50000:
            self._cache_title[t] = r
        return r

    def _is_title(self, t):
        t = t.replace("\u2019", "'").replace("\u2018", "'")
        if not t or len(t) > 170 or len(t.split()) > 20:
            return False
        if "@" in t or re.search(r"https?://|www\.|\b[\w-]+\.(?:edu|org|com|gov)\b", t, re.I) or PHONE_RE.search(t):
            return False
        # the role word must sit outside an "Office of the X" phrase
        core = OFFICE_PHRASE_RE.sub(" ", t)
        if not any(rx.search(core) for _, rx in self.title_words):
            return False
        if any(rx.search(t) for _, rx in self.non_title):
            return False
        if SENTENCE_RE.search(t):
            return False
        if t.endswith((".", "!", "?")) and len(t.split()) > 6 and not re.search(r"\b(?:Jr|Inc|St)\.$", t):
            return False
        return True

    def is_credential(self, tok, generic=True):
        t = tok.strip().strip(",;")
        nodot = t.replace(".", "")
        if nodot in self.creds:
            return True
        return generic and bool(GENERIC_CRED_RE.match(nodot)) and len(nodot) <= 9

    def parse_name(self, text):
        """Return (name, [credentials]) if `text` is a person name, else None."""
        key = norm_ws(text)
        if key in self._cache_name:
            return self._cache_name[key]
        r = self._parse_name(key)
        if len(self._cache_name) < 50000:
            self._cache_name[key] = r
        return r

    def _parse_name(self, t):
        t = LABEL_RE.sub("", t).strip(" ,;:-–—|•·*")
        if not t or len(t) > 90 or re.search(r"\d|@|/|https?:", t):
            return None
        t = re.sub(r"\([^)]*\)|\"[^\"]*\"|“[^”]*”|‘[^’]*’", " ", t)
        t = norm_ws(t)
        t = HONORIFIC_RE.sub("", t).strip()
        parts = [p.strip() for p in t.split(",") if p.strip()]
        if not parts:
            return None
        name_part, rest = parts[0], parts[1:]
        creds, suffix = [], []
        if rest and not self.is_credential(rest[0].split()[0]) and not SUFFIX_RE.match(rest[0]):
            # "Last, First [Middle], MD"
            if len(name_part.split()) <= 2 and 1 <= len(rest[0].split()) <= 3 and all(
                    SUFFIX_RE.match(r) or all(self.is_credential(x) for x in r.split()) for r in rest[1:]):
                name_part, rest = rest[0] + " " + name_part, rest[1:]
            else:
                return None
        for r in rest:
            if SUFFIX_RE.match(r):
                suffix.append(r)
            elif all(self.is_credential(x) for x in r.split()):
                creds.extend(x.strip() for x in r.split())
            else:
                return None
        tokens = name_part.split()
        while tokens and self.is_credential(tokens[-1], generic=False):
            creds.insert(0, tokens.pop())
        while tokens and SUFFIX_RE.match(tokens[-1]):
            suffix.insert(0, tokens.pop())
        if not 2 <= len(tokens) <= 5:
            return None
        letters = [tk for tk in tokens if len(tk.strip(".")) > 1]
        if letters and all(tk.isupper() for tk in letters):
            tokens = [tk.capitalize() if len(tk.strip(".")) > 1 else tk for tk in tokens]
            tokens = [re.sub(r"(?<=[-'’])([a-z])", lambda m: m.group(1).upper(), tk) for tk in tokens]
        for i, tk in enumerate(tokens):
            low = tk.lower()
            if low in PARTICLES and 0 < i < len(tokens) - 1:
                continue
            if not NAME_TOKEN_RE.match(tk):
                return None
            core = low.strip(".’'")
            if len(core) <= 1:
                continue
            if core in self.non_name or core.rstrip("s") in self.non_name and len(core) > 4:
                return None
            if len(core) >= 7 and NON_NAME_SUFFIX_RE.search(core):
                return None
            if len(core) > 1 and re.search(r"[A-Z]{2,}", tk) and not re.match(r"^(?:Mc|Mac|O'|D')", tk):
                return None  # acronyms like "UME", "MD"
        if sum(1 for tk in tokens if len(tk.strip(".")) > 1) < 2:
            return None
        if len(tokens[-1].strip(".")) < 2:
            return None
        return " ".join(tokens + suffix), creds

    def parse_oneliner(self, text):
        """'Name, MD - Title', 'Title: Name', 'Name, MD, Title', 'Name (Title)'."""
        t = norm_ws(text)
        if len(t) > 230 or len(t) < 5:
            return None
        for m in SEP_RE.finditer(t):
            left, right = t[:m.start()].strip(" ,"), t[m.end():].strip(" ,")
            if not left or not right:
                continue
            n = self.parse_name(left)
            if n and self.is_title(right):
                return n[0], n[1], right
            n = self.parse_name(right)
            if n and self.is_title(left):
                return n[0], n[1], left
        m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", t)
        if m:
            n = self.parse_name(m.group(1))
            if n and self.is_title(m.group(2)):
                return n[0], n[1], m.group(2).strip()
        parts = [p.strip() for p in t.split(",")]
        if len(parts) >= 2:
            for k in range(len(parts) - 1, 0, -1):
                n = self.parse_name(", ".join(parts[:k]))
                if n:
                    rest = ", ".join(parts[k:])
                    if self.is_title(rest):
                        return n[0], n[1], rest
                    break
            for k in range(1, len(parts)):
                head = ", ".join(parts[:k])
                if self.is_title(head):
                    n = self.parse_name(", ".join(parts[k:]))
                    if n:
                        return n[0], n[1], head
        return None

    def is_generic_email(self, email):
        local = email.split("@")[0]
        return any(rx.search(local) for rx in self.generic_email)


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #


@dataclass
class TitleInfo:
    title: str
    category: str
    priority: int
    anchored: bool = True   # name and title found in the same person block
    matched: str = ""


@dataclass
class Person:
    name: str
    credentials: list = field(default_factory=list)
    titles: list = field(default_factory=list)          # list[TitleInfo]
    email: str = ""
    email_source: str = ""
    office_email: str = ""
    phone: str = ""
    profile_url: str = ""
    source_url: str = ""


@dataclass
class PageResult:
    url: str
    people: list
    emails: list
    office_emails: list
    text_len: int = 0
    js_shell: bool = False
    title: str = ""
    skipped_context: str = ""


CHROME_CLASS_RE = re.compile(
    r"^(?:breadcrumbs?|menu|main-menu|mega-?menu|navbar|navigation|site-nav|skip-link|skip-links|sr-only|"
    r"visually-hidden|screen-reader-text|element-invisible|offcanvas|mobile-menu|nav|global-nav|utility-nav)$", re.I)


def _wrap_br_runs(soup):
    """Wrap each <br>-separated run of inline content in its own <span> so it can
    act as an element (lets 'Name<br>Title<br>Name<br>Title' be paired)."""
    for parent in list(soup.find_all(lambda t: t.find("br", recursive=False) is not None)):
        runs, cur = [], []
        for c in list(parent.children):
            if isinstance(c, Tag) and (c.name in ("br", "hr") or _is_blockish(c)):
                runs.append(cur)
                cur = []
            else:
                cur.append(c)
        runs.append(cur)
        for run in runs:
            meaningful = [c for c in run if (isinstance(c, Tag) and c.name not in SKIP_TAGS and c.get_text(strip=True))
                          or (isinstance(c, NavigableString) and not isinstance(c, _STRING_SKIP) and c.strip())]
            if not meaningful:
                continue
            if len(meaningful) == 1 and isinstance(meaningful[0], Tag) and len(run) <= 3:
                continue
            span = soup.new_tag("span")
            span["data-line"] = "1"
            run[0].insert_before(span)
            for c in run:
                span.append(c.extract())


def strip_chrome(soup):
    for t in soup.find_all(list(SKIP_TAGS)):
        t.decompose()
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for t in soup.find_all(["nav"]):
        t.decompose()
    for t in soup.find_all(attrs={"role": re.compile(r"^(navigation|banner|contentinfo|menubar|search)$", re.I)}):
        if t.find_parent(["main", "article"]) is None:
            t.decompose()
    for t in soup.find_all(["header", "footer"]):
        if t.find_parent(["main", "article"]) is None and not t.find_parent(class_=re.compile("profile|person|bio", re.I)):
            t.decompose()
    for t in soup.find_all(class_=True):
        if getattr(t, "decomposed", False) or t.attrs is None:
            continue
        cls = t.get("class") or []
        if any(CHROME_CLASS_RE.match(c) for c in cls):
            t.decompose()


class Extractor:
    def __init__(self, rules):
        self.r = rules

    # -- public ----------------------------------------------------------------
    def extract(self, html, url):
        soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, "lxml")
        page_title = norm_ws(soup.title.get_text()) if soup.title else ""
        ctx_hit = next((p for p, rx in self.r.context_exclude if rx.search(urlparse(url).path) or rx.search(page_title)), "")
        if ctx_hit:
            return PageResult(url=url, people=[], emails=[], office_emails=[], text_len=0, title=page_title,
                              skipped_context=ctx_hit)
        page_emails = extract_emails(soup)
        raw_scripts = len(soup.find_all("script"))
        strip_chrome(soup)
        _wrap_br_runs(soup)
        body = soup.body or soup
        text_len = len(norm_ws(body.get_text(" ")))
        js_shell = text_len < self.r.cfg["crawl"]["js_text_threshold"] and raw_scripts >= 2
        st = _PageState(self.r, soup, url)
        people = st.run()
        assigned_names = [p.name for p in people if p.name]
        office = [e for e in page_emails if self.r.is_generic_email(e)
                  and not any(email_matches_name(e.split("@")[0], n) for n in assigned_names)]
        # second chance: page-level email whose local part matches the person's name
        for p in people:
            if p.name and not p.email:
                for e in page_emails:
                    if email_matches_name(e.split("@")[0], p.name):
                        p.email, p.email_source = e, "listed"
                        break
        return PageResult(url=url, people=people, emails=page_emails, office_emails=office,
                          text_len=text_len, js_shell=js_shell, title=page_title)


class _PageState:
    def __init__(self, rules, soup, url):
        self.r = rules
        self.soup = soup
        self.url = url
        self._lc = {}
        self._tc = {}
        self.link_texts = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href and not href.startswith("#") and not re.match(r"^(mailto|tel|javascript):", href, re.I):
                t = norm_ws(a.get_text(" "))
                if t:
                    self.link_texts.add(t)

    def lines(self, el):
        k = id(el)
        v = self._lc.get(k)
        if v is None:
            v = text_lines(el)
            self._lc[k] = v
        return v

    def flat(self, el):
        k = id(el)
        v = self._tc.get(k)
        if v is None:
            v = norm_ws(el.get_text(" ")) if isinstance(el, Tag) else norm_ws(str(el))
            self._tc[k] = v
        return v

    def _top(self, el):
        txt = self.flat(el)
        while el.parent is not None and el.parent.name not in ("body", "html", "[document]", "main") \
                and self.flat(el.parent) == txt:
            el = el.parent
        return el

    def _nearest_block(self, el):
        if _is_blockish(el):
            return el
        p = el.parent
        while p is not None and not _is_blockish(p):
            p = p.parent
        return p

    def run(self):
        r = self.r
        ne = OrderedDict()          # id -> (el, info)
        titles_el = OrderedDict()   # id -> (el, text)
        for el in self.soup.find_all(True):
            if el.name in SKIP_TAGS or el.name in ("html", "body", "head", "[document]"):
                continue
            ft = self.flat(el)
            if not ft or len(ft) > 230:
                continue
            ls = self.lines(el)
            if len(ls) != 1:
                continue
            line = ls[0]
            ol = r.parse_oneliner(line)
            if ol:
                top = self._top(el)
                ne[id(top)] = (top, {"name": ol[0], "creds": ol[1], "title": ol[2], "text": line})
                continue
            nm = r.parse_name(line)
            if nm:
                top = self._top(el)
                blk = self._nearest_block(top)
                if blk is not None and line not in self.lines(blk):
                    continue  # name mentioned inside prose, not a standalone line
                if id(top) not in ne:
                    ne[id(top)] = (top, {"name": nm[0], "creds": nm[1], "title": None, "text": line})
                continue
            if r.is_title(line):
                top = self._top(el)
                titles_el[id(top)] = (top, line)

        # keep outermost name elements only
        ids = set(ne)
        for k in list(ne):
            el = ne[k][0]
            if any(id(a) in ids for a in el.parents):
                del ne[k]
        self.name_count = Counter()
        self.ne_of_ancestor = {}
        for k, (el, info) in ne.items():
            for a in el.parents:
                self.name_count[id(a)] += 1
                self.ne_of_ancestor.setdefault(id(a), k)
            self.name_count[id(el)] += 1
        self.ne_ids = set(ne)

        people, used = [], set()
        person_by_ne = {}
        all_names = [info["name"] for _, info in ne.values()]
        for k, (el, info) in ne.items():
            p = self._person_from_ne(el, info, used, all_names)
            if p:
                people.append(p)
                person_by_ne[k] = p

        # title-anchored pass: target titles that no person block claimed
        for k, (el, text) in titles_el.items():
            if id(el) in used or any(id(a) in used for a in el.parents):
                continue
            if any(id(a) in self.ne_ids for a in el.parents) or k in self.ne_ids:
                continue
            for t in self._titles_from_lines([text]):
                c = r.classify(t)
                if not c.ok or c.priority > r.title_only_max_priority:
                    continue
                owner = None
                for depth, a in enumerate(el.parents):
                    if depth >= 4 or a.name in ("body", "html", "[document]"):
                        break
                    if self.name_count.get(id(a), 0) == 1:
                        owner = person_by_ne.get(self.ne_of_ancestor.get(id(a)))
                        break
                    if self.name_count.get(id(a), 0) > 1:
                        break
                ti = TitleInfo(t, c.category, c.priority, anchored=False, matched=c.matched)
                if owner is not None:
                    if t not in [x.title for x in owner.titles]:
                        owner.titles.append(ti)
                elif r.emit_title_only:
                    blk = el.parent if el.parent is not None else el
                    em = [e for e in extract_emails(blk) if r.is_generic_email(e)]
                    people.append(Person(name="", titles=[ti], office_email=em[0] if em else "",
                                         email_source="office" if em else "", source_url=self.url))
                used.add(id(el))
        return people

    # -- person assembly -------------------------------------------------------
    def _titles_from_lines(self, lines, skip=()):
        r = self.r
        out, i = [], 0
        while i < len(lines):
            line = re.sub(r"^(?:title|position|role|job title)\s*:\s*", "", lines[i], flags=re.I)
            if line in skip or line in self.link_texts or not r.is_title(line) or r.parse_oneliner(line) \
                    or r.parse_name(line):
                i += 1
                continue
            t = self._strip_leading_creds(line)
            if not t:
                i += 1
                continue
            if i + 1 < len(lines) and re.search(r"(?:&|\band|,)$", t) and lines[i + 1] not in skip \
                    and not r.parse_name(lines[i + 1]) and len(lines[i + 1].split()) <= 12:
                t = t + " " + lines[i + 1]
                i += 1
            elif i + 1 < len(lines):
                nxt = lines[i + 1]
                if (nxt not in skip and not r.is_title(nxt) and not r.parse_name(nxt)
                        and len(nxt.split()) <= 10 and not re.search(r"[@\d]", nxt)):
                    if CONNECT_END.search(t) or CONNECT_START.search(nxt):
                        t = re.sub(r"[,:\-–—]\s*$", "", t).strip() + " " + nxt
                        i += 1
                    elif r.matches_target(nxt) and any(rx.search(t.split()[-1]) for _, rx in r.leader):
                        t = t + ", " + nxt
                        i += 1
            t = norm_ws(t).strip(" ,;|")
            if t not in out:
                out.append(t)
            i += 1
        return out

    def _strip_leading_creds(self, line):
        toks = line.split()
        while toks and (self.r.is_credential(toks[0].strip(",;"), generic=False) or re.match(r"^'\d\d$", toks[0])):
            toks.pop(0)
        out = " ".join(toks).lstrip(",;|- ")
        if out != line and not self.r.is_title(out):
            return ""
        return out

    def _segment(self, block):
        """Siblings of `block` that belong to the same person in a flat layout."""
        P = block.parent
        if P is None:
            return []
        items = [c for c in P.children
                 if (isinstance(c, Tag) and c.name not in ("br", "hr") and c.name not in SKIP_TAGS)
                 or (isinstance(c, NavigableString) and not isinstance(c, _STRING_SKIP) and c.strip())]
        idx = next((i for i, c in enumerate(items) if c is block), None)
        if idx is None:
            return []
        labels = []
        for c in items:
            if c is block or (isinstance(c, Tag) and self.name_count.get(id(c), 0) > 0):
                labels.append("N")
            elif any(self.r.is_title(x) for x in self.lines(c)):
                labels.append("T")
            else:
                labels.append("O")
        fol = pre = 0
        for i, lab in enumerate(labels):
            if lab != "N":
                continue
            j = i + 1
            while j < len(labels) and labels[j] == "O":
                j += 1
            if j < len(labels) and labels[j] == "T":
                fol += 1
            j = i - 1
            while j >= 0 and labels[j] == "O":
                j -= 1
            if j >= 0 and labels[j] == "T":
                pre += 1
        if fol >= pre:
            end = next((j for j in range(idx + 1, len(items)) if labels[j] == "N"), len(items))
            return items[idx + 1:end]
        start = next((j for j in range(idx - 1, -1, -1) if labels[j] == "N"), -1) + 1
        while start < idx and labels[start] == "O":
            start += 1          # trailing details of the previous person
        seg = items[start:idx]
        j = idx + 1
        while j < len(items) and labels[j] == "O":
            seg.append(items[j])
            j += 1
        return seg

    def _person_from_ne(self, el, info, used, all_names):
        r = self.r
        name = info["name"]
        skip = {info["text"]}
        block, steps = el, 0
        titles = [info["title"]] if info["title"] else []
        title_block = el if titles else None
        while not titles and steps < 8:
            ts = self._titles_from_lines(self.lines(block), skip)
            if ts:
                titles, title_block = ts, block
                break
            p = block.parent
            if p is None or p.name in ("body", "html", "[document]", "main"):
                break
            if self.name_count.get(id(p), 0) > 1:
                break
            if len(self.flat(p)) > r.max_block_chars:
                break
            block, steps = p, steps + 1
        region = [block]
        anchored = True
        if not titles:
            seg = self._segment(block)
            seg_lines = []
            for s in seg:
                seg_lines.extend(self.lines(s))
            titles = self._titles_from_lines(seg_lines, skip)
            if not titles:
                return None
            region = [block] + seg
            title_block = block
        else:
            # extend the contact region up while still exclusively this person's
            ext = title_block
            for _ in range(3):
                p = ext.parent
                if p is None or p.name in ("body", "html", "[document]", "main") \
                        or self.name_count.get(id(p), 0) > 1 or len(self.flat(p)) > r.max_block_chars:
                    break
                ext = p
            region = [ext]
            if title_block is not None and isinstance(title_block, Tag) and len(self.flat(title_block)) > 700:
                anchored = False
        if len(titles) > r.max_titles:
            anchored = False

        tinfos = []
        for t in titles:
            c = r.classify(t)
            if c.ok:
                tinfos.append(TitleInfo(t, c.category, c.priority, anchored=anchored, matched=c.matched))
        for x in region:
            used.add(id(x))
        if not tinfos:
            return None
        person = Person(name=name, credentials=list(info["creds"]), titles=tinfos, source_url=self.url)

        # emails: only from this person's region
        emails = []
        for x in region:
            for e in extract_emails(x):
                if e not in emails:
                    emails.append(e)
        local = lambda e: e.split("@")[0]
        mine = [e for e in emails if email_matches_name(local(e), name)]
        generic = [e for e in emails if e not in mine and r.is_generic_email(e)]
        others = [e for e in emails if e not in mine and e not in generic
                  and not any(email_matches_name(local(e), n) for n in all_names if n != name)]
        if mine:
            person.email, person.email_source = mine[0], "listed"
        elif len(others) == 1:
            person.email, person.email_source = others[0], "listed"
        if generic:
            person.office_email = generic[0]
        phones = []
        for x in region:
            phones.extend(p for p in extract_phones(x) if p not in phones)
        if phones:
            person.phone = phones[0]
        person.profile_url = self._profile_url(el, region)
        return person

    def _profile_url(self, el, region):
        cands = []
        if isinstance(el, Tag):
            if el.name == "a" and el.get("href"):
                cands.append(el)
            a = el.find_parent("a", href=True)
            if a is not None:
                cands.append(a)
            cands.extend(el.find_all("a", href=True))
        for x in region:
            if isinstance(x, Tag):
                for a in x.find_all("a", href=True):
                    if PROFILE_LINK_RE.search(a.get_text(" ")) or PROFILE_LINK_RE.search(a.get("aria-label", "") or ""):
                        cands.append(a)
        for a in cands:
            href = (a.get("href") or "").strip()
            if not href or href.startswith("#") or re.match(r"^(mailto|tel|javascript):", href, re.I):
                continue
            if re.search(r"linkedin\.com|twitter\.com|x\.com/|facebook\.com|\.(pdf|jpg|png)$", href, re.I):
                continue
            return urljoin(self.url, href)
        return ""


# --------------------------------------------------------------------------- #
# Link discovery
# --------------------------------------------------------------------------- #


class LinkScorer:
    def __init__(self, cfg):
        self.kw = [(re.compile(r"(?<![a-z0-9])" + re.escape(k.lower()) + r"(?![a-z0-9])"), float(v))
                   for k, v in cfg["link_keywords"].items()]
        self.bad = [re.compile(p, re.I) for p in cfg["bad_link_regex"]]
        self.long_anchor_words = cfg["crawl"].get("long_anchor_words", 8)
        self.school_name_bonus = cfg["crawl"].get("school_name_bonus", 8)

    def is_bad(self, url):
        return any(rx.search(url) for rx in self.bad)

    def score(self, text, url, school_words=()):
        text = norm_ws(text).lower()
        p = urlparse(url)
        path = re.sub(r"[-_/.+%]+", " ", unquote(p.path + " " + p.query).lower())
        s = sum(w for rx, w in self.kw if rx.search(text))
        s += 0.6 * sum(w for rx, w in self.kw if rx.search(path))
        if len(text.split()) > self.long_anchor_words and s > 0:
            s *= 0.4            # headlines / story teasers, not navigation
        if school_words:
            hits = sum(1 for w in school_words if re.search(r"\b" + re.escape(w) + r"\b", text))
            if hits >= max(2, (len(school_words) + 1) // 2):
                s += self.school_name_bonus
        return s

    def links(self, soup, base_url, school_words=()):
        out = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("#") or re.match(r"^(mailto|tel|javascript|data):", href, re.I):
                continue
            u = normalize_url(urljoin(base_url, href))
            if not u or self.is_bad(u):
                continue
            text = " ".join([a.get_text(" "), a.get("title", "") or "", a.get("aria-label", "") or ""])
            out.append((u, self.score(text, u, school_words), norm_ws(text)[:80]))
        return out


# --------------------------------------------------------------------------- #
# HTTP: polite fetcher with robots.txt and per-host rate limiting
# --------------------------------------------------------------------------- #


@dataclass
class FetchResult:
    url: str
    final_url: str = ""
    status: int = 0
    content: bytes = b""
    content_type: str = ""
    error: str = ""
    robots_blocked: bool = False
    server: str = ""


class Fetcher:
    BOT_TOKEN = "MedSchoolContactsBot"

    def __init__(self, cfg, contact):
        c = cfg["crawl"]
        self.ua = c["user_agent"].format(contact=contact)
        self.timeout = float(c["timeout"])
        self.delay = float(c["delay_seconds"])
        self.respect_robots = bool(c["respect_robots"])
        self.max_crawl_delay = float(c["max_crawl_delay"])
        self.max_bytes = int(c["max_page_bytes"])
        self.host_delay = {}
        self._local = threading.local()
        self._lock = threading.Lock()
        self._next_ok = {}
        self._robots = {}
        self._robots_locks = {}
        self.extra_host_delay = {}

    def session(self):
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            s.headers.update({
                "User-Agent": self.ua,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                "Accept-Language": "en-US,en;q=0.8",
            })
            s.max_redirects = 10
            self._local.s = s
        return s

    def _wait(self, host):
        d = max(self.delay, self.host_delay.get(host, 0.0), self.extra_host_delay.get(host, 0.0))
        with self._lock:
            now = time.monotonic()
            t = max(now, self._next_ok.get(host, 0.0))
            self._next_ok[host] = t + d
        if t > now:
            time.sleep(t - now)

    def _robots_for(self, scheme, host):
        key = f"{scheme}://{host}"
        with self._lock:
            if key in self._robots:
                return self._robots[key]
            lk = self._robots_locks.setdefault(key, threading.Lock())
        with lk:
            with self._lock:
                if key in self._robots:
                    return self._robots[key]
            rp = robotparser.RobotFileParser()
            state = "ok"
            try:
                self._wait(host)
                resp = self.session().get(key + "/robots.txt", timeout=self.timeout, allow_redirects=True)
                if resp.status_code in (401, 403):
                    rp.disallow_all = True
                    state = f"robots.txt HTTP {resp.status_code} (treated as disallow-all)"
                elif 400 <= resp.status_code < 500:
                    rp.allow_all = True
                elif resp.status_code >= 500:
                    rp.disallow_all = True
                    state = f"robots.txt HTTP {resp.status_code} (treated as disallow-all)"
                else:
                    rp.parse(resp.text.splitlines())
                    cd = rp.crawl_delay(self.BOT_TOKEN) or rp.crawl_delay("*")
                    if cd:
                        self.host_delay[host] = min(float(cd), self.max_crawl_delay)
            except requests.RequestException as e:
                rp.disallow_all = True
                state = f"robots.txt unreachable ({type(e).__name__}); treated as disallow-all"
            with self._lock:
                self._robots[key] = (rp, state)
            return rp, state

    def allowed(self, url):
        if not self.respect_robots:
            return True, ""
        p = urlparse(url)
        rp, state = self._robots_for(p.scheme, p.netloc.lower())
        ok = rp.can_fetch(self.BOT_TOKEN, url)
        return ok, ("" if ok else (state if state != "ok" else "disallowed by robots.txt"))

    def get(self, url, check_robots=True):
        res = FetchResult(url=url)
        if check_robots:
            ok, why = self.allowed(url)
            if not ok:
                res.robots_blocked, res.error = True, why
                return res
        host = urlparse(url).netloc.lower()
        for attempt in range(2):
            self._wait(host)
            try:
                resp = self.session().get(url, timeout=(min(10.0, self.timeout), self.timeout), stream=True,
                                          allow_redirects=True)
                res.status = resp.status_code
                res.final_url = resp.url
                res.content_type = resp.headers.get("Content-Type", "")
                res.server = resp.headers.get("Server", "") + " " + ("cf-ray" if "cf-ray" in resp.headers else "")
                if resp.status_code in (429, 503) and attempt == 0:
                    ra = resp.headers.get("Retry-After", "")
                    wait = min(float(ra), 30.0) if ra.isdigit() else 10.0
                    self.extra_host_delay[host] = max(self.extra_host_delay.get(host, 0), 3.0)
                    resp.close()
                    time.sleep(wait)
                    continue
                if resp.status_code != 200:
                    res.error = f"HTTP {resp.status_code}"
                    if resp.status_code in (403, 503, 429):
                        head = resp.raw.read(20000, decode_content=True) or b""
                        if re.search(rb"Just a moment|cf-chl|challenge-platform|captcha|Attention Required", head, re.I):
                            res.error = f"HTTP {resp.status_code} bot challenge (e.g. Cloudflare) - needs manual follow-up"
                    resp.close()
                    return res
                ct = res.content_type.lower()
                if ct and "html" not in ct and "xml" not in ct:
                    res.error = f"not HTML ({ct.split(';')[0]})"
                    resp.close()
                    return res
                buf, total = [], 0
                for chunk in resp.iter_content(65536):
                    buf.append(chunk)
                    total += len(chunk)
                    if total > self.max_bytes:
                        break
                resp.close()
                res.content = b"".join(buf)
                if check_robots and res.final_url and normalize_url(res.final_url) != normalize_url(url):
                    ok, why = self.allowed(res.final_url)
                    if not ok:
                        res.content, res.robots_blocked, res.error = b"", True, why
                return res
            except requests.exceptions.SSLError as e:
                res.error = f"TLS error: {str(e)[:120]}"
                return res
            except requests.RequestException as e:
                res.error = f"{type(e).__name__}: {str(e)[:120]}"
                if attempt == 0 and not isinstance(e, requests.exceptions.TooManyRedirects):
                    time.sleep(2)
                    continue
                return res
        return res


class JSRenderer:
    """Optional Playwright renderer, one browser per worker thread."""

    def __init__(self, ua, timeout, browser_path=""):
        self.browser_path = browser_path or os.environ.get("PLAYWRIGHT_CHROMIUM_PATH", "")
        try:
            import playwright.sync_api  # noqa: F401
        except ImportError:
            raise SystemExit("--js requires Playwright: pip install playwright && python -m playwright install chromium")
        self.ua, self.timeout = ua, timeout
        self._local = threading.local()

    def render(self, url):
        st = self._local
        if not hasattr(st, "ctx"):
            from playwright.sync_api import sync_playwright
            st.pw = sync_playwright().start()
            st.browser = st.pw.chromium.launch(executable_path=self.browser_path or None)
            st.ctx = st.browser.new_context(user_agent=self.ua)
        page = st.ctx.new_page()
        try:
            page.route("**/*", lambda route: route.abort()
                       if route.request.resource_type in ("image", "media", "font") else route.continue_())
            try:
                page.goto(url, wait_until="networkidle", timeout=self.timeout * 1000)
            except Exception:
                pass
            return page.content()
        finally:
            page.close()


# --------------------------------------------------------------------------- #
# Search (DuckDuckGo HTML, best effort)
# --------------------------------------------------------------------------- #


_SEARCH_STATE = {"failures": 0, "lock": threading.Lock()}


def ddg_search(query, fetcher, cfg, max_results=10):
    s = cfg["search"]
    with _SEARCH_STATE["lock"]:
        if _SEARCH_STATE["failures"] >= s.get("max_failures", 2):
            return [], "search disabled for this run after repeated failures (engine blocking automated queries?)"
    url = s["engine_url"] + "?q=" + quote_plus(query)
    res = fetcher.get(url)
    if res.status == 202 and not res.error:
        res.error = "HTTP 202 (search engine bot-check)"
    if res.error or not res.content:
        with _SEARCH_STATE["lock"]:
            _SEARCH_STATE["failures"] += 1
        return [], (res.error or "empty response")
    soup = BeautifulSoup(res.content, "lxml")
    out = []
    for a in soup.select("a.result__a, a.result-link, h2 a"):
        href = a.get("href", "")
        if "uddg=" in href:
            q = parse_qs(urlparse(href if "://" in href else "https:" + href).query)
            href = unquote(q.get("uddg", [""])[0])
        if href.startswith("//"):
            href = "https:" + href
        if href.startswith("http") and "duckduckgo.com" not in href and href not in out:
            out.append(href)
        if len(out) >= max_results:
            break
    if not out and "anomaly" in res.content.decode("utf-8", "ignore").lower():
        with _SEARCH_STATE["lock"]:
            _SEARCH_STATE["failures"] += 1
        return [], "search engine returned a bot-check page"
    with _SEARCH_STATE["lock"]:
        _SEARCH_STATE["failures"] = 0
    return out, ""


def resolve_school_url(name, fetcher, cfg):
    s = cfg["search"]
    q = s["resolve_query"].format(name=name)
    results, err = ddg_search(q, fetcher, cfg)
    aggr = [d.lower() for d in s["aggregator_domains"]]
    good = [u for u in results if not host_in(urlparse(u).netloc, aggr)]
    if not good:
        return "", err or "no non-aggregator search results"

    def rank(u):
        h = urlparse(u).netloc.lower()
        sc = 0
        sc += 5 if h.endswith(".edu") else 0
        sc += 2 if re.search(r"med|som|com|health", h) else 0
        return -sc

    best = sorted(enumerate(good), key=lambda t: (rank(t[1]), t[0]))[0][1]
    p = urlparse(best)
    return f"{p.scheme}://{p.netloc}/", ""


# --------------------------------------------------------------------------- #
# Per-school crawl
# --------------------------------------------------------------------------- #


@dataclass
class Ctx:
    cfg: dict
    rules: Rules
    extractor: Extractor
    scorer: LinkScorer
    fetcher: Fetcher
    renderer: object = None
    infer: bool = False
    date: str = ""


def _with_scheme(u):
    u = (u or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def crawl_school(school, ctx):
    """Returns (rows, report_row). Never raises."""
    cfg, crawl = ctx.cfg, ctx.cfg["crawl"]
    rep = {k: "" for k in REPORT_COLUMNS}
    rep.update(name=school.get("name", ""), state=school.get("state", ""), degree=school.get("degree", ""),
               url=school.get("url", ""), alt_url=school.get("alt_url", ""))
    notes = []
    try:
        url = _with_scheme(school.get("url"))
        if not url:
            if not cfg["search"]["enabled"]:
                rep.update(status="no_url", notes="no url and search disabled", n_contacts=0, n_priority1=0)
                return [], rep
            url, err = resolve_school_url(school["name"], ctx.fetcher, cfg)
            if not url:
                rep.update(status="no_url", notes=f"url lookup failed: {err}", n_contacts=0, n_priority1=0)
                return [], rep
            notes.append(f"url found via search: {url} (verify)")
            rep["url"] = url
        alt = _with_scheme(school.get("alt_url"))
        seeds = [normalize_url(u) for u in (url, alt) if u]
        seeds = [s for s in seeds if s]
        families = {registrable(urlparse(s).netloc) for s in seeds}
        seed_prefixes = [urlparse(s).path.rstrip("/") + "/" for s in seeds
                         if urlparse(s).path not in ("", "/") and urlparse(s).path.count("/") >= 1]
        seed_prefixes = [re.sub(r"/[^/]*\.(?:html?|php|aspx?)/$", "/", px) for px in seed_prefixes]
        seed_hosts = {urlparse(s).netloc for s in seeds}

        stop = {"university", "college", "school", "of", "the", "at", "and", "medicine", "medical", "for", "in",
                "health", "sciences", "science", "center", "campus", "&", "-"}
        school_words = [w for w in re.findall(r"[a-z][a-z.'-]+", school.get("name", "").lower())
                        if w not in stop and len(w) > 2][:6]
        heap, seq, queued = [], itertools.count(), set()

        def push(u, score, depth, why):
            u = normalize_url(u)
            if not u or u in queued:
                return
            if not host_in(urlparse(u).netloc, families) or ctx.scorer.is_bad(u):
                return
            queued.add(u)
            heapq.heappush(heap, (-score, next(seq), u, depth, why))

        for i, s in enumerate(seeds):
            push(s, 1000 - i, 0, "seed")
        for s in seeds:
            p = urlparse(s)
            origin = f"{p.scheme}://{p.netloc}"
            base_path = p.path.rstrip("/") if p.path not in ("", "/") else ""
            for pp in cfg["probe_paths"]:
                push(origin + base_path + pp, crawl["probe_score"], 1, "probe")

        people, office, fetched, seen_final = [], [], 0, set()
        robots_blocked, http_errors, js_pages, seed_ok = 0, Counter(), [], False
        seed_errors = []
        pages_with_people = 0
        skipped_ctx = []
        probed_sections = set()

        def process_page(content, final, depth, why, score):
            nonlocal pages_with_people
            soup = BeautifulSoup(content, "lxml")
            links = ctx.scorer.links(soup, final, school_words)
            page = ctx.extractor.extract(soup, final)
            if page.skipped_context:
                skipped_ctx.append(final)
            if ctx.renderer is not None and (page.js_shell or (not page.people and score >= 8)):
                try:
                    html2 = ctx.renderer.render(final)
                    soup2 = BeautifulSoup(html2, "lxml")
                    links += ctx.scorer.links(soup2, final, school_words)
                    page2 = ctx.extractor.extract(soup2, final)
                    if len(page2.people) >= len(page.people):
                        page = page2
                    js_pages.append(final)
                except Exception as e:
                    notes.append(f"js render failed {final}: {type(e).__name__}")
            elif page.js_shell and not page.skipped_context:
                js_pages.append(final)
            if page.people:
                pages_with_people += 1
            people.extend(page.people)
            for e in page.office_emails:
                if e not in office:
                    office.append(e)
            sp = cfg.get("section_probe_paths") or []
            if sp and why == "link" and score >= crawl.get("section_probe_min_score", 10) \
                    and final not in probed_sections and depth < crawl["max_depth"]:
                probed_sections.add(final)
                base = final.rstrip("/")
                for pp in sp:
                    push(base + pp, crawl["probe_score"], depth + 1, "probe")
            if depth < crawl["max_depth"]:
                for u, sc, _txt in links:
                    if sc >= crawl["min_link_score"]:
                        lp = urlparse(u)
                        bonus = 2 if lp.netloc in seed_hosts else 0
                        if seed_prefixes and lp.netloc in seed_hosts:
                            # keep a university-wide domain focused on the medical school's section
                            bonus += 3 if any(lp.path.startswith(px) for px in seed_prefixes) else -2
                        push(u, sc + bonus, depth + 1, "link")

        challenged = set()
        while heap and fetched < crawl["max_pages"]:
            negs, _, u, depth, why = heapq.heappop(heap)
            if urlparse(u).netloc in challenged:
                continue
            res = ctx.fetcher.get(u)
            if "bot challenge" in (res.error or ""):
                challenged.add(urlparse(u).netloc)
            fetched += 1
            if res.robots_blocked:
                robots_blocked += 1
                if "unreachable" in (res.error or "") or "HTTP 5" in (res.error or ""):
                    challenged.add(urlparse(u).netloc)
                if why == "seed":
                    seed_errors.append(f"{u}: {res.error}")
                continue
            if res.error or not res.content:
                if why != "probe":
                    http_errors[res.error.split(":")[0] if res.error else "empty"] += 1
                if why == "seed":
                    hint = " (likely bot protection)" if res.status == 403 and "bot challenge" not in res.error and re.search(r"cloudflare|akamai|cf-ray|incapsula", res.server, re.I) else ""
                    seed_errors.append(f"{u}: {res.error}{hint}")
                continue
            final = normalize_url(res.final_url or u)
            if final in seen_final:
                continue
            seen_final.add(final)
            fh = urlparse(final).netloc
            if why == "seed":
                seed_ok = True
                if not host_in(fh, families):
                    families.add(registrable(fh))
                    seed_hosts.add(fh)
                    notes.append(f"seed redirected to {fh}")
            elif not host_in(fh, families):
                continue
            process_page(res.content, final, depth, why, -negs)

        has_p1 = lambda: any(t.priority == 1 for p in people if p.name for t in p.titles)
        if cfg["search"]["enabled"] and not has_p1() and seed_ok:
            dom = sorted(families)[0] if len(families) == 1 else registrable(urlparse(seeds[0]).netloc)
            q = cfg["search"]["fallback_query"].format(domain=dom, name=school.get("name", ""))
            results, err = ddg_search(q, ctx.fetcher, cfg, max_results=cfg["search"]["fallback_results"] * 2)
            n_used = 0
            for u in results:
                nu = normalize_url(u)
                if not nu or not host_in(urlparse(nu).netloc, families) or ctx.scorer.is_bad(nu) or nu in seen_final:
                    continue
                if n_used >= cfg["search"]["fallback_results"]:
                    break
                n_used += 1
                res = ctx.fetcher.get(nu)
                fetched += 1
                if res.robots_blocked:
                    robots_blocked += 1
                    continue
                if res.error or not res.content:
                    continue
                final = normalize_url(res.final_url or nu)
                seen_final.add(final)
                process_page(res.content, final, crawl["max_depth"], "search", 5)
            notes.append(f"search fallback: {n_used} result page(s)" + (f" ({err})" if err else "")
                         + ("; found priority-1" if has_p1() else ""))

        rows = build_rows(people, school, rep["url"] or url, ctx.cfg, ctx.date, infer=ctx.infer,
                          families=families)
        rep["n_contacts"] = len(rows)
        rep["n_priority1"] = len({(r["name"], r["title"]) for r in rows if str(r.get("priority")) == "1" and r.get("name")})
        named = [r for r in rows if r.get("name")]
        rep["pages_fetched"] = fetched
        rep["office_emails"] = "; ".join(office[:5])
        if not seed_ok and not people:
            rep["status"] = "error"
            notes.insert(0, "could not fetch start page: " + "; ".join(seed_errors or ["unknown"]))
        elif rep["n_priority1"]:
            rep["status"] = "ok"
        elif named:
            rep["status"] = "partial"
        else:
            rep["status"] = "no_contacts"
        if robots_blocked:
            notes.append(f"{robots_blocked} URL(s) blocked by robots.txt")
        if http_errors:
            notes.append("fetch errors: " + ", ".join(f"{k} x{v}" for k, v in http_errors.most_common(4)))
        if js_pages:
            msg = "JS-rendered page(s) detected" + ("" if ctx.renderer else " - rerun with --js")
            notes.append(f"{msg}: {js_pages[0]}" + (f" (+{len(js_pages) - 1} more)" if len(js_pages) > 1 else ""))
        if rep["status"] in ("partial", "no_contacts") and not js_pages:
            if pages_with_people == 0:
                notes.append("no person cards recognized on any fetched page - set url to the leadership page")
        rep["notes"] = " | ".join(notes)
        return rows, rep
    except Exception as e:  # one school must never stop the run
        log.debug("school %s failed", school.get("name"), exc_info=True)
        rep.update(status="error", notes=f"{type(e).__name__}: {e}"[:300], n_contacts=0, n_priority1=0)
        return [], rep


# --------------------------------------------------------------------------- #
# Merge, infer, filter -> output rows
# --------------------------------------------------------------------------- #

EMAIL_PATTERNS = OrderedDict([
    ("first.last", lambda f, l: f"{f}.{l}"),
    ("flast", lambda f, l: f"{f[0]}{l}"),
    ("firstlast", lambda f, l: f"{f}{l}"),
    ("first_last", lambda f, l: f"{f}_{l}"),
    ("lastf", lambda f, l: f"{l}{f[0]}"),
    ("last.first", lambda f, l: f"{l}.{f}"),
    ("firstl", lambda f, l: f"{f}{l[0]}"),
    ("f.last", lambda f, l: f"{f[0]}.{l}"),
    ("first-last", lambda f, l: f"{f}-{l}"),
])


def _first_last(name):
    toks = [t for t in name_tokens(name) if len(t) > 1]
    if len(toks) < 2:
        return None
    return toks[0], toks[-1]


def merge_people(people):
    """De-duplicate people across pages/blocks. Returns list of merged dicts."""
    merged = OrderedDict()
    for p in people:
        key = ("n", name_key(p.name)) if p.name else ("t", norm_ws(p.titles[0].title).lower() if p.titles else "")
        m = merged.get(key)
        if m is None:
            m = {"name": p.name, "credentials": [], "titles": OrderedDict(), "email": "", "email_source": "",
                 "office_email": "", "phone": "", "profile_url": "", "source_url": p.source_url}
            merged[key] = m
        if p.name and len(p.name) > len(m["name"]):
            m["name"] = p.name
        for c in p.credentials:
            if c not in m["credentials"]:
                m["credentials"].append(c)
        for t in p.titles:
            tk = norm_ws(t.title).lower()
            cur = m["titles"].get(tk)
            if cur is None or (t.anchored and not cur[0].anchored):
                m["titles"][tk] = (t, p.source_url)
        if p.email and (not m["email"] or (m["email_source"] != "listed" and p.email_source == "listed")):
            m["email"], m["email_source"] = p.email, p.email_source
        for k in ("office_email", "phone", "profile_url"):
            if getattr(p, k) and not m[k]:
                m[k] = getattr(p, k)
    return list(merged.values())


def infer_emails(merged, families, min_examples=2):
    counts = Counter()
    for m in merged:
        if m["email"] and m["email_source"] == "listed" and m["name"]:
            fl = _first_last(m["name"])
            if not fl:
                continue
            local, dom = m["email"].split("@", 1)
            if families and not host_in(dom, families):
                continue
            for pname, fn in EMAIL_PATTERNS.items():
                if fn(*fl) == local.lower():
                    counts[(pname, dom)] += 1
                    break
    if not counts:
        return None
    (pname, dom), n = counts.most_common(1)[0]
    if n < min_examples:
        return None
    fn = EMAIL_PATTERNS[pname]
    for m in merged:
        if m["name"] and not m["email"]:
            fl = _first_last(m["name"])
            if fl:
                m["email"], m["email_source"] = f"{fn(*fl)}@{dom}", "inferred"
    return pname, dom, n


def build_rows(people, school, school_url, cfg, date, infer=False, families=None):
    out_cfg = cfg["output"]
    keep_p = set(out_cfg["priorities"])
    min_conf = CONF_ORDER[out_cfg["min_confidence"]]
    merged = merge_people(people)
    if infer:
        infer_emails(merged, families or set(), cfg["infer_emails"]["min_examples"])
    rows = []
    base = {"school": school.get("name", ""), "state": school.get("state", ""), "degree": school.get("degree", ""),
            "school_url": school_url, "date_pulled": date}

    def conf(name, anchored, email_source):
        if not name or not anchored or email_source == "inferred":
            return "low"
        return "high" if email_source == "listed" else "medium"

    for m in merged:
        ts = sorted((v for v in m["titles"].values() if v[0].priority in keep_p), key=lambda v: v[0].priority)
        if not ts:
            continue
        common = dict(base, name=m["name"], credentials=", ".join(m["credentials"]), email=m["email"],
                      email_source=m["email_source"] or ("office" if not m["name"] and m["office_email"] else ""),
                      office_email=m["office_email"], phone=m["phone"], profile_url=m["profile_url"])
        if not m["name"] and m["email_source"] == "office":
            common["email_source"] = "office"
        if out_cfg["row_mode"] == "person":
            best, src = ts[0]
            anchored = any(t.anchored for t, _ in ts)
            row = dict(common, title=" | ".join(t.title for t, _ in ts), role_category=best.category,
                       priority=best.priority, source_url=src,
                       confidence=conf(m["name"], anchored, m["email_source"]))
            if CONF_ORDER[row["confidence"]] >= min_conf:
                rows.append(row)
        else:
            for t, src in ts:
                row = dict(common, title=t.title, role_category=t.category, priority=t.priority, source_url=src,
                           confidence=conf(m["name"], t.anchored, m["email_source"]))
                if CONF_ORDER[row["confidence"]] >= min_conf:
                    rows.append(row)
    rows.sort(key=lambda r: (int(r["priority"]), r["name"] == "", r["name"].lower()))
    return rows


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


class OutputWriter:
    """Writes contacts and report rows incrementally (flushed per school)."""

    def __init__(self, out_dir, columns, merge_names=None):
        os.makedirs(out_dir, exist_ok=True)
        self.contacts_path = os.path.join(out_dir, "contacts.csv")
        self.report_path = os.path.join(out_dir, "schools_report.csv")
        self.columns = columns
        self.lock = threading.Lock()
        keep_c, keep_r = [], []
        if merge_names is not None:
            names = {n.lower() for n in merge_names}
            for path, keep in ((self.contacts_path, keep_c), (self.report_path, keep_r)):
                if os.path.exists(path):
                    shutil.copyfile(path, path[:-4] + ".bak.csv")
                    col = "school" if path == self.contacts_path else "name"
                    for row in read_csv(path):
                        if (row.get(col) or "").lower() not in names:
                            keep.append(row)
        self.cf = open(self.contacts_path, "w", newline="", encoding="utf-8-sig")
        self.cw = csv.DictWriter(self.cf, fieldnames=columns, extrasaction="ignore")
        self.cw.writeheader()
        for r in keep_c:
            self.cw.writerow(r)
        self.rf = open(self.report_path, "w", newline="", encoding="utf-8-sig")
        self.rw = csv.DictWriter(self.rf, fieldnames=REPORT_COLUMNS, extrasaction="ignore")
        self.rw.writeheader()
        for r in keep_r:
            self.rw.writerow(r)
        self.cf.flush()
        self.rf.flush()

    def write(self, rows, report):
        with self.lock:
            for r in rows:
                self.cw.writerow(r)
            self.rw.writerow(report)
            self.cf.flush()
            self.rf.flush()

    def finalize(self, xlsx=True):
        self.cf.close()
        self.rf.close()
        contacts = read_csv(self.contacts_path)
        contacts.sort(key=lambda r: (r.get("school", "").lower(), int(r.get("priority") or 99),
                                     r.get("name", "") == "", r.get("name", "").lower()))
        _atomic_write(self.contacts_path, self.columns, contacts)
        report = read_csv(self.report_path)
        order = {s: i for i, s in enumerate(STATUSES)}
        report.sort(key=lambda r: (order.get(r.get("status"), 9), r.get("name", "").lower()))
        _atomic_write(self.report_path, REPORT_COLUMNS, report)
        xl = None
        if xlsx:
            xl = write_xlsx(os.path.join(os.path.dirname(self.contacts_path), "contacts_by_school.xlsx"),
                            self.columns, contacts, report)
        return contacts, report, xl


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(fh)]


def _atomic_write(path, cols, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    os.replace(tmp, path)


def write_xlsx(path, cols, contacts, report):
    try:
        from openpyxl import Workbook
    except ImportError:
        return None
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append(REPORT_COLUMNS)
    for r in report:
        ws.append([r.get(c, "") for c in REPORT_COLUMNS])
    ws2 = wb.create_sheet("All contacts")
    ws2.append(cols)
    for r in contacts:
        ws2.append([r.get(c, "") for c in cols])
    used = {"summary", "all contacts"}
    by_school = OrderedDict()
    for r in contacts:
        by_school.setdefault(r.get("school", ""), []).append(r)
    for school, rows in by_school.items():
        base = re.sub(r"[\[\]\*\?/\\:]", "", school)[:28] or "school"
        name, i = base, 2
        while name.lower() in used:
            name = f"{base[:25]}~{i}"
            i += 1
        used.add(name.lower())
        s = wb.create_sheet(name)
        s.append(cols)
        for r in rows:
            s.append([r.get(c, "") for c in cols])
    wb.save(path)
    return path


# --------------------------------------------------------------------------- #
# Schools input
# --------------------------------------------------------------------------- #


def load_schools(path):
    rows = read_csv(path)
    if not rows:
        raise SystemExit(f"{path}: no rows")
    need = {"name", "state", "url", "alt_url", "degree"}
    missing = need - set(rows[0].keys())
    if missing:
        raise SystemExit(f"{path}: missing columns {sorted(missing)} (need name,state,url,alt_url,degree)")
    return [r for r in rows if r.get("name")]


def select_schools(schools, args):
    sel = list(schools)
    if args.only_state:
        states = {s.strip().upper() for s in args.only_state.split(",") if s.strip()}
        sel = [s for s in sel if s.get("state", "").upper() in states]
    if args.only_degree:
        degs = {s.strip().upper() for s in args.only_degree.split(",") if s.strip()}
        sel = [s for s in sel if s.get("degree", "").upper() in degs]
    if args.only_name:
        pat = re.compile(args.only_name, re.I)
        sel = [s for s in sel if pat.search(s["name"])]
    if args.only_from:
        statuses = {s.strip() for s in (args.status or "no_contacts,partial,no_url,error").split(",") if s.strip()}
        rep = [r for r in read_csv(args.only_from) if r.get("status") in statuses]
        by_name = {s["name"].lower(): s for s in schools}
        chosen = []
        for r in rep:
            base = dict(by_name.get(r["name"].lower(), {"name": r["name"], "state": r.get("state", ""),
                                                         "degree": r.get("degree", ""), "url": "", "alt_url": ""}))
            for k in ("url", "alt_url"):
                if r.get(k):
                    base[k] = r[k]
            chosen.append(base)
        names = {s["name"].lower() for s in sel}
        sel = [s for s in chosen if s["name"].lower() in names or s["name"].lower() not in by_name]
    if args.n and args.n < len(sel):
        rng = random.Random(args.seed)
        sel = rng.sample(sel, args.n)
    return sel


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_overrides(args):
    o = {"crawl": {}, "output": {}, "infer_emails": {}}
    if args.max_pages is not None:
        o["crawl"]["max_pages"] = args.max_pages
    if args.max_depth is not None:
        o["crawl"]["max_depth"] = args.max_depth
    if args.delay is not None:
        o["crawl"]["delay_seconds"] = args.delay
    if args.workers is not None:
        o["crawl"]["workers"] = args.workers
    if args.timeout is not None:
        o["crawl"]["timeout"] = args.timeout
    if args.priorities:
        o["output"]["priorities"] = [int(x) for x in re.split(r"[,\s]+", args.priorities) if x]
    if args.min_confidence:
        o["output"]["min_confidence"] = args.min_confidence
    if args.row_mode:
        o["output"]["row_mode"] = args.row_mode
    if args.out_dir:
        o["output"]["dir"] = args.out_dir
    if args.infer_emails:
        o["infer_emails"]["enabled"] = True
    if args.no_search:
        o["search"] = {"enabled": False}
    return {k: v for k, v in o.items() if v}


def print_dry_run(cfg, rules, schools):
    c, o = cfg["crawl"], cfg["output"]
    print(f"Profile: {cfg.get('_profile', '(none)')}")
    print(f"Crawl: max_pages={c['max_pages']} max_depth={c['max_depth']} delay={c['delay_seconds']}s "
          f"workers={c['workers']} timeout={c['timeout']}s respect_robots={c['respect_robots']}")
    print(f"Output: dir={o['dir']} priorities={o['priorities']} min_confidence={o['min_confidence']} "
          f"row_mode={o['row_mode']}")
    print(f"        columns={o['columns']}")
    print(f"Infer emails: {cfg['infer_emails']['enabled']}   Search fallback: {cfg['search']['enabled']}")
    print("\nRole categories (checked in priority order, first match wins):")
    for cat in rules.categories:
        req = "  [requires leadership word]" if cat["require"] else ""
        print(f"  {cat['priority']}. {cat['name']}{req}")
        for p, _ in cat["include"]:
            print(f"       include: {p}")
    print("\nkeep_regex (bypass exclusions):")
    for p, _ in rules.keep:
        print(f"  {p}")
    print("exclude_regex:")
    for p, _ in rules.exclude:
        print(f"  {p}")
    print("leadership_words: " + ", ".join(cfg["leadership_words"]))
    print(f"probe_paths ({len(cfg['probe_paths'])}): " + ", ".join(cfg["probe_paths"]))
    print(f"\nSchools selected: {len(schools)}")
    for s in schools:
        u = s.get("url") or "(blank -> resolve via search)"
        alt = f"  alt={s['alt_url']}" if s.get("alt_url") else ""
        fams = sorted({registrable(urlparse(_with_scheme(x)).netloc) for x in (s.get("url"), s.get("alt_url")) if x})
        print(f"  - {s['name']} [{s.get('state', '')}, {s.get('degree', '')}]  {u}{alt}"
              + (f"  domains={','.join(fams)}" if fams else ""))


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Find education/leadership contacts on US medical school websites.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--schools", default="schools.csv", help="CSV with name,state,url,alt_url,degree")
    ap.add_argument("--contact", help="your email; sent in the User-Agent (required for crawling)")
    ap.add_argument("--config", help="extra YAML overlaid on the shipped config.yaml")
    ap.add_argument("--profile", help="named preset from config.yaml 'profiles'")
    ap.add_argument("--n", type=int, default=0, help="random sample of N schools (default: all)")
    ap.add_argument("--seed", type=int, default=None, help="random seed for --n")
    ap.add_argument("--only-state", help="comma list of states, e.g. CA,NY")
    ap.add_argument("--only-degree", help="comma list, e.g. MD or DO")
    ap.add_argument("--only-name", help="regex on school name")
    ap.add_argument("--only-from", help="schools_report.csv from an earlier run; rerun selected statuses")
    ap.add_argument("--status", help="statuses for --only-from (default no_contacts,partial,no_url,error)")
    ap.add_argument("--out-dir", help="output directory (default from config: output)")
    ap.add_argument("--max-pages", type=int)
    ap.add_argument("--max-depth", type=int)
    ap.add_argument("--delay", type=float, help="seconds between requests to the same host")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--timeout", type=float)
    ap.add_argument("--priorities", help="e.g. 1,2,3 (keep only these priorities)")
    ap.add_argument("--min-confidence", choices=list(CONF_ORDER))
    ap.add_argument("--row-mode", choices=["person", "person_title"])
    ap.add_argument("--infer-emails", action="store_true", help="guess emails from on-domain pattern (marked inferred)")
    ap.add_argument("--no-search", action="store_true", help="disable DuckDuckGo url lookup and fallback")
    ap.add_argument("--js", action="store_true", help="render JS-heavy pages with Playwright (optional)")
    ap.add_argument("--no-xlsx", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print schools, URLs and rules; no network")
    ap.add_argument("--explain", action="append", metavar="TITLE", help="show how a title is classified")
    ap.add_argument("--explain-name", action="append", metavar="TEXT", help="show how text is parsed as a name")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        cfg = load_config(args.config, args.profile, build_overrides(args))
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    rules = Rules(cfg)

    if args.explain or args.explain_name:
        for t in args.explain or []:
            print(rules.explain(t))
            print()
        for t in args.explain_name or []:
            n = rules.parse_name(t)
            ol = rules.parse_oneliner(t)
            print(f"Text: {t!r}")
            print(f"  as name: {n[0]!r} credentials={n[1]}" if n else "  as name: REJECTED")
            if ol:
                print(f"  as one-line person: name={ol[0]!r} credentials={ol[1]} title={ol[2]!r}")
            print()
        return 0

    schools = select_schools(load_schools(args.schools), args)
    if args.dry_run:
        print_dry_run(cfg, rules, schools)
        return 0
    if not args.contact or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", args.contact):
        print("--contact <your email> is required for crawling (it is sent in the User-Agent).", file=sys.stderr)
        return 2
    if not schools:
        print("No schools selected.", file=sys.stderr)
        return 1

    out_dir = cfg["output"]["dir"]
    os.makedirs(out_dir, exist_ok=True)
    fh = logging.FileHandler(os.path.join(out_dir, "run.log"), encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(fh)

    fetcher = Fetcher(cfg, args.contact)
    renderer = JSRenderer(fetcher.ua, cfg["crawl"]["timeout"], cfg["crawl"].get("js_browser_path", "")) if args.js else None
    ctx = Ctx(cfg=cfg, rules=rules, extractor=Extractor(rules), scorer=LinkScorer(cfg), fetcher=fetcher,
              renderer=renderer, infer=cfg["infer_emails"]["enabled"], date=_dt.date.today().isoformat())
    writer = OutputWriter(out_dir, cfg["output"]["columns"],
                          merge_names=[s["name"] for s in schools] if args.only_from else None)
    log.info("Crawling %d school(s) with %d worker(s); output -> %s", len(schools), cfg["crawl"]["workers"], out_dir)
    t0 = time.time()
    done = 0
    ex = ThreadPoolExecutor(max_workers=cfg["crawl"]["workers"])
    try:
        futs = {ex.submit(crawl_school, s, ctx): s for s in schools}
        for f in as_completed(futs):
            s = futs[f]
            try:
                rows, rep = f.result()
            except Exception as e:  # defensive; crawl_school already catches
                rows, rep = [], {"name": s["name"], "state": s.get("state", ""), "status": "error", "notes": str(e)}
            writer.write(rows, rep)
            done += 1
            log.info("[%d/%d] %s: %s (%s contacts, %s priority-1, %s pages) %s", done, len(schools), s["name"],
                     rep.get("status"), rep.get("n_contacts"), rep.get("n_priority1"), rep.get("pages_fetched"),
                     ("- " + rep["notes"][:160]) if rep.get("notes") else "")
    except KeyboardInterrupt:
        log.warning("Interrupted - writing what we have.")
        ex.shutdown(wait=False, cancel_futures=True)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
        contacts, report, xl = writer.finalize(xlsx=not args.no_xlsx)
    st = Counter(r.get("status") for r in report)
    log.info("Done in %.0fs. %d contact rows. Status: %s", time.time() - t0, len(contacts),
             ", ".join(f"{k}={v}" for k, v in st.most_common()))
    log.info("Wrote %s and %s%s", writer.contacts_path, writer.report_path, f" and {xl}" if xl else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
