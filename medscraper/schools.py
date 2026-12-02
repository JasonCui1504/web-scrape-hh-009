"""
schools.py: read schools.csv and choose which schools to crawl.

Filters are applied in this order:
    --only-state / --only-degree / --only-name    narrow the list
    --only-from report.csv --status ...           re-run schools from an earlier report
                                                  (using any URL you edited there)
    --n N --seed S                                pick N at random (same seed -> same N)
"""
import os
import random
import re

from urllib.parse import urlparse

from .output_files import read_csv
from .settings import PROJECT_DIR
from .urls import add_scheme, registrable_domain

REQUIRED_COLUMNS = ["name", "state", "url", "alt_url", "degree"]
DEFAULT_RERUN_STATUSES = "no_contacts,partial,no_url,error"


def find_input_file(path):
    """Look for `path` as given, then next to scraper.py (so double-clicking a .bat file
    or starting from another folder still finds schools.csv)."""
    if os.path.exists(path):
        return path
    beside_program = os.path.join(PROJECT_DIR, path)
    if os.path.exists(beside_program):
        return beside_program
    return path


def load_schools(path):
    """Read schools.csv into a list of dicts. Exits with a clear message on problems."""
    path = find_input_file(path)
    if not os.path.exists(path):
        raise SystemExit(f"Can't find the schools file: {path}")
    rows = read_csv(path)
    if not rows:
        raise SystemExit(f"{path}: no rows")
    missing = [column for column in REQUIRED_COLUMNS if column not in rows[0]]
    if missing:
        raise SystemExit(f"{path}: missing columns {missing} (need name,state,url,alt_url,degree)")

    schools = []
    for row in rows:
        if row.get("name"):
            schools.append(row)
    return schools


def _split_list(text):
    """"CA, ny,TX" -> {"CA", "NY", "TX"}"""
    values = set()
    for part in text.split(","):
        if part.strip():
            values.add(part.strip().upper())
    return values


def select_schools(schools, args):
    """Apply the command-line filters to the list of schools."""
    selected = list(schools)

    if args.only_state:
        states = _split_list(args.only_state)
        selected = [s for s in selected if s.get("state", "").upper() in states]

    if args.only_degree:
        degrees = _split_list(args.only_degree)
        selected = [s for s in selected if s.get("degree", "").upper() in degrees]

    if args.only_name:
        pattern = re.compile(args.only_name, re.IGNORECASE)
        selected = [s for s in selected if pattern.search(s["name"])]

    if args.only_from:
        selected = _schools_from_report(schools, selected, args)

    if args.n and args.n < len(selected):
        generator = random.Random(args.seed)       # a seeded generator gives repeatable samples
        selected = generator.sample(selected, args.n)
    return selected


def school_site_families(school):
    """The website "families" a school will be crawled on, e.g. {"sc.edu"}.
    A school with no URL yet gets a unique placeholder (its site is unknown until searched)."""
    families = set()
    for column in ("url", "alt_url"):
        url = add_scheme(school.get(column))
        if url:
            families.add(registrable_domain(urlparse(url).netloc))
    if not families:
        families.add("unknown:" + school.get("name", ""))
    return families


def pick_next_school(waiting, busy_families):
    """Return (and remove) the first waiting school whose website isn't being crawled
    right now, or None if every waiting school shares a site with a running one.

    This keeps two workers off the same server at the same time: e.g. the Columbia and
    Greenville schools both live on sc.edu, so the second waits for the first to finish.
    """
    for i, school in enumerate(waiting):
        if school_site_families(school).isdisjoint(busy_families):
            return waiting.pop(i)
    return None


def _schools_from_report(all_schools, selected, args):
    """Schools from an earlier schools_report.csv with the chosen statuses. A url/alt_url
    you edited in the report overrides the one in schools.csv."""
    statuses = set()
    for status in (args.status or DEFAULT_RERUN_STATUSES).split(","):
        if status.strip():
            statuses.add(status.strip())

    report_path = find_input_file(args.only_from)
    report_rows = []
    for row in read_csv(report_path):
        if row.get("status") in statuses:
            report_rows.append(row)

    by_name = {}
    for school in all_schools:
        by_name[school["name"].lower()] = school

    chosen = []
    for row in report_rows:
        key = row["name"].lower()
        if key in by_name:
            school = dict(by_name[key])                    # a copy, so we don't edit the original
        else:
            school = {"name": row["name"], "state": row.get("state", ""), "degree": row.get("degree", ""),
                      "url": "", "alt_url": ""}
        for column in ("url", "alt_url"):
            if row.get(column):
                school[column] = row[column]
        chosen.append(school)

    # Respect any other filters (--only-state etc.) for schools that are in schools.csv.
    selected_names = set()
    for school in selected:
        selected_names.add(school["name"].lower())
    result = []
    for school in chosen:
        key = school["name"].lower()
        if key in selected_names or key not in by_name:
            result.append(school)
    return result
