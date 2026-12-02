# Medical school contact finder

Crawls US medical school websites (public pages only) and builds a list of people you could
contact for a survey: names, titles, emails, phones and profile links, with a role category,
priority, and confidence for every row. Everything it looks for is set in `config.yaml`.

* New to this? Read **[HOW_IT_WORKS.md](HOW_IT_WORKS.md)** first. It's a plain-English,
  step-by-step walkthrough.
* Want to read or change the code? **[CODE_GUIDE.md](CODE_GUIDE.md)** explains every
  module, the main algorithms and the Python features used.

### What's in this folder

| Path | Purpose |
|---|---|
| `scraper.py` | The program you run (command-line options, parallel runs). |
| `medscraper/` | The code, split into small modules: see CODE_GUIDE.md. |
| `config.yaml` | Every rule and setting, with comments. Edit this to customize. |
| `schools.csv` | The list of schools (name, state, url, alt_url, degree). |
| `test_extract.py` | Offline tests. |
| `*.bat` | Double-click helpers for Windows. |
| `requirements.txt` | The Python packages needed. |

---

## 1. Setup on Windows (one time, ~5 minutes)

1. **Install Python** (3.10 or newer) from <https://www.python.org/downloads/>.
   On the first installer screen, tick **"Add python.exe to PATH"**, then click *Install Now*.
2. **Get this folder onto the laptop.** On GitHub use *Code → Download ZIP*, then right-click
   the ZIP → *Extract All*. Put it somewhere simple, e.g. `C:\Users\you\medscraper`.
3. **Double-click `setup_windows.bat`.** It creates a private Python environment (a
   `.venv` folder) and installs the packages. Re-running it is harmless.
4. **Double-click `run_tests.bat`.** The last line should say `OK`. No internet needed.

That's it. Day to day you only need these double-click files:

| File | What it does |
|---|---|
| `run_sample.bat` | Crawl 10 random schools (asks for your email). About 10 minutes. |
| `run_all.bat` | Crawl every school in `schools.csv`. About 2–3 hours. Keep the laptop plugged in and set it not to sleep. |
| `rerun_followups.bat` | Re-run only the schools that need attention (after you fix URLs in the report). |
| `run_tests.bat` | Offline self-check. |

Results appear in the **`output`** folder. **Close `contacts.csv` in Excel before
running again.** Excel locks open files; the program will tell you if that's the problem.
Press **Ctrl+C** in the black window to stop early: everything finished so far is saved.

### Using the command line instead (more options)

Open PowerShell in the folder (in File Explorer, click the address bar, type `powershell`,
press Enter), activate the environment, then run commands:

```bash
.venv\Scripts\activate
```

```bash
python scraper.py --help
```

If PowerShell refuses to run `activate` ("running scripts is disabled"), use Command Prompt
(`cmd`) instead, or run `.venv\Scripts\python.exe scraper.py ...` directly.

Mac/Linux: same commands, but use `python3 -m venv .venv` and `source .venv/bin/activate`.

Optional extras (`setup_windows.bat` already installs the first):

```bash
python -m pip install openpyxl
```

```bash
python -m pip install playwright
```

```bash
python -m playwright install chromium
```

`openpyxl` adds `contacts_by_school.xlsx`. Playwright enables `--js` for sites that build
their staff lists with JavaScript.

## 2. Running it

`--contact` is required. Use your real email: it goes into the User-Agent so site owners can
reach you.

Preview what would run (no network). Shows schools, URLs and every rule:

```bash
python scraper.py --dry-run --n 10 --seed 3
```

Test on 10 random schools:

```bash
python scraper.py --contact you@yourfirm.com --n 10 --seed 3
```

Full run (all ~187 schools in `schools.csv`; expect roughly 2–3 hours with the default polite delays):

```bash
python scraper.py --contact you@yourfirm.com
```

Filters (combine freely):

```bash
python scraper.py --contact you@yourfirm.com --only-state CA,NY --only-degree DO
```

```bash
python scraper.py --contact you@yourfirm.com --only-name "Emory|Tulane"
```

Use a preset (see `profiles:` in config.yaml):

```bash
python scraper.py --contact you@yourfirm.com --profile ume_only
```

Render JavaScript-heavy sites:

```bash
python scraper.py --contact you@yourfirm.com --only-name "Washington State" --js
```

Useful flags: `--out-dir`, `--workers`, `--delay`, `--max-pages`, `--max-depth`, `--timeout`,
`--priorities 1,2,3`, `--min-confidence medium`, `--row-mode person_title`,
`--infer-emails`, `--no-search`, `--no-xlsx`, `-v`.

### Input: `schools.csv`

`name,state,url,alt_url,degree`. `alt_url` is an optional second site, for schools split
across two websites (e.g. UCSF's medschool and meded sites). A blank `url` is looked up with
DuckDuckGo, skipping aggregators (Wikipedia, US News, AAMC, Niche, LinkedIn…). Always check
URLs found this way: they're flagged in the report notes.

### Output (in `output/` by default)

| File | What it is |
|---|---|
| `contacts.csv` | One row per person (or per person per title). Sorted by school, then priority. Written after every school, so a crash loses nothing. |
| `schools_report.csv` | One row per school: `status` (ok / partial / no_contacts / no_url / error), counts, `top_contacts` (a preview of the 3 best people), relevant office inboxes on the school's own domain, and **notes explaining what went wrong**. This is your follow-up list, not the contact list. |
| `contacts_by_school.xlsx` | Same data, one sheet per school (only if `openpyxl` is installed). |
| `run.log` | Detailed log. |

Contact columns: `school, state, degree, name, credentials, title, role_category, priority,
email, email_source, office_email, phone, profile_url, confidence, source_url, school_url,
date_pulled`.

* **email_source**:
  * `listed`: the address was printed on the page inside that person's card, or its
    username matches their name.
  * `listed_unmatched`: printed inside the person's card, but the username doesn't match
    their name (it may be an assistant's). Confidence `medium`; check before using.
  * `inferred`: a guess from the school's email pattern. Only with `--infer-emails`, and
    always confidence `low`. Never treat these as verified.
  * `office`: the row is a title with no name, and its email is an office inbox.
* **office_email**: shared inboxes found in the person's card (e.g. `meded@…`). These are
  never put in the personal `email` column.
* **confidence**:
  * `high`: name, title and a listed email that matches the name, all in one card.
  * `medium`: name and title, but no email (or an email that doesn't match the name).
  * `low`: something was guessed (inferred email, no name, name taken from a surrounding
    block, or more than 4 titles in one block).

## 3. Customizing the rules (`config.yaml`)

Every section is commented in the file. The ones you'll touch most:

* **`role_categories`**: name, priority, `include_regex` list, optional
  `require_leadership_word`. A title is checked against categories in priority order; first
  match wins. You can add your own category (e.g. a "Library" category at priority 4).
* **`exclude_regex`**: titles to drop (GME, residency, research, HR, finance, hospital…).
  It uses `(?<!under)graduate medical education` so "Undergraduate Medical Education" is not
  dropped.
* **`keep_regex`**: titles that are never excluded (e.g. "UME and GME" roles).
* **`leadership_words`**: words that count as leadership. `manager`/`coordinator` are on by
  default so you also get staff who run things; remove them for senior leaders only.
* **`link_keywords`** / **`bad_link_regex`**: how pages are found. Negative scores push
  pages away (GME, residency, news).
* **`context_exclude_regex`**: whole pages to ignore (residency, GME, board of trustees).
* **`probe_paths`** / **`section_probe_paths`**: common URLs tried on every site.
* **`crawl`**, **`output`**, **`search`**, **`infer_emails`**: limits, columns, filters.
* **`profiles`**: named presets used with `--profile`.

Override order (later wins): `config.yaml`, then `--config my_overrides.yaml`, then
`--profile`, then CLI flags. Dicts merge key by key; **lists replace**, so copy the whole
list when you change one. The config is validated on load, and a typo gives a clear error.

**Tune rules without re-crawling:**

```bash
python scraper.py --explain "Associate Dean for Undergraduate Medical Education"
```

```bash
python scraper.py --explain "Vice Chair, Academic Affairs" --explain "Director of Development"
```

```bash
python scraper.py --explain-name "Dr. Jane A. Doe, MD, PhD"
```

`--explain` prints whether the text looks like a job title, which exclude/keep regex
matched, which category it lands in, and which regex did it.

## 4. Fixing the long tail

After a run, open `schools_report.csv`, sort by `status`, and read `notes`:

| Note says | What it means | Fix |
|---|---|---|
| `bot challenge (e.g. Cloudflare)` | The site shows a "Just a moment…" check to automated visitors. The tool does not try to get around it. | Find the people page in your browser, or email the office directly. |
| `JS-rendered page(s) detected` | The staff list is loaded by JavaScript. | Rerun that school with `--js`. |
| `url lookup failed` / `no_url` | DuckDuckGo found nothing or blocked the query. | Put the URL in the report's `url` column. |
| `no person cards recognized` | Wrong site, or an unusual layout. | Put the URL of the actual leadership/staff page in `url`. |
| `partial` (no priority-1) | It found leaders, but no UME dean/director. | Find the "Office of Medical Education" or "Dean's Office" page and put it in `url`. |
| `N URL(s) blocked by robots.txt` | The site asks bots not to visit those pages. The tool obeys. | Check manually. |

Then rerun just those schools. Results are merged into the existing files, and a `.bak.csv`
copy of the previous files is kept:

```bash
python scraper.py --contact you@yourfirm.com --only-from output/schools_report.csv --status no_contacts,partial,no_url,error
```

The `url` you edit can be a deep link (e.g. `https://x.edu/medicine/about/leadership`).
Crawling starts there and prefers pages under that path.

If one layout is wrong at many schools, fix the rule, not the school: use `--explain` to see
why, adjust `config.yaml`, and add a fixture to `test_extract.py`.

## 5. Etiquette (built in)

* Obeys robots.txt (including Crawl-delay). An unreachable robots.txt counts as "don't crawl".
* At most one request per host per `delay_seconds` (default 1 s), across all threads.
* Honest User-Agent with your contact email.
* Public pages only. Never logs in. Skips LinkedIn and other social sites.
* Never disables TLS checks.
* One school failing never stops the run.

## 6. Results of the 10-school test (`--n 10 --seed 3`)

| School | Status | Priority-1 | Why / what's left |
|---|---|---|---|
| Emory | ok | 5 | |
| U. South Carolina (Columbia) | ok | 5 | |
| Albany Medical College | ok | 5 | |
| Charles R. Drew | ok | 2 | |
| Midwestern (CCOM) | ok | 1 | |
| UT Tyler | ok* | 2 | *after adding the URL manually (search was blocked from the test server) |
| Medical College of Wisconsin | partial | 0 | Curriculum deans found (priority 2). No UME-leadership page is linked; needs a manual URL. |
| Washington State | partial | 0 | Leadership list loads by JavaScript from a separate data server. Use `--js`. |
| UMass Chan | error | 0 | Cloudflare bot challenge on every page. Manual only. |
| Arkansas COM | error | 0 | Moved to `arcom.achehealth.edu` (blocked on the test server). Rerun from your machine with that URL. |
