"""
rank_contacts.py: flag and sort contacts by how directly they run UME day to day.

Standalone: it only needs Python. It reads the scraper's contacts CSV and writes a copy
with extra columns. It REMOVES NO ROWS. You filter in Excel on the flag columns.

    python rank_contacts.py output/contacts.csv
    python rank_contacts.py output/contacts.csv -o ranked.csv
    python rank_contacts.py --explain "Assistant Dean of Medical Education"

Columns added:
    ume_tier       1-5 (1 = best target). See TIERS below.
    ume_tier_label what the tier means
    ume_reason     which rule decided it, and on which part of the title
    keep_strict    Y if tier 1           (Assistant/Associate Deans running UME)
    keep_balanced  Y if tier 1-2         (+ Directors of curriculum / med ed / assessment)
    keep_broad     Y if tier 1-3         (+ ops staff, accreditation, senior oversight)
    school_rank    1 = this school's best contact, 2 = next best, ...
    top_per_school Y on each school's best contact (the most aggressive filter)

Rows are sorted by school, then tier, then the scraper's own priority.

A title can hold several roles joined by " | " or ";". Each role is checked on its own
and the title gets the best tier of any of them.
"""
import argparse
import csv
import os
import re
import sys

ENCODING = "utf-8-sig"   # same as the scraper, so Excel shows accented names

TIERS = {
    1: "Core UME leader (Asst/Assoc Dean)",
    2: "UME director",
    3: "Secondary UME (ops staff / accreditation / senior oversight)",
    4: "Adjacent (IT, student affairs, top dean, clerkship)",
    5: "Off-target",
}

# Subjects that mean "runs undergraduate medical education".
SUBJ = (
    r"(?:undergraduate\s+medical\s+education|medical\s+education|UME|MD\s+program|DO\s+program"
    r"|curricul(?:um|ar)(?:\s+affairs)?"
    r"|(?:pre-?clinical|clinical)\s+(?:education|sciences?|curriculum|years?|medical\s+education)"
    r"|academic\s+affairs|educational\s+affairs|medical\s+student\s+education"
    r"|(?:evaluation|assessment)(?:\s+(?:and|&)\s+(?:evaluation|assessment))?"
    r"|student\s+medical\s+education|foundational\s+sciences|biomedical\s+education)"
)
# Joins a role word to its subject: "Dean of", "Dean for the", "Dean, ", "Dean -"
JOIN = r"\b[\s,:\-–]*(?:of|for|,)?\s*(?:the\s+)?"


def rx(pattern):
    return re.compile(pattern, re.IGNORECASE)


# Rules are checked IN ORDER for each part of a title; the first match decides that part.
# (tier, reason, regex)
RULES = [
    # --- off-target: not UME at all ---
    (5, "GME/CME/residency", rx(r"\b(?:residency|graduate\s+medical|GME|CME|continuing\s+(?:medical\s+)?education"
                                r"|fellowship\s+program)\b")),
    (5, "former/emeritus", rx(r"\b(?:former|emerit\w*|retired)\b")),

    # --- tier 4: too senior to handle day-to-day issues ---
    (4, "too senior", rx(r"\b(?:vice\s+dean|executive\s+dean|interim\s+dean|dean\s+ad\s+interim|campus\s+dean"
                         r"|provost|president|chancellor)\b")),
    (4, "too senior (Dean)", rx(r"^(?:the\s+)?dean\b(?!\s+(?:of|for)\s+" + SUBJ + r")")),
    # --- tier 4: UME-adjacent but not the owner ---
    (4, "student affairs/admissions", rx(r"\b(?:student\s+affairs|student\s+services|admissions?|enrollment"
                                         r"|financial\s+aid|diversity|inclusion|wellness|academic\s+support|learning\s+specialist|tutoring)\b")),
    (4, "clerkship/course director", rx(r"\b(?:clerkship|course|block|module)\s+(?:co-?)?director\b")),

    # --- tier 1: the target ---
    (1, "Asst/Assoc Dean of UME subject",
     rx(r"\b(?:senior\s+)?(?:associate|assistant)\s+dean" + JOIN + SUBJ)),
    (1, "Asst/Assoc Dean of UME subject",
     rx(r"\b" + SUBJ + r"\s*[,\-–]?\s*(?:senior\s+)?(?:associate|assistant)\s+dean\b")),

    # --- tier 3 checks that must beat the generic Director rule ---
    (3, "Asst/Assoc Director (UME)",
     rx(r"\b(?:associate|assistant|deputy)\s+director" + JOIN + SUBJ)),
    (3, "support staff (UME)",
     rx(r"\b(?:coordinator|specialist|assistant\s+to|administrat\w*|manager|analyst|officer)\b.*" + SUBJ
        + r"|" + SUBJ + r".*\b(?:coordinator|specialist|administrat\w*|manager|analyst)\b")),

    # --- tier 2: directors ---
    (2, "Director of UME subject",
     rx(r"\bdirector" + JOIN + SUBJ + r"|\b" + SUBJ + r"\s+director\b")),

    # --- tier 3: everything else close to UME ---
    (3, "accreditation", rx(r"\baccredit\w*|\bLCME\b|\bCOCA\b|\beducation(?:al)?\s+(?:quality|effectiveness)\b")),
    (3, "senior oversight (Dean for Education)", rx(r"\bdean\b.*\beducation\b")),

    # --- tier 4: adjacent ---
    (4, "ed tech / IT", rx(r"\b(?:information|technolog\w*|IT|CIO|systems|instructional\s+design\w*"
                           r"|learning\s+management|e-?learning)\b")),
    (4, "registrar/scheduling", rx(r"\b(?:registrar|scheduling|records)\b")),
    (4, "other dean", rx(r"\bdean\b")),
]

PART_SPLIT = re.compile(r"\s*[|;]\s*")


def classify(title):
    """Return (tier, reason) for a whole title (best tier over its parts)."""
    best = (5, "no rule matched")
    for part in PART_SPLIT.split(title or ""):
        part = part.strip()
        if not part:
            continue
        for tier, reason, regex in RULES:
            if regex.search(part):
                if tier < best[0]:
                    best = (tier, f"{reason}: {part!r}")
                break
    return best


def explain(title):
    print(f"TITLE: {title!r}")
    for part in PART_SPLIT.split(title or ""):
        part = part.strip()
        if not part:
            continue
        hit = next(((t, r) for t, r, regex in RULES if regex.search(part)), None)
        print(f"  part {part!r}: " + (f"tier {hit[0]} ({hit[1]})" if hit else "no rule -> tier 5"))
    tier, reason = classify(title)
    print(f"  RESULT: tier {tier} - {TIERS[tier]}")


def _int(value, default=99):
    try:
        return int(str(value).strip())
    except ValueError:
        return default


CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}


def rank_rows(rows):
    for row in rows:
        tier, reason = classify(row.get("title", ""))
        row["ume_tier"] = tier
        row["ume_tier_label"] = TIERS[tier]
        row["ume_reason"] = reason
        row["keep_strict"] = "Y" if tier <= 1 else ""
        row["keep_balanced"] = "Y" if tier <= 2 else ""
        row["keep_broad"] = "Y" if tier <= 3 else ""

    def sort_key(row):
        return (
            (row.get("school") or "").lower(),
            row["ume_tier"],
            _int(row.get("priority")),
            CONFIDENCE_ORDER.get((row.get("confidence") or "").lower(), 3),
            0 if row.get("email") else 1,
            (row.get("name") or "").lower(),
        )

    rows.sort(key=sort_key)

    # rank within each school (rows are already in order)
    current_school, n = None, 0
    for row in rows:
        school = (row.get("school") or "").lower()
        n = n + 1 if school == current_school else 1
        current_school = school
        row["school_rank"] = n
        # only flag a top pick if it is a real UME contact (tier 1-3)
        row["top_per_school"] = "Y" if n == 1 and row["ume_tier"] <= 3 else ""
    return rows


NEW_COLUMNS = ["ume_tier", "ume_tier_label", "keep_strict", "keep_balanced", "keep_broad",
               "school_rank", "top_per_school", "ume_reason"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", nargs="?", help="contacts CSV from the scraper")
    parser.add_argument("-o", "--output", help="output CSV (default: <input>_ranked.csv)")
    parser.add_argument("--explain", metavar="TITLE", help="show how one title is classified, then exit")
    args = parser.parse_args(argv)

    if args.explain is not None:
        explain(args.explain)
        return 0
    if not args.input:
        parser.error("give a contacts CSV, or --explain TITLE")

    with open(args.input, newline="", encoding=ENCODING) as f:
        sample = f.read(4096)
        f.seek(0)
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;") if sample else csv.excel
        reader = csv.DictReader(f, dialect=dialect)
        columns = list(reader.fieldnames or [])
        rows = list(reader)
    if "title" not in columns:
        sys.exit(f"ERROR: {args.input} has no 'title' column (columns: {columns})")

    rank_rows(rows)

    # put the new flags right after 'priority' (or 'title') so they're easy to see in Excel
    anchor = "priority" if "priority" in columns else "title"
    base = [c for c in columns if c not in NEW_COLUMNS]
    i = base.index(anchor) + 1
    out_columns = base[:i] + NEW_COLUMNS + base[i:]

    output = args.output or os.path.splitext(args.input)[0] + "_ranked.csv"
    try:
        with open(output, "w", newline="", encoding=ENCODING) as f:
            writer = csv.DictWriter(f, fieldnames=out_columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    except PermissionError:
        sys.exit(f"ERROR: can't write {output}. Is it open in Excel? Close it and run again.")

    counts = {t: sum(1 for r in rows if r["ume_tier"] == t) for t in TIERS}
    schools = {(r.get("school") or "").lower() for r in rows}
    print(f"Wrote {len(rows)} rows ({len(schools)} schools) to {output}")
    for t, label in TIERS.items():
        print(f"  tier {t}: {counts[t]:5d}  {label}")
    print(f"  keep_strict   : {sum(r['keep_strict'] == 'Y' for r in rows)}")
    print(f"  keep_balanced : {sum(r['keep_balanced'] == 'Y' for r in rows)}")
    print(f"  keep_broad    : {sum(r['keep_broad'] == 'Y' for r in rows)}")
    print(f"  top_per_school: {sum(r['top_per_school'] == 'Y' for r in rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
