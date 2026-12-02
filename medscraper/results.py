"""
results.py: turn the raw list of Person objects for one school into output rows.

Three steps:
  1. merge_people(): the same person often appears on several pages ("Dr. Ann B. Lee, MD"
     on one, "Ann Lee" on another). Merge them by first+last name, keeping every
     distinct title and the best contact details.
  2. infer_emails() (only with --infer-emails): learn the school's email pattern from
     people whose emails ARE listed (e.g. first.last@school.edu) and fill in the gaps.
     Guesses are always marked "inferred" with low confidence.
  3. build_rows(): apply the output filters (priorities, minimum confidence), rate the
     confidence of each row, and produce one dict per CSV row.
"""
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List

from .settings import CONFIDENCE_RANK
from .text_tools import name_key, name_tokens, norm_ws
from .urls import host_in_families

# Email username patterns we know how to guess, for "Jane Doe".
EMAIL_PATTERN_NAMES = ["first.last", "flast", "firstlast", "first_last", "lastf",
                       "last.first", "firstl", "f.last", "first-last"]


def make_email_username(pattern, first, last):
    """Build an email username from a pattern name.
    make_email_username("flast", "jane", "doe") -> "jdoe" """
    if pattern == "first.last":
        return first + "." + last          # jane.doe
    if pattern == "flast":
        return first[0] + last             # jdoe
    if pattern == "firstlast":
        return first + last                # janedoe
    if pattern == "first_last":
        return first + "_" + last          # jane_doe
    if pattern == "lastf":
        return last + first[0]             # doej
    if pattern == "last.first":
        return last + "." + first          # doe.jane
    if pattern == "firstl":
        return first + last[0]             # janed
    if pattern == "f.last":
        return first[0] + "." + last       # j.doe
    if pattern == "first-last":
        return first + "-" + last          # jane-doe
    raise ValueError(f"unknown email pattern {pattern}")


@dataclass
class MergedPerson:
    """One person after merging every appearance across a school's pages."""
    name: str
    credentials: List[str] = field(default_factory=list)
    # normalized title text -> (TitleInfo, url of the page it came from)
    titles: Dict[str, tuple] = field(default_factory=dict)
    email: str = ""
    email_source: str = ""
    office_email: str = ""
    phone: str = ""
    profile_url: str = ""
    source_url: str = ""


def _first_and_last(name):
    """("jane", "doe") for "Jane A. Doe", or None if the name is too short."""
    words = [w for w in name_tokens(name) if len(w) > 1]
    if len(words) < 2:
        return None
    return words[0], words[-1]


def merge_people(people):
    """Merge duplicate people. Returns a list of MergedPerson (in first-seen order)."""
    merged = {}          # key -> MergedPerson   (Python dicts remember insertion order)
    for person in people:
        if person.name:
            key = ("name", name_key(person.name))
        elif person.titles:
            key = ("title", norm_ws(person.titles[0].title).lower())     # title-only rows
        else:
            key = ("title", "")

        entry = merged.get(key)
        if entry is None:
            entry = MergedPerson(name=person.name, source_url=person.source_url)
            merged[key] = entry

        # Keep the most complete spelling of the name ("Ann B. Lee" over "Ann Lee").
        if person.name and len(person.name) > len(entry.name):
            entry.name = person.name

        for credential in person.credentials:
            if credential not in entry.credentials:
                entry.credentials.append(credential)

        for title_info in person.titles:
            title_key = norm_ws(title_info.title).lower()
            existing = entry.titles.get(title_key)
            # Keep a title we found inside the person's card over a guessed one.
            if existing is None or (title_info.anchored and not existing[0].anchored):
                entry.titles[title_key] = (title_info, person.source_url)

        # Email: take the first one, but a "listed" email beats an earlier guessed one.
        if person.email:
            if not entry.email:
                entry.email = person.email
                entry.email_source = person.email_source
            elif entry.email_source != "listed" and person.email_source == "listed":
                entry.email = person.email
                entry.email_source = person.email_source

        if person.office_email and not entry.office_email:
            entry.office_email = person.office_email
        if person.phone and not entry.phone:
            entry.phone = person.phone
        if person.profile_url and not entry.profile_url:
            entry.profile_url = person.profile_url
    return list(merged.values())


def infer_emails(merged_people, families, min_examples=2):
    """Guess missing emails from the school's own pattern.

    For every person with a LISTED email on the school's domain, check which known
    pattern produced it (jane.doe -> "first.last"). If one (pattern, domain) pair has at
    least `min_examples` supporters, use it for everyone without an email.
    Returns (pattern, domain, count) or None if no pattern was strong enough.
    """
    votes = Counter()          # (pattern, domain) -> number of people who fit it
    for person in merged_people:
        if not (person.email and person.email_source == "listed" and person.name):
            continue
        first_last = _first_and_last(person.name)
        if first_last is None:
            continue
        first, last = first_last
        username, domain = person.email.split("@", 1)
        if families and not host_in_families(domain, families):
            continue                       # an outside address (e.g. a hospital) tells us nothing
        for pattern in EMAIL_PATTERN_NAMES:
            if make_email_username(pattern, first, last) == username.lower():
                votes[(pattern, domain)] += 1
                break

    if not votes:
        return None
    (pattern, domain), count = votes.most_common(1)[0]
    if count < min_examples:
        return None

    for person in merged_people:
        if person.name and not person.email:
            first_last = _first_and_last(person.name)
            if first_last is not None:
                first, last = first_last
                person.email = make_email_username(pattern, first, last) + "@" + domain
                person.email_source = "inferred"
    return pattern, domain, count


def rate_confidence(name, anchored, email_source):
    """high   = name + title in one card + a listed email that matches the name
       medium = name + title in one card, but no email, or an email in the card that
                doesn't match the name (possibly an assistant's)
       low    = anything guessed (no name, title found outside the card, inferred email)"""
    if not name or not anchored or email_source == "inferred":
        return "low"
    if email_source == "listed":
        return "high"
    return "medium"


def _priority_of(entry):
    """Sort key for (TitleInfo, source_url) pairs: lowest priority number first."""
    title_info, _source = entry
    return title_info.priority


def _row_sort_key(row):
    """Sort rows by priority, then named people before title-only rows, then name."""
    return (int(row["priority"]), row["name"] == "", row["name"].lower())


def build_rows(people, school, school_url, config, date, infer=False, families=None):
    """Turn one school's people into CSV rows (dicts), filtered and sorted."""
    output = config["output"]
    wanted_priorities = set(output["priorities"])
    min_confidence = CONFIDENCE_RANK[output["min_confidence"]]

    merged = merge_people(people)
    if infer:
        infer_emails(merged, families or set(), config["infer_emails"]["min_examples"])

    rows = []
    for person in merged:
        # This person's titles in the wanted priorities, most important first.
        titles = []
        for entry in person.titles.values():
            if entry[0].priority in wanted_priorities:
                titles.append(entry)
        titles.sort(key=_priority_of)
        if not titles:
            continue

        email_source = person.email_source
        if not person.name and person.office_email and not email_source:
            email_source = "office"
        common = {
            "school": school.get("name", ""),
            "state": school.get("state", ""),
            "degree": school.get("degree", ""),
            "school_url": school_url,
            "date_pulled": date,
            "name": person.name,
            "credentials": ", ".join(person.credentials),
            "email": person.email,
            "email_source": email_source,
            "office_email": person.office_email,
            "phone": person.phone,
            "profile_url": person.profile_url,
        }

        if output["row_mode"] == "person":
            # One row per person; all titles joined with " | ".
            best_title, best_source = titles[0]
            any_anchored = False
            for title_info, _source in titles:
                if title_info.anchored:
                    any_anchored = True
            row = dict(common)
            row["title"] = " | ".join(title_info.title for title_info, _source in titles)
            row["role_category"] = best_title.category
            row["priority"] = best_title.priority
            row["source_url"] = best_source
            row["confidence"] = rate_confidence(person.name, any_anchored, person.email_source)
            if CONFIDENCE_RANK[row["confidence"]] >= min_confidence:
                rows.append(row)
        else:
            # One row per (person, title).
            for title_info, source in titles:
                row = dict(common)
                row["title"] = title_info.title
                row["role_category"] = title_info.category
                row["priority"] = title_info.priority
                row["source_url"] = source
                row["confidence"] = rate_confidence(person.name, title_info.anchored, person.email_source)
                if CONFIDENCE_RANK[row["confidence"]] >= min_confidence:
                    rows.append(row)

    rows.sort(key=_row_sort_key)
    return rows
