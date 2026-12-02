"""
medscraper: the code behind scraper.py.

You normally don't import anything from here yourself; you run `python scraper.py ...`.
This package is split into small modules so each one can be read on its own. Suggested
reading order (each builds on the ones before it):

    settings.py      Constants, plus loading and checking config.yaml.
    text_tools.py    Turn HTML into lines of text; find emails and phone numbers.
    urls.py          Small helpers for web addresses (same site? clean up a URL).
    rules.py         The "rulebook": is this text a name? a job title? which category?
    page_reader.py   Read ONE web page and pull out the people on it. (The core.)
    links.py         Score the links on a page so the crawler visits good pages first.
    fetcher.py       Download pages politely: robots.txt, rate limits, retries.
    search.py        Optional DuckDuckGo lookups.
    crawler.py       Crawl ONE school: decide which pages to visit, collect people.
    results.py       Merge duplicate people, guess emails (optional), build CSV rows.
    output_files.py  Write contacts.csv, schools_report.csv and the optional .xlsx.
    schools.py       Read schools.csv and apply --n / --only-state / --only-from.

How one run fits together:

    scraper.py main()
      -> settings.load_config()           read config.yaml (+ profile + CLI flags)
      -> schools.load_schools/select      choose which schools to crawl
      -> for each school (in parallel threads):
            crawler.crawl_school()
              -> fetcher.get(url)              download a page (politely)
              -> page_reader.PageReader        find people on the page
              -> links.LinkScorer              pick the next pages to visit
              -> results.build_rows()          merge + filter -> CSV rows
      -> output_files.OutputWriter        save rows as each school finishes
"""
