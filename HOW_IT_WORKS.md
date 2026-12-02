# How the contact finder works, in plain English

Think of the tool as a very patient research assistant. You give it a list of medical
schools. It visits each school's website, reads the staff and leadership pages the way a
person would, and copies the relevant people into a spreadsheet. The rest of this page walks
through what it does, one step at a time.

---

## Step 1: Read your list of schools

It opens `schools.csv`. Each line is one school: its name, state, website, an optional
second website, and whether it is an MD or DO school.

* If you asked for a sample (`--n 10`), it picks 10 schools at random. The same `--seed`
  number always picks the same 10, so you can repeat a test exactly.
* If you added filters (only California, only DO schools…), it applies them first.
* **No website listed?** It does a quick DuckDuckGo search for the school's name. It ignores
  ranking and listing sites (Wikipedia, US News, LinkedIn…) and takes the school's own
  site, preferring `.edu` addresses. It marks that URL "verify" in the report so you can
  double-check it.

## Step 2: Load the rulebook

Everything the tool "knows" lives in `config.yaml`, a plain text file you can edit:

* **Which jobs you care about**, in five groups ranked by importance. They're tuned for a
  survey of UME software decision-makers: the people who run or buy for accreditation
  tracking, curriculum mapping, evaluations, student management, and enrollment &
  scheduling.
  1. UME and medical-education leaders (e.g. "Associate Dean for Undergraduate Medical
     Education", "Director of Medical Education", regional campus deans)
  2. Curriculum, assessment and accreditation (e.g. "Director, Curriculum Mapping",
     "Faculty Accreditation Lead", "Associate Dean, Clinical Education")
  3. Education technology and IT (e.g. "Instructional Technologist", "CIO")
  4. Registrar, scheduling and student affairs (e.g. "Registrar", "Clinical Scheduling
     Manager", "Associate Dean for Student Affairs")
  5. The medical school's dean and provosts, kept for reference and escalation
* **Which jobs to ignore**: residency and GME programs, research, fundraising, HR,
  marketing, finance, nursing, dental, pharmacy, hospital and patient-care roles, plus
  roles that don't decide on UME software: clerkship and course directors, simulation,
  admissions, administrative staff, executives, and titles with no subject ("Director").
* **Where to look** on a website: which link words are promising ("Leadership", "Dean's
  Office", "Medical Education") and which are a waste of time ("News", "Apply", "Give").
* **How hard to work**: pages per school, how long to wait between requests, and so on.

When it loads, it checks the rulebook for mistakes and tells you exactly what's wrong
instead of crashing halfway through a run.

## Step 3: Check it's allowed, and be polite

Before it reads any page on a site, it:

1. **Reads the site's `robots.txt`**, the file where a website says which pages robots
   may visit. If a page is off-limits, it skips it. If the file can't be reached at all, it
   plays safe and doesn't crawl that site.
2. **Introduces itself.** Every request carries a name tag, "MedSchoolContactsBot", with
   your email address, so a site owner can contact you.
3. **Waits its turn.** It never hits the same website more than about once a second, and
   longer if the site asks for that.
4. **Stays on public pages.** No logins, no LinkedIn, no getting around security checks.
   If a site puts up a "prove you're human" screen (like Cloudflare's "Just a moment…"),
   the tool stops and notes the school for you to handle manually.

## Step 4: Find the right pages

A medical school site can have thousands of pages; the tool reads about 50 per school. To
spend them well it works like someone skimming a site's menus:

1. **Start at the home page** (and the second website, if you listed one).
2. **Score every link** by its words. "Leadership" scores high, "Office of Medical
   Education" scores high, "Residency Programs" or a news headline scores below zero.
3. **Visit the best-scoring link first**, then score the links on *that* page, and so on.
   It follows links up to three clicks deep and stays on the school's own domain.
4. **Try common addresses directly**: `/leadership`, `/about/administration`,
   `/deans-office`, `/medical-education` and so on, because many schools use the same
   ones. When it finds a promising section (say `/education/medical-school`), it tries
   those addresses inside that section too.
5. **Last resort:** if it still hasn't found a top-priority person, it runs one
   site-specific search (`site:school.edu "medical education" associate dean`) and reads
   the top few results.

It skips residency/GME program pages and board-of-trustees pages entirely. They're full of
titles that look like leadership but aren't who you want.

## Step 5: Read each page and spot the people

This is the core. Websites show staff in many different layouts, and the tool handles the
common ones:

* **Profile cards**: a photo, a name, and a title underneath
* **One-liners**: "Jane Doe, MD – Associate Dean for Curriculum" or "Registrar: John Smith"
* **Tables**: Name | Title | Email columns
* **Lists**: bullet points with a name and title each
* **Stacked text**: name, title and email on separate lines, then the next person

For every page it does the following:

1. **Throws away the clutter**: menus, headers, footers, hidden "skip to content" text.
2. **Finds the names.** A name has to look like one: two to five capitalized words, no
   numbers, none of the words a name never contains ("Medical Education", "Learn More",
   "Office of the Dean" and "Risk Management" are all rejected). Names mentioned inside
   a paragraph of prose ("In 2019 Jane Doe was named…") are ignored. Only names that sit
   on their own line count.
3. **Cleans the names.** "Dr. Jane A. Doe, MD, PhD" becomes the name "Jane A. Doe", with
   "MD, PhD" moved to its own credentials column. "Doe, Jane" is flipped to "Jane Doe".
4. **Finds each person's own "card".** Starting from the name, it widens its view one step
   at a time, but **stops just before it would include another person's name**. Everything
   inside that boundary belongs to this person. That's what stops it from giving Jane the
   title of the person standing next to her.
5. **Picks out the job title(s)** inside the card: short lines containing a role word
   (dean, director, chair, coordinator…) that aren't sentences, headings, links to other
   pages, event names or form instructions. A title split over two lines ("Associate Dean"
   then "Undergraduate Medical Education") is joined back together.
6. **Collects contact details** from the card:
   * **Email**, from "mailto" links or text, including disguised forms like
     `jdoe [at] school [dot] edu`. An email is given to a person only if it's inside their
     card or its username matches their name (e.g. `jdoe@` for Jane Doe).
   * **Office inboxes** like `meded@` or `registrar@` go in a separate "office_email"
     column. They're never treated as a person's email.
   * **Phone**, if shown (fax numbers are skipped).
   * **Profile link**, if the name or a "View profile" button links to a bio page.
7. **Titles with no name.** If it sees an important title with nobody attached (e.g.
   "Director of Educational Technology — position open"), it records the title alone and
   marks it low-confidence, so you know the role exists.

## Step 6: Sort each person into a category

Each title is run through the rulebook from Step 2:

1. **Is it on the ignore list?** "Associate Dean for *Graduate* Medical Education" is
   dropped. The rule is written so "*Undergraduate* Medical Education" (which contains the
   words "graduate medical education") is *not* dropped.
2. **Which group does it fit first?** It checks group 1, then 2, and so on. The first match
   wins and sets the priority.
3. Most groups also need a real leadership word. "Professor of Medical Education" alone
   doesn't count, but "Director of Medical Education" does.

You can ask the tool to explain any title without crawling anything:

```bash
python scraper.py --explain "Associate Dean for Undergraduate Medical Education"
```

It prints which rule matched and why.

## Step 7: Merge duplicates and rate confidence

The same person often appears on several pages, sometimes with different titles.

* **Duplicates are merged** by first and last name ("Dr. Ann B. Lee, MD" on one page and
  "Ann Lee" on another are one person). Their titles are combined, best-priority first.
* **Each row gets a confidence rating:**
  * **High**: name, title and a listed email whose username matches the person's name,
    all found together in one card.
  * **Medium**: name and title together, but either no email shown, or an email in the
    card that doesn't match their name (it might be an assistant's), labelled
    "listed_unmatched".
  * **Low**: something was guessed. Either the email was inferred, the title has no
    name, or the card was unusually crowded.
* **Email guessing is OFF by default.** If you turn it on (`--infer-emails`), the tool
  learns the school's email pattern from at least two real addresses (e.g.
  `first.last@school.edu`) and fills in the gaps. Those emails are always labelled
  "inferred" and low-confidence, never "verified".
* Rows below your chosen priority or confidence are filtered out here.

## Step 8: Save as it goes

* Each school's people are **written to `contacts.csv` the moment that school finishes**.
  If your laptop sleeps or crashes mid-run, everything done so far is safe.
* At the end, the file is sorted (school, then priority), and an Excel workbook with one
  tab per school is made if Excel support is installed.
* Several schools are worked on at once (8 by default), one school per worker. Two
  schools that share a website (e.g. two campuses on `sc.edu`) are never crawled at the
  same time; the second waits for the first. If one
  school's site errors out, the others carry on.

## Step 9: Write the follow-up report

`schools_report.csv` has one line per school, with a status and plain-language notes:

| Status | Meaning |
|---|---|
| **ok** | Found at least one top-priority (medical education) leader |
| **partial** | Found leaders, but no top-priority one |
| **no_contacts** | Couldn't recognize any people |
| **no_url** | No website, and the search couldn't find one |
| **error** | Couldn't open the site at all (e.g. bot check, site down) |

The notes say *why*: "bot challenge", "JS-rendered page — rerun with --js", "blocked by
robots.txt", "url found via search (verify)", and so on.

## Step 10: Fix the stragglers and rerun only those

1. Open `schools_report.csv` and look at the schools that aren't "ok".
2. In your browser, find each school's leadership or "Office of Medical Education" page,
   and paste that address into the `url` column.
3. Rerun just those schools:

```bash
python scraper.py --contact you@yourfirm.com --only-from output/schools_report.csv --status no_contacts,partial,no_url,error
```

New results are merged into the existing files (the old versions are kept as `.bak.csv`).
For sites whose staff lists only appear after JavaScript runs, add `--js`. The tool then
opens those pages in a real (invisible) browser before reading them.

---

### In one sentence

Visit each school's site politely, find the pages most likely to list leaders, recognize
each person's card without mixing up neighbours, keep only the roles you care about, rate
how sure it is, save as it goes, and hand you a to-do list for the sites it couldn't read.

---

### Where each step lives in the code

| Step | File |
|---|---|
| 1. Read the list of schools | `medscraper/schools.py` |
| 2. Load the rulebook | `config.yaml`, `medscraper/settings.py`, `medscraper/rules.py` |
| 3. Permission and politeness | `medscraper/fetcher.py` |
| 4. Find the right pages | `medscraper/crawler.py`, `medscraper/links.py`, `medscraper/search.py` |
| 5. Spot the people | `medscraper/page_reader.py`, `medscraper/text_tools.py` |
| 6. Sort into categories | `medscraper/rules.py` (`classify`) |
| 7. Merge and rate confidence | `medscraper/results.py` |
| 8. Save as it goes | `medscraper/output_files.py`, `scraper.py` |
| 9–10. Report and reruns | `medscraper/crawler.py`, `medscraper/schools.py` |

For a programmer's tour of the code, see [CODE_GUIDE.md](CODE_GUIDE.md).
