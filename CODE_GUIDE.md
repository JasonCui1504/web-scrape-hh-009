# Code guide

This guide is for reading and changing the code. It assumes you know the basics of
programming at the level of an intro data-structures course (Stanford's CS 106B or
similar): loops, functions, classes, recursion, maps/sets/vectors, queues and trees. Where
Python differs from C++, the difference is explained.

For a non-technical description of what the program does, see
[HOW_IT_WORKS.md](HOW_IT_WORKS.md).

---

## 1. The big picture

```
scraper.py  main()
  │
  ├─ settings.load_config()      config.yaml  →  one big nested dict ("the config")
  ├─ schools.load_schools()      schools.csv  →  list of dicts, one per school
  ├─ schools.select_schools()    apply --n, --only-state, --only-from ...
  │
  ├─ for each school, in a thread pool (several at once):
  │     crawler.crawl_school(school, context)
  │        ├─ fetcher.get(url)              download one page politely
  │        ├─ page_reader.Extractor         find the people on that page
  │        ├─ links.LinkScorer              score that page's links → priority queue
  │        └─ results.build_rows()          merge duplicates, filter → CSV rows
  │
  └─ output_files.OutputWriter    save each school's rows as soon as it finishes
```

| Module | One-line job | Read it if you want to change... |
|---|---|---|
| `scraper.py` | Command-line options; runs schools in parallel; Ctrl+C | flags, the run loop |
| `medscraper/settings.py` | Constants; load + validate `config.yaml` | new config settings |
| `medscraper/text_tools.py` | HTML → lines of text; find emails/phones; match email↔name | how text/emails are read |
| `medscraper/urls.py` | URL clean-up; "is this host part of the school's site?" | site boundaries |
| `medscraper/rules.py` | Is this text a name? a title? which category? | recognition/classification logic |
| `medscraper/page_reader.py` | Find the people on ONE page (the core algorithm) | layouts that are misread |
| `medscraper/links.py` | Score links | which pages get visited |
| `medscraper/fetcher.py` | Downloads, robots.txt, rate limit, retries, `--js` | network behaviour |
| `medscraper/search.py` | DuckDuckGo lookups | URL resolution |
| `medscraper/crawler.py` | Crawl ONE school (best-first search) | crawl strategy, report notes |
| `medscraper/results.py` | Merge people, infer emails, build rows, confidence | output rows |
| `medscraper/output_files.py` | Write CSV/XLSX safely | output format |
| `medscraper/schools.py` | Read `schools.csv`, filters | input handling |

**Most tuning needs no code changes.** Classification words, exclusions, link keywords,
probe paths and limits all live in `config.yaml`. Change the code only when a whole
*layout* is misread.

---

## 2. Python features you'll see (with C++/106B equivalents)

| Python | Meaning | C++ / 106B equivalent |
|---|---|---|
| `[]`, `list` | resizable array | `Vector` |
| `{}` with `key: value`, `dict` | hash map; **keeps insertion order** | `HashMap` (ordered, like `Map` in insertion order) |
| `set()` | hash set | `HashSet` |
| `x in container` | membership test | `.contains(x)` |
| `for item in items:` | loop over elements | range-based `for (auto item : items)` |
| `for i, item in enumerate(items):` | loop with index | classic `for (int i...)` |
| `None` | "no value" | `nullptr` / empty |
| `def f(a, b=3):` | function with a default argument | same idea |
| `return a, b` and `x, y = f()` | return several values as a tuple | `pair`/`struct` return |
| `@dataclass class Person: name: str = ""` | a struct with named fields and an automatic constructor | `struct Person { string name = ""; };` |
| `class ParsedName(NamedTuple)` | an immutable struct that is also a tuple (`p.name` or `p[0]`) | `const struct` |
| `self` | the current object | `this` |
| `f"Hello {name}"` | string formatting | `"Hello " + name` |
| `try: ... except SomeError as e:` | catch an exception | `try { } catch (SomeError& e) { }` |
| `with open(path) as f:` | use a resource and close it automatically | RAII / destructor |
| `with lock:` | hold a lock for the indented block | `lock_guard` |
| `re.compile(r"...")` | a compiled regular expression | `std::regex` |
| `import heapq` | min-heap functions on a list | `PriorityQueue` (but min-first) |

A few things that may look odd:

* **Raw strings** `r"\bdean\b"`: the `r` means backslashes are kept literally, which
  is what regexes want.
* **`id(obj)`**: a unique number for an object. Used as a map key for HTML elements
  (see section 4).
* **`dict.get(key, default)`**: look up a key and return `default` if it's missing
  (no exception).
* **List comprehension** `[x for x in items if test(x)]`: a compact loop that
  builds a list. It's only used for short filters; longer logic is written as ordinary
  loops.

### Regular expressions in 60 seconds

Most rules are regexes. The pieces used here:

| Regex | Matches |
|---|---|
| `dean` | the letters "dean" anywhere (case-insensitive in this program) |
| `\bdean\b` | "dean" as a whole word (`\b` = word boundary) |
| `a\|b` | a or b |
| `(?:a\|b)` | group without capturing |
| `[A-Z]`, `[^a-z]` | one char in a range / not in a range |
| `x?`, `x*`, `x+`, `x{2,4}` | optional / 0+ / 1+ / 2 to 4 times |
| `^`, `$` | start / end of the text |
| `(?<!under)graduate` | "graduate" **not** preceded by "under" |
| `(?-i:\bUME\b)` | case-**sensitive** part (so "ume" in lowercase text doesn't match) |

Test any job title against the rules with
`python scraper.py --explain "Associate Dean for Curriculum"`.

---

## 3. Key algorithm 1: turning HTML into lines (`text_tools.text_lines`)

HTML is a tree. A browser starts a new line at *block* elements (`<div>`, `<p>`, `<li>`,
`<td>`, headings...) and at `<br>`, but not at *inline* ones (`<a>`, `<span>`,
`<strong>`). `text_lines` is a **recursive tree walk** that appends text pieces to a
list and drops a marker (`"\x00"`) wherever a new line starts. At the end it splits on
the marker:

```
<div><h3>Jane <b>Doe</b></h3><p>Associate Dean</p></div>
→ pieces: ["\x00", "\x00", "Jane ", "Doe", "\x00", "\x00", "Associate Dean", "\x00", "\x00"]
→ lines:  ["Jane Doe", "Associate Dean"]
```

Two extra rules mimic CSS: inline tags whose class contains `name`/`title`/`email`...
count as blocks, and two inline tags touching with no space between them are put on
separate lines.

## 4. Key algorithm 2: finding a person's card (`page_reader.py`)

**Step A: candidates.** Visit every element whose text is a single short line and ask
the rulebook whether that line is a whole person (`Jane Doe, MD - Dean`), a name, or a
title.

**Step B: count names per ancestor.** For each name element, walk up its parents and
add 1 to `names_inside[id(ancestor)]`. Afterwards, `names_inside[id(e)]` says how many
people are inside element `e`.

> Why `id(...)`? BeautifulSoup elements compare equal when their HTML is equal, so two
> identical `<div class="card">` would be the same map key. `id()` is unique per object.

**Step C: grow the card.** From the name element, move to the parent, then the
grandparent... and stop **before** any element whose `names_inside` count is greater
than 1. That element would contain a second person. At each step, look for a title among
the lines. This is what prevents "crossing into a neighbour's title":

```
<div class="grid">                 names_inside = 2   ← never reached
  <div class="card">               names_inside = 1   ← Jane's card stops here
    <h3>Jane Doe</h3>              (the name element)
    <p>Associate Dean</p>          ← Jane's title
  </div>
  <div class="card"><h3>John Roe</h3><p>Registrar</p></div>
</div>
```

**Step D: flat layouts (no card wrapper).** `<dl><dt>Title</dt><dd>Name</dd>...` or
`<h4>Name</h4><p>Title</p><h4>Name</h4>...` keep everyone in one parent, so the card
can't grow. `_sibling_segment` labels the siblings **N** (has a name), **T** (title) or
**O** (other), then counts how often a name is directly *followed* vs. *preceded* by a
title to decide whether the page is "name-first" or "title-first", and takes this
person's slice of siblings accordingly.

**Step E: contact details** (email, phone, profile link) are only taken from the
person's own region. An email must either be inside the card or have a username that
matches the person's name (`email_matches_name`). Office inboxes (`meded@`) go to a
separate column.

**Step F: titles nobody claimed** become rows with no name and low confidence.

## 5. Key algorithm 3: crawling a school (`crawler.py`)

A **best-first search** using a priority queue (`PageQueue`, a wrapper around Python's
`heapq`):

```
push(start page, score 1000); push(each probe path like /leadership, score 5)
while queue not empty and pages_fetched < max_pages:
    url = pop highest score
    download (fetcher.get); skip if blocked/error/already seen/off-site
    people += extractor.extract(page)
    for each link on the page with score >= min_link_score:
        push(link, link score + bonus)        # if not seen before
```

`heapq` is a *min*-heap, so we push `-score`. A running counter breaks ties so equal
scores come out first-in, first-out.

## 6. Key algorithm 4: polite, thread-safe rate limiting (`fetcher.py`)

Several threads share one `Fetcher`. For each host it keeps the earliest time the next
request may go out. Under a lock, a thread *reserves* the next slot and pushes the
"next allowed" time forward by the delay; then it releases the lock and sleeps until its
slot. Holding the lock only for the bookkeeping, never during the sleep or download, means
threads crawling other schools are never blocked.

robots.txt is downloaded once per site (with a per-site lock so two threads don't both
fetch it) and cached.

## 7. Concurrency and Ctrl+C (`scraper.py`)

`ThreadPoolExecutor` runs `crawl_school(...)` for several schools at once. `submit()`
returns a **future**, a placeholder for a result that isn't ready yet. The main thread
loops on `wait(pending, timeout=1.0)`, writing each school's rows as it finishes. The
short timeout lets Ctrl+C be noticed promptly. On Ctrl+C the main thread:

1. sets a shared `threading.Event` (`stop_event`); each crawler checks it before every page;
2. cancels schools that haven't started yet;
3. collects the schools that were mid-crawl (marked `error` + "interrupted" so a rerun picks them up);
4. sorts and saves the output files.

## 8. Data types that flow through the program

```
FetchResult      fetcher.py      url, final_url, status, content (bytes), error, robots_blocked
PageResult       page_reader.py  people: [Person], emails, office_emails, js_shell, ...
Person           page_reader.py  name, credentials, titles: [TitleInfo], email, email_source,
                                 office_email, phone, profile_url, source_url
TitleInfo        page_reader.py  title, category, priority, anchored (found inside the card?)
MergedPerson     results.py      one person after merging all their appearances
row (dict)       results.py      one line of contacts.csv
report (dict)    crawler.py      one line of schools_report.csv
```

## 9. Debugging one school or one page

From the project folder, start Python (`python`) and paste:

```python
import scraper as S, requests
cfg = S.load_config()
ex = S.Extractor(S.Rules(cfg))
url = "https://www.example.edu/about/leadership"
html = requests.get(url, headers={"User-Agent": "MedSchoolContactsBot/1.0 (contact: you@yourfirm.com)"}).content
result = ex.extract(html, url)
for p in result.people:
    print(p.name, "|", [(t.title, t.priority) for t in p.titles], "|", p.email)
```

To see the lines the extractor works with:

```python
from bs4 import BeautifulSoup
from medscraper.text_tools import text_lines
print(text_lines(BeautifulSoup(html, "lxml").body)[:80])
```

Or crawl just that school, with more logging:

```bash
python scraper.py --contact you@yourfirm.com --only-name "Emory" --out-dir output/debug -v
```

## 10. Changing things safely

1. Reproduce the problem with `--explain`, `--explain-name` or the snippet above.
2. If it's a word or pattern, change `config.yaml` (no code).
3. If it's a layout, add a test to `test_extract.py` with a small HTML copy of the
   layout, see it fail, fix `page_reader.py`, and see it pass.
4. Run all tests (`python -m unittest test_extract -v` or `run_tests.bat`).

When you add a config setting: read it where it's used (`config["section"]["key"]`), add
a check in `settings.validate_config`, and document it with a comment in `config.yaml`.
