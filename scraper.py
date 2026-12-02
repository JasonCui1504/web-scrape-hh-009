#!/usr/bin/env python3
"""
scraper.py: the program you run. Finds people to contact on US medical school websites.

Examples (Windows: type these in PowerShell or Command Prompt, in this folder):

    python scraper.py --dry-run --n 10 --seed 3                  (preview; no internet)
    python scraper.py --contact you@yourfirm.com --n 10 --seed 3 (test on 10 schools)
    python scraper.py --contact you@yourfirm.com                 (all schools)
    python scraper.py --explain "Associate Dean for Curriculum"  (test a rule)
    python scraper.py --help                                     (every option)

This file only handles the command line and runs the schools in parallel. The real work
is in the medscraper/ folder; see medscraper/__init__.py for a map of the modules.

Required packages: requests, beautifulsoup4, lxml, pyyaml   (pip install -r requirements.txt)
Optional:          openpyxl (Excel output), playwright (--js)
"""
import argparse
import datetime
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urlparse

if sys.version_info < (3, 9):
    sys.exit("This program needs Python 3.9 or newer. Download it from https://www.python.org/downloads/")

try:
    import bs4  # noqa: F401
    import lxml  # noqa: F401
    import requests  # noqa: F401
    import yaml  # noqa: F401
except ImportError as missing:
    sys.exit(f"A required package is missing ({missing.name}). Install everything with:\n"
             f"    python -m pip install -r requirements.txt")

# The names below are imported here so tests (and you, in an interactive session) can
# reach everything with `import scraper`, e.g. scraper.Rules, scraper.build_rows.
from bs4 import BeautifulSoup  # noqa: F401,E402
from medscraper.crawler import CrawlContext, crawl_school  # noqa: E402
from medscraper.fetcher import Fetcher, JSRenderer  # noqa: E402
from medscraper.links import LinkScorer  # noqa: E402
from medscraper.output_files import OutputLockedError, OutputWriter  # noqa: E402
from medscraper.page_reader import Extractor  # noqa: E402
from medscraper.results import build_rows, infer_emails, merge_people  # noqa: F401,E402
from medscraper.rules import Rules  # noqa: E402
from medscraper.schools import load_schools, pick_next_school, school_site_families, select_schools  # noqa: E402
from medscraper.settings import (CONFIDENCE_RANK, ConfigError, deep_merge, load_config,  # noqa: F401,E402
                                 validate_config)
from medscraper.text_tools import email_matches_name, email_matches_name_loosely  # noqa: F401,E402
from medscraper.urls import add_scheme, host_in_families, registrable_domain  # noqa: E402

# Short aliases kept for older scripts/tests.
registrable = registrable_domain
host_in = host_in_families

log = logging.getLogger("scraper")


# --------------------------------------------------------------------------- #
# Command-line options
# --------------------------------------------------------------------------- #

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Find education/leadership contacts on US medical school websites.")

    group = parser.add_argument_group("what to crawl")
    add = group.add_argument
    add("--schools", default="schools.csv", help="CSV with columns name,state,url,alt_url,degree")
    add("--contact", help="YOUR email; sent with every request so site owners can reach you (required)")
    add("--n", type=int, default=0, help="crawl a random sample of N schools (default: all)")
    add("--seed", type=int, default=None, help="random seed for --n (same seed = same schools)")
    add("--only-state", help="comma list of states, e.g. CA,NY")
    add("--only-degree", help="comma list, e.g. MD or DO")
    add("--only-name", help="only schools whose name matches this (regex), e.g. \"Emory|Tulane\"")
    add("--only-from", help="schools_report.csv from an earlier run: re-run some of its schools")
    add("--status", help="which statuses to re-run with --only-from "
                         "(default no_contacts,partial,no_url,error)")

    group = parser.add_argument_group("rules and output")
    add = group.add_argument
    add("--config", help="extra YAML file layered on top of config.yaml")
    add("--profile", help="named preset from config.yaml 'profiles' (e.g. ume_only)")
    add("--out-dir", help="output folder (default: output)")
    add("--priorities", help="keep only these priorities, e.g. 1,2,3")
    add("--min-confidence", choices=list(CONFIDENCE_RANK), help="drop rows below this confidence")
    add("--row-mode", choices=["person", "person_title"], help="one row per person, or per person+title")
    add("--infer-emails", action="store_true", help="guess missing emails from the school's pattern "
                                                     "(marked 'inferred', low confidence)")
    add("--no-xlsx", action="store_true", help="don't write contacts_by_school.xlsx")

    group = parser.add_argument_group("crawling")
    add = group.add_argument
    add("--max-pages", type=int, help="pages to fetch per school")
    add("--max-depth", type=int, help="link hops from the start page")
    add("--delay", type=float, help="seconds between requests to the same site")
    add("--workers", type=int, help="schools crawled at the same time")
    add("--timeout", type=float, help="seconds to wait for a page")
    add("--no-search", action="store_true", help="never use DuckDuckGo")
    add("--js", action="store_true", help="open JavaScript-heavy pages in a real browser (needs Playwright)")

    group = parser.add_argument_group("checking and tuning (no crawling)")
    add = group.add_argument
    add("--dry-run", action="store_true", help="show the schools, URLs and rules that would be used")
    add("--explain", action="append", metavar="TITLE", help="show how a job title is classified")
    add("--explain-name", action="append", metavar="TEXT", help="show how text is read as a name")
    add("-v", "--verbose", action="store_true", help="print more detail")
    return parser.parse_args(argv)


def build_overrides(args):
    """Turn command-line flags into a config dict that is layered over config.yaml."""
    crawl = {}
    output = {}
    overrides = {}
    if args.max_pages is not None:
        crawl["max_pages"] = args.max_pages
    if args.max_depth is not None:
        crawl["max_depth"] = args.max_depth
    if args.delay is not None:
        crawl["delay_seconds"] = args.delay
    if args.workers is not None:
        crawl["workers"] = args.workers
    if args.timeout is not None:
        crawl["timeout"] = args.timeout
    if args.priorities:
        output["priorities"] = [int(x) for x in re.split(r"[,\s]+", args.priorities) if x]
    if args.min_confidence:
        output["min_confidence"] = args.min_confidence
    if args.row_mode:
        output["row_mode"] = args.row_mode
    if args.out_dir:
        output["dir"] = args.out_dir
    if crawl:
        overrides["crawl"] = crawl
    if output:
        overrides["output"] = output
    if args.infer_emails:
        overrides["infer_emails"] = {"enabled": True}
    if args.no_search:
        overrides["search"] = {"enabled": False}
    return overrides


# --------------------------------------------------------------------------- #
# Modes that don't crawl
# --------------------------------------------------------------------------- #

def print_explanations(rules, args):
    for title in args.explain or []:
        print(rules.explain(title))
        print()
    for text in args.explain_name or []:
        name = rules.parse_name(text)
        one_liner = rules.parse_oneliner(text)
        print(f"Text: {text!r}")
        if name:
            print(f"  as name: {name.name!r} credentials={name.credentials}")
        else:
            print("  as name: REJECTED")
        if one_liner:
            print(f"  as one-line person: name={one_liner.name!r} credentials={one_liner.credentials} "
                  f"title={one_liner.title!r}")
        print()


def print_dry_run(config, rules, schools):
    crawl = config["crawl"]
    output = config["output"]
    print(f"Profile: {config.get('_profile', '(none)')}")
    print(f"Crawl: max_pages={crawl['max_pages']} max_depth={crawl['max_depth']} "
          f"delay={crawl['delay_seconds']}s workers={crawl['workers']} timeout={crawl['timeout']}s "
          f"respect_robots={crawl['respect_robots']}")
    print(f"Output: dir={output['dir']} priorities={output['priorities']} "
          f"min_confidence={output['min_confidence']} row_mode={output['row_mode']}")
    print(f"        columns={output['columns']}")
    print(f"Infer emails: {config['infer_emails']['enabled']}   Search fallback: {config['search']['enabled']}")

    print("\nRole categories (checked in priority order, first match wins):")
    for category in rules.categories:
        requirement = "  [requires leadership word]" if category["require"] else ""
        print(f"  {category['priority']}. {category['name']}{requirement}")
        for pattern, _regex in category["include"]:
            print(f"       include: {pattern}")
    print("\nkeep_regex (bypass exclusions):")
    for pattern, _regex in rules.keep:
        print(f"  {pattern}")
    print("exclude_regex:")
    for pattern, _regex in rules.exclude:
        print(f"  {pattern}")
    print("leadership_words: " + ", ".join(config["leadership_words"]))
    print(f"probe_paths ({len(config['probe_paths'])}): " + ", ".join(config["probe_paths"]))

    print(f"\nSchools selected: {len(schools)}")
    for school in schools:
        url = school.get("url") or "(blank -> resolve via search)"
        line = f"  - {school['name']} [{school.get('state', '')}, {school.get('degree', '')}]  {url}"
        if school.get("alt_url"):
            line += f"  alt={school['alt_url']}"
        domains = set()
        for address in (school.get("url"), school.get("alt_url")):
            if address:
                domains.add(registrable_domain(urlparse(add_scheme(address)).netloc))
        if domains:
            line += "  domains=" + ",".join(sorted(domains))
        print(line)


# --------------------------------------------------------------------------- #
# Running the crawl
# --------------------------------------------------------------------------- #

def make_console_safe():
    """On Windows the console may not support every character (e.g. names with accents
    or curly quotes). Replace unprintable characters instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def setup_logging(verbose):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def run_crawl(config, rules, schools, args):
    """Crawl the schools in parallel and write the output files. Returns an exit code."""
    out_dir = config["output"]["dir"]
    os.makedirs(out_dir, exist_ok=True)
    log_file = logging.FileHandler(os.path.join(out_dir, "run.log"), encoding="utf-8")
    log_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(log_file)

    fetcher = Fetcher(config, args.contact)
    renderer = None
    if args.js:
        renderer = JSRenderer(fetcher.user_agent, config["crawl"]["timeout"], config["crawl"].get("js_browser_path", ""))
    stop_event = threading.Event()        # set on Ctrl+C; every crawler checks it
    context = CrawlContext(config=config, rules=rules, extractor=Extractor(rules), scorer=LinkScorer(config),
                           fetcher=fetcher, renderer=renderer, infer_emails=config["infer_emails"]["enabled"],
                           date=datetime.date.today().isoformat(), stop_event=stop_event)

    rerun_names = None
    if args.only_from:
        rerun_names = [school["name"] for school in schools]
    try:
        writer = OutputWriter(out_dir, config["output"]["columns"], merge_school_names=rerun_names)
    except OutputLockedError as error:
        print(error, file=sys.stderr)
        return 1

    workers = config["crawl"]["workers"]
    log.info("Crawling %d school(s) with %d worker(s); output -> %s", len(schools), workers, out_dir)
    log.info("Press Ctrl+C to stop early; everything finished so far is kept.")
    start_time = time.time()

    # A thread pool runs crawl_school(school) for several schools at once. submit()
    # returns a "future": a placeholder for a result that isn't ready yet.
    #
    # Schools are started one at a time as workers free up, and a school is only started
    # if no running school uses the same website (see schools.pick_next_school). So two
    # workers never crawl the same server at once.
    pool = ThreadPoolExecutor(max_workers=workers)
    school_of_future = {}
    waiting = list(schools)                 # not started yet, in order
    busy_families = set()                   # websites being crawled right now
    pending = set()                         # futures still running

    def start_more_schools():
        while len(pending) < workers and waiting:
            school = pick_next_school(waiting, busy_families)
            if school is None:
                break                       # everything left shares a site with a running school
            busy_families.update(school_site_families(school))
            log.debug("Starting %s", school["name"])
            future = pool.submit(crawl_school, school, context)
            school_of_future[future] = school
            pending.add(future)

    finished = 0
    try:
        start_more_schools()
        while pending:
            # Wait up to 1 second for any school to finish. Waiting in short steps
            # (instead of forever) lets Ctrl+C be noticed promptly, also on Windows.
            done, still_running = wait(pending, timeout=1.0, return_when=FIRST_COMPLETED)
            pending.clear()
            pending.update(still_running)
            for future in done:
                school = school_of_future[future]
                busy_families.difference_update(school_site_families(school))
                try:
                    rows, report = future.result()
                except Exception as error:          # crawl_school already catches; just in case
                    rows = []
                    report = {"name": school["name"], "state": school.get("state", ""),
                              "status": "error", "notes": str(error)}
                writer.write(rows, report)
                finished += 1
                notes = report.get("notes") or ""
                log.info("[%d/%d] %s: %s (%s contacts, %s priority-1, %s pages) %s", finished, len(schools),
                         school["name"], report.get("status"), report.get("n_contacts"),
                         report.get("n_priority1"), report.get("pages_fetched"),
                         ("- " + notes[:160]) if notes else "")
            start_more_schools()
    except KeyboardInterrupt:
        log.warning("Stopping: finishing the current page of each school, then saving...")
        stop_event.set()
        waiting.clear()                     # schools that haven't started yet are skipped
        for future in pending:
            future.cancel()
        # Collect schools that were mid-crawl (they stop quickly once stop_event is set).
        for future in pending:
            if future.cancelled():
                continue
            try:
                rows, report = future.result()
                writer.write(rows, report)
            except Exception:
                pass
    finally:
        pool.shutdown(wait=True)
        try:
            contacts, report, xlsx_path = writer.finalize(make_xlsx=not args.no_xlsx)
        except OutputLockedError as error:
            print(error, file=sys.stderr)
            return 1

    status_counts = Counter(row.get("status") for row in report)
    summary = ", ".join(f"{status}={count}" for status, count in status_counts.most_common())
    log.info("Done in %.0fs. %d contact rows. Status: %s", time.time() - start_time, len(contacts), summary)
    written = f"Wrote {writer.contacts_path} and {writer.report_path}"
    if xlsx_path:
        written += f" and {xlsx_path}"
    log.info(written)
    return 0


def main(argv=None):
    make_console_safe()
    args = parse_args(argv)
    setup_logging(args.verbose)

    try:
        config = load_config(args.config, args.profile, build_overrides(args))
    except ConfigError as error:
        print(f"Config error: {error}", file=sys.stderr)
        return 2
    rules = Rules(config)

    if args.explain or args.explain_name:
        print_explanations(rules, args)
        return 0

    schools = select_schools(load_schools(args.schools), args)
    if args.dry_run:
        print_dry_run(config, rules, schools)
        return 0

    if not args.contact or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", args.contact):
        print("Please add --contact your@email.com  (it is sent with each request so website owners "
              "can reach you).", file=sys.stderr)
        return 2
    if not schools:
        print("No schools selected (check your --only-... filters).", file=sys.stderr)
        return 1
    return run_crawl(config, rules, schools, args)


if __name__ == "__main__":
    sys.exit(main())
