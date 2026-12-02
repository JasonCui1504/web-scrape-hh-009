"""
output_files.py: write contacts.csv, schools_report.csv and (optionally)
contacts_by_school.xlsx.

Crash safety: rows are written and flushed to disk as soon as each school finishes, so
if the laptop sleeps or the program crashes you keep everything done so far. At the end,
finalize() re-reads both files, sorts them, and rewrites them "atomically": it writes a
temporary file and then swaps it in, so you never end up with a half-written file.

Windows note: Excel locks a CSV while it's open, and then nothing else can write it. We
catch that and tell you to close the file instead of crashing.

Files are written as "utf-8-sig" (UTF-8 with a marker at the start) so Excel shows
accented names (José, Müller) correctly.
"""
import csv
import os
import re
import shutil
import threading

from .settings import REPORT_COLUMNS, STATUSES

ENCODING = "utf-8-sig"


class OutputLockedError(Exception):
    """An output file is open in another program (usually Excel on Windows)."""


def _open_for_writing(path):
    try:
        return open(path, "w", newline="", encoding=ENCODING)
    except PermissionError:
        raise OutputLockedError(f"Can't write {path}. Is it open in Excel? Close it and run again.")


def read_csv(path):
    """Read a CSV file into a list of dicts (one per row), with spaces trimmed."""
    rows = []
    with open(path, newline="", encoding=ENCODING) as f:
        for row in csv.DictReader(f):
            clean = {}
            for key, value in row.items():
                clean[(key or "").strip()] = (value or "").strip()
            rows.append(clean)
    return rows


def write_csv_atomically(path, columns, rows):
    """Write rows to `path` via a temporary file, then swap it in."""
    temp_path = path + ".tmp"
    with _open_for_writing(temp_path) as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    try:
        os.replace(temp_path, path)
    except PermissionError:
        raise OutputLockedError(f"Can't replace {path}. Is it open in Excel? "
                                f"Close it; the sorted results are in {temp_path}.")


class OutputWriter:
    """Writes contacts and report rows as each school finishes (thread-safe).

    merge_school_names: when re-running some schools (--only-from), pass their names.
    Existing rows for OTHER schools are kept; rows for these schools are replaced. A
    .bak.csv copy of each old file is saved first.
    """

    def __init__(self, out_dir, columns, merge_school_names=None):
        os.makedirs(out_dir, exist_ok=True)
        self.contacts_path = os.path.join(out_dir, "contacts.csv")
        self.report_path = os.path.join(out_dir, "schools_report.csv")
        self.columns = columns
        self.lock = threading.Lock()      # several worker threads may finish at once

        kept_contacts = []
        kept_report = []
        if merge_school_names is not None:
            rerun = set()
            for name in merge_school_names:
                rerun.add(name.lower())
            kept_contacts = self._keep_other_schools(self.contacts_path, "school", rerun)
            kept_report = self._keep_other_schools(self.report_path, "name", rerun)

        self.contacts_file = _open_for_writing(self.contacts_path)
        self.contacts_writer = csv.DictWriter(self.contacts_file, fieldnames=columns, extrasaction="ignore")
        self.contacts_writer.writeheader()
        for row in kept_contacts:
            self.contacts_writer.writerow(row)

        self.report_file = _open_for_writing(self.report_path)
        self.report_writer = csv.DictWriter(self.report_file, fieldnames=REPORT_COLUMNS, extrasaction="ignore")
        self.report_writer.writeheader()
        for row in kept_report:
            self.report_writer.writerow(row)

        self.contacts_file.flush()
        self.report_file.flush()

    @staticmethod
    def _keep_other_schools(path, school_column, rerun_names):
        """Back up `path` and return its rows for schools NOT being re-run."""
        if not os.path.exists(path):
            return []
        backup_path = path[:-len(".csv")] + ".bak.csv"
        shutil.copyfile(path, backup_path)
        kept = []
        for row in read_csv(path):
            if (row.get(school_column) or "").lower() not in rerun_names:
                kept.append(row)
        return kept

    def write(self, rows, report_row):
        """Save one finished school (called from the main thread as results arrive)."""
        with self.lock:
            for row in rows:
                self.contacts_writer.writerow(row)
            self.report_writer.writerow(report_row)
            self.contacts_file.flush()            # push to disk now (crash safety)
            self.report_file.flush()

    def finalize(self, make_xlsx=True):
        """Close, sort and rewrite both CSVs; build the .xlsx if possible.
        Returns (contacts, report, xlsx_path_or_None)."""
        self.contacts_file.close()
        self.report_file.close()

        contacts = read_csv(self.contacts_path)
        contacts.sort(key=_contact_sort_key)
        write_csv_atomically(self.contacts_path, self.columns, contacts)

        report = read_csv(self.report_path)
        report.sort(key=_report_sort_key)
        write_csv_atomically(self.report_path, REPORT_COLUMNS, report)

        xlsx_path = None
        if make_xlsx:
            path = os.path.join(os.path.dirname(self.contacts_path), "contacts_by_school.xlsx")
            try:
                xlsx_path = write_xlsx(path, self.columns, contacts, report)
            except PermissionError:
                raise OutputLockedError(f"Can't write {path}. Is it open in Excel? Close it and run again "
                                        f"(the CSV files are already saved).")
        return contacts, report, xlsx_path


def _contact_sort_key(row):
    """School A-Z, then priority 1..5, then named before unnamed, then name A-Z."""
    priority_text = row.get("priority") or ""
    priority = int(priority_text) if priority_text.isdigit() else 99
    name = row.get("name", "")
    return (row.get("school", "").lower(), priority, name == "", name.lower())


def _report_sort_key(row):
    """ok first, then partial, no_contacts, no_url, error; then school name."""
    status = row.get("status")
    order = STATUSES.index(status) if status in STATUSES else len(STATUSES)
    return (order, row.get("name", "").lower())


def write_xlsx(path, columns, contacts, report):
    """Excel workbook: a Summary sheet, an All-contacts sheet, and one sheet per school.
    Skipped (returns None) if the optional openpyxl package isn't installed."""
    try:
        from openpyxl import Workbook
    except ImportError:
        return None

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    summary.append(REPORT_COLUMNS)
    for row in report:
        summary.append([row.get(column, "") for column in REPORT_COLUMNS])

    everyone = workbook.create_sheet("All contacts")
    everyone.append(columns)
    for row in contacts:
        everyone.append([row.get(column, "") for column in columns])

    rows_by_school = {}
    for row in contacts:
        school = row.get("school", "")
        if school not in rows_by_school:
            rows_by_school[school] = []
        rows_by_school[school].append(row)

    used_sheet_names = {"summary", "all contacts"}
    for school, school_rows in rows_by_school.items():
        # Excel sheet names: max 31 characters, no [ ] * ? / \ :, and must be unique.
        base = re.sub(r"[\[\]\*\?/\\:]", "", school)[:28] or "school"
        sheet_name = base
        number = 2
        while sheet_name.lower() in used_sheet_names:
            sheet_name = f"{base[:25]}~{number}"
            number += 1
        used_sheet_names.add(sheet_name.lower())

        sheet = workbook.create_sheet(sheet_name)
        sheet.append(columns)
        for row in school_rows:
            sheet.append([row.get(column, "") for column in columns])

    workbook.save(path)
    return path
