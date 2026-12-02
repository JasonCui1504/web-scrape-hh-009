"""
page_reader.py: find the people on ONE web page. This is the heart of the program.

The algorithm, in plain words
-----------------------------
1. Clean the page: delete menus, headers, footers, scripts.
2. Look at every element (tag) whose text is a single short line, and ask the
   rulebook: is this line
      * a whole person ("Jane Doe, MD - Associate Dean")?  -> a "name candidate"
      * just a name ("Jane Doe, MD")?                       -> a "name candidate"
      * just a job title ("Associate Dean")?                -> a "title candidate"
3. For each name candidate, find that person's "card": start at the name and move UP
   the HTML tree one parent at a time, stopping just before a parent that contains
   ANOTHER person's name. Everything inside the card belongs to this person: their
   title, email, phone and profile link. This "never include a second name" rule is
   what stops us giving Jane her neighbour's title.
4. Some layouts have no card wrapper (a flat list like Name, Title, Name, Title...).
   Then we look at the name's SIBLINGS instead (see _sibling_segment).
5. Important titles that no card claimed are reported on their own (no name, low
   confidence), so you still learn that the role exists.

Why id(element)?
----------------
We keep several maps keyed by element (e.g. "how many names are inside this
element?"). BeautifulSoup elements compare equal when their HTML text is the same, so
two identical-looking <div>s would collide. id(x) is Python's unique identity number
for an object, so we use id(element) as the map key.
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import Comment

from .text_tools import (INVISIBLE_STRING_TYPES, SKIP_TAGS, email_matches_name, email_matches_name_loosely,
                         extract_emails, extract_phones, is_block, norm_ws, text_lines)

# Elements we never climb above when looking for a person's card.
TOP_LEVEL_TAGS = ("body", "html", "[document]", "main")

# Lines that connect to the next line: "Associate Dean for" / "Curriculum".
ENDS_WITH_CONNECTOR_RE = re.compile(r"(?:\b(?:of|for|and|in|&)|[,:\-–—])$", re.IGNORECASE)
STARTS_WITH_CONNECTOR_RE = re.compile(r"^(?:of|for|and|in|&)\b", re.IGNORECASE)

# Links that lead to a person's profile page.
PROFILE_LINK_TEXT_RE = re.compile(
    r"\b(?:profile|bio|biography|read more|learn more|more info|full bio|view|details)\b", re.IGNORECASE)

# Page "chrome" (menus, breadcrumbs, screen-reader-only text) identified by CSS class.
CHROME_CLASS_RE = re.compile(
    r"^(?:breadcrumbs?|menu|main-menu|mega-?menu|navbar|navigation|site-nav|skip-link|skip-links|sr-only|"
    r"visually-hidden|screen-reader-text|element-invisible|offcanvas|mobile-menu|nav|global-nav|utility-nav)$",
    re.IGNORECASE)

# The longest one-line element we bother checking (characters).
MAX_LINE_CHARS = 230


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #

@dataclass
class TitleInfo:
    """One job title held by a person, with its classification."""
    title: str
    category: str
    priority: int
    anchored: bool = True    # True = name and title found together in one card
    matched: str = ""        # the regex that put it in its category


@dataclass
class Person:
    """One person found on one page (the same person may appear on several pages;
    results.py merges them later)."""
    name: str                                             # "" for a title with no name
    credentials: List[str] = field(default_factory=list)  # field(...) = "new empty list each time"
    titles: List[TitleInfo] = field(default_factory=list)
    email: str = ""
    email_source: str = ""       # "listed", "listed_unmatched", "inferred" or "office"
    office_email: str = ""
    phone: str = ""
    profile_url: str = ""
    source_url: str = ""


@dataclass
class PageResult:
    """Everything extract() learned from one page."""
    url: str
    people: List[Person]
    emails: List[str]            # every email on the page
    office_emails: List[str]     # generic inboxes like meded@school.edu
    text_len: int = 0            # amount of visible text (tiny = probably JavaScript-built)
    js_shell: bool = False       # True if the page looks like it needs JavaScript
    title: str = ""              # the page's <title>
    skipped_context: str = ""    # set if the page was skipped (e.g. a residency page)


@dataclass
class NameCandidate:
    """An element whose single line of text is a name (and maybe also a title)."""
    element: Tag
    name: str
    credentials: List[str]
    title: Optional[str]         # set only for one-line "Name - Title" entries
    line: str                    # the original line of text


# --------------------------------------------------------------------------- #
# Page cleanup
# --------------------------------------------------------------------------- #

def strip_page_chrome(soup):
    """Delete parts of the page that are never staff listings: scripts, navigation
    menus, site headers/footers, breadcrumbs, screen-reader-only text."""
    for tag in soup.find_all(list(SKIP_TAGS)):
        tag.decompose()                                  # decompose() = delete from the tree
    for comment in soup.find_all(string=_is_html_comment):
        comment.extract()
    for tag in soup.find_all("nav"):
        tag.decompose()

    chrome_roles = re.compile(r"^(navigation|banner|contentinfo|menubar|search)$", re.IGNORECASE)
    for tag in soup.find_all(attrs={"role": chrome_roles}):
        if tag.find_parent(["main", "article"]) is None:
            tag.decompose()

    # Site-wide header/footer only. A <header> inside the main content (e.g. on a profile
    # page) can hold the person's name and title, so keep those.
    for tag in soup.find_all(["header", "footer"]):
        inside_main = tag.find_parent(["main", "article"]) is not None
        inside_profile = tag.find_parent(class_=re.compile("profile|person|bio", re.IGNORECASE)) is not None
        if not inside_main and not inside_profile:
            tag.decompose()

    for tag in soup.find_all(class_=True):
        if getattr(tag, "decomposed", False) or tag.attrs is None:
            continue                                     # already deleted with its parent
        for css_class in tag.get("class") or []:
            if CHROME_CLASS_RE.match(css_class):
                tag.decompose()
                break


def _is_html_comment(node):
    return isinstance(node, Comment)


def wrap_br_separated_lines(soup):
    """Wrap each <br>-separated run of text in its own <span>.

    Before:  <p><b>Ann Lee</b><br>Associate Dean<br><b>Bo Chen</b><br>Registrar</p>
    After:   <p><b>Ann Lee</b><br><span>Associate Dean</span><br><b>Bo Chen</b><br><span>Registrar</span></p>

    Afterwards every line is an element, so the sibling logic in _sibling_segment can
    pair names with titles.
    """
    parents_with_br = []
    for tag in soup.find_all(True):
        if tag.find("br", recursive=False) is not None:   # has a <br> as a DIRECT child
            parents_with_br.append(tag)

    for parent in parents_with_br:
        # Split the parent's children into runs separated by <br>/<hr>/block tags.
        runs = []
        current_run = []
        for child in list(parent.children):
            if isinstance(child, Tag) and (child.name in ("br", "hr") or is_block(child)):
                runs.append(current_run)
                current_run = []
            else:
                current_run.append(child)
        runs.append(current_run)

        for run in runs:
            visible = []
            for child in run:
                if isinstance(child, Tag):
                    if child.name not in SKIP_TAGS and child.get_text(strip=True):
                        visible.append(child)
                elif isinstance(child, NavigableString):
                    if not isinstance(child, INVISIBLE_STRING_TYPES) and child.strip():
                        visible.append(child)
            if not visible:
                continue
            # A run that is already a single tag (plus whitespace) needs no wrapper.
            if len(visible) == 1 and isinstance(visible[0], Tag) and len(run) <= 3:
                continue
            span = soup.new_tag("span")
            span["data-line"] = "1"
            run[0].insert_before(span)
            for child in run:
                span.append(child.extract())


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #

class Extractor:
    """Find people on web pages using the given Rules."""

    def __init__(self, rules):
        self.rules = rules

    def extract(self, html, url):
        """Read one page (HTML text/bytes or an already-parsed soup) and return a PageResult."""
        if isinstance(html, BeautifulSoup):
            soup = html
        else:
            soup = BeautifulSoup(html, "lxml")
        page_title = norm_ws(soup.title.get_text()) if soup.title else ""

        # Skip whole pages about residencies, GME, boards of trustees... (context_exclude_regex).
        url_path = urlparse(url).path
        for pattern, regex in self.rules.context_exclude:
            if regex.search(url_path) or regex.search(page_title):
                return PageResult(url=url, people=[], emails=[], office_emails=[], text_len=0,
                                  title=page_title, skipped_context=pattern)

        page_emails = extract_emails(soup)               # collected BEFORE removing the footer
        script_count = len(soup.find_all("script"))
        strip_page_chrome(soup)
        wrap_br_separated_lines(soup)

        body = soup.body if soup.body is not None else soup
        text_len = len(norm_ws(body.get_text(" ")))
        # Hardly any text but several scripts: the content is probably built by JavaScript.
        js_shell = text_len < self.rules.config["crawl"]["js_text_threshold"] and script_count >= 2

        reader = PageReader(self.rules, soup, url)
        people = reader.find_people()

        # Office inboxes on the page (that don't belong to someone found here).
        found_names = [p.name for p in people if p.name]
        office_emails = []
        for email in page_emails:
            if not self.rules.is_generic_email(email):
                continue
            belongs_to_someone = False
            for name in found_names:
                if email_matches_name(email.split("@")[0], name):
                    belongs_to_someone = True
            if not belongs_to_someone:
                office_emails.append(email)

        # Second chance for people without an email: an address anywhere on the page whose
        # username matches their name (e.g. "Questions? Email ann.lee@x.edu").
        for person in people:
            if person.name and not person.email:
                for email in page_emails:
                    if email_matches_name(email.split("@")[0], person.name):
                        person.email = email
                        person.email_source = "listed"
                        break

        return PageResult(url=url, people=people, emails=page_emails, office_emails=office_emails,
                          text_len=text_len, js_shell=js_shell, title=page_title)


# --------------------------------------------------------------------------- #
# The page reader
# --------------------------------------------------------------------------- #

class PageReader:
    """Does the work for one page. Create one per page; call find_people()."""

    def __init__(self, rules, soup, url):
        self.rules = rules
        self.soup = soup
        self.url = url
        self._lines_cache = {}     # id(element) -> list of display lines
        self._text_cache = {}      # id(element) -> all text on one line

        # Text of every link to another page. A "title" that is entirely a link is
        # navigation ("Registrar FAQ"), not someone's job title.
        self.link_texts = set()
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"].strip()
            if not href or href.startswith("#"):
                continue
            if re.match(r"^(mailto|tel|javascript):", href, re.IGNORECASE):
                continue
            text = norm_ws(anchor.get_text(" "))
            if text:
                self.link_texts.add(text)

        # Filled in by find_people():
        self.names_inside = {}       # id(element) -> how many name candidates are inside it
        self.first_name_inside = {}  # id(element) -> id of the first name candidate inside it
        self.name_ids = set()        # ids of all name-candidate elements

    # ---- cached text helpers ------------------------------------------------
    def lines(self, element):
        key = id(element)
        if key not in self._lines_cache:
            self._lines_cache[key] = text_lines(element)
        return self._lines_cache[key]

    def flat_text(self, element):
        key = id(element)
        if key not in self._text_cache:
            if isinstance(element, Tag):
                self._text_cache[key] = norm_ws(element.get_text(" "))
            else:
                self._text_cache[key] = norm_ws(str(element))
        return self._text_cache[key]

    def _outermost_with_same_text(self, element):
        """<h3><a><strong>Jane Doe</strong></a></h3>: all three have the same text. Return
        the outermost (<h3>) so that its siblings (the title below it) are reachable."""
        text = self.flat_text(element)
        while element.parent is not None and element.parent.name not in TOP_LEVEL_TAGS:
            if self.flat_text(element.parent) != text:
                break
            element = element.parent
        return element

    def _nearest_block(self, element):
        """The element itself if it is a block, else its closest block ancestor."""
        if is_block(element):
            return element
        parent = element.parent
        while parent is not None and not is_block(parent):
            parent = parent.parent
        return parent

    # ---- main algorithm -----------------------------------------------------
    def find_people(self):
        name_candidates, title_candidates = self._find_candidates()
        name_candidates = self._keep_outermost(name_candidates)
        self._count_names_per_ancestor(name_candidates)

        all_names = [c.name for c in name_candidates.values()]
        people = []
        used_ids = set()               # ids of elements already claimed by some person
        person_by_candidate = {}       # id(name element) -> Person

        for key, candidate in name_candidates.items():
            person = self._build_person(candidate, used_ids, all_names)
            if person is not None:
                people.append(person)
                person_by_candidate[key] = person

        self._add_unclaimed_titles(title_candidates, people, person_by_candidate, used_ids)
        return people

    def _find_candidates(self):
        """Step 2: scan every element whose text is one short line."""
        name_candidates = {}     # id(element) -> NameCandidate   (dicts keep insertion order)
        title_candidates = {}    # id(element) -> (element, line)

        for element in self.soup.find_all(True):
            if element.name in SKIP_TAGS or element.name in ("html", "body", "head", "[document]"):
                continue
            text = self.flat_text(element)
            if not text or len(text) > MAX_LINE_CHARS:
                continue
            element_lines = self.lines(element)
            if len(element_lines) != 1:
                continue
            line = element_lines[0]

            one_liner = self.rules.parse_oneliner(line)
            if one_liner:
                top = self._outermost_with_same_text(element)
                name_candidates[id(top)] = NameCandidate(top, one_liner.name, one_liner.credentials,
                                                         one_liner.title, line)
                continue

            name = self.rules.parse_name(line)
            if name:
                top = self._outermost_with_same_text(element)
                # The name must be on its own line. "In 2019 <a>Jane Doe</a> was named..."
                # is prose, so skip it.
                block = self._nearest_block(top)
                if block is not None and line not in self.lines(block):
                    continue
                if id(top) not in name_candidates:
                    name_candidates[id(top)] = NameCandidate(top, name.name, name.credentials, None, line)
                continue

            if self.rules.is_title(line):
                top = self._outermost_with_same_text(element)
                title_candidates[id(top)] = (top, line)

        return name_candidates, title_candidates

    def _keep_outermost(self, name_candidates):
        """If one name candidate is inside another (a <strong>Jane Doe</strong> inside the
        one-liner <li>Jane Doe - Dean</li>), keep only the outer one."""
        candidate_ids = set(name_candidates.keys())
        kept = {}
        for key, candidate in name_candidates.items():
            nested = False
            for ancestor in candidate.element.parents:
                if id(ancestor) in candidate_ids:
                    nested = True
                    break
            if not nested:
                kept[key] = candidate
        return kept

    def _count_names_per_ancestor(self, name_candidates):
        """For every element, record how many name candidates it contains. A card may grow
        upward only while this count stays at 1 (just its own name)."""
        self.names_inside = {}
        self.first_name_inside = {}
        for key, candidate in name_candidates.items():
            element = candidate.element
            self.names_inside[id(element)] = self.names_inside.get(id(element), 0) + 1
            for ancestor in element.parents:
                self.names_inside[id(ancestor)] = self.names_inside.get(id(ancestor), 0) + 1
                if id(ancestor) not in self.first_name_inside:
                    self.first_name_inside[id(ancestor)] = key
        self.name_ids = set(name_candidates.keys())

    def _count_names(self, element):
        return self.names_inside.get(id(element), 0)

    # ---- titles -------------------------------------------------------------
    def titles_from_lines(self, lines, skip_lines=()):
        """Pick the job titles out of a list of text lines.

        Also re-joins titles split over two lines:
            "Associate Dean for" + "Curriculum"            -> "Associate Dean for Curriculum"
            "Associate Dean" + "Undergraduate Medical Ed."  -> "Associate Dean, Undergraduate Medical Ed."
        """
        rules = self.rules
        titles = []
        i = 0
        while i < len(lines):
            line = re.sub(r"^(?:title|position|role|job title)\s*:\s*", "", lines[i], flags=re.IGNORECASE)

            if (line in skip_lines or line in self.link_texts or not rules.is_title(line)
                    or rules.parse_oneliner(line) or rules.parse_name(line)):
                i += 1
                continue

            title = self._strip_leading_credentials(line)
            if not title:
                i += 1
                continue

            has_next = i + 1 < len(lines)
            if has_next:
                next_line = lines[i + 1]
                if (re.search(r"(?:&|\band|,)$", title) and next_line not in skip_lines
                        and not rules.parse_name(next_line) and len(next_line.split()) <= 12):
                    # "Senior Vice President &" + "Provost"
                    title = title + " " + next_line
                    i += 1
                elif (next_line not in skip_lines and not rules.is_title(next_line)
                        and not rules.parse_name(next_line) and len(next_line.split()) <= 10
                        and not re.search(r"[@\d]", next_line)):
                    if ENDS_WITH_CONNECTOR_RE.search(title) or STARTS_WITH_CONNECTOR_RE.search(next_line):
                        title = re.sub(r"[,:\-–—]\s*$", "", title).strip() + " " + next_line
                        i += 1
                    elif rules.matches_target(next_line) and self._ends_with_role_word(title):
                        title = title + ", " + next_line
                        i += 1

            title = norm_ws(title).strip(" ,;|")
            if title not in titles:
                titles.append(title)
            i += 1
        return titles

    def _ends_with_role_word(self, title):
        last_word = title.split()[-1]
        for _word, regex in self.rules.leadership_words:
            if regex.search(last_word):
                return True
        return False

    def _strip_leading_credentials(self, line):
        """"MPA Vice President of Administration" -> "Vice President of Administration".
        Returns "" if what remains is no longer a title."""
        words = line.split()
        while words:
            first = words[0]
            is_credential = self.rules.is_credential(first.strip(",;"), allow_unknown=False)
            is_class_year = re.match(r"^'\d\d$", first)            # e.g. MD '04
            if not is_credential and not is_class_year:
                break
            words.pop(0)
        result = " ".join(words).lstrip(",;|- ")
        if result != line and not self.rules.is_title(result):
            return ""
        return result

    # ---- flat layouts -------------------------------------------------------
    def _sibling_segment(self, block):
        """For flat layouts with no card wrapper, return the siblings of `block` that
        belong to the same person.

        We label each sibling N (contains a name), T (title) or O (other), e.g.
            N T O N T O      name-first layout:  Name, Title, email, Name, Title, email
            T N T N          title-first layout: <dt>Title</dt><dd>Name</dd> ...
        Then we decide which way the page is laid out by counting how often a name is
        directly followed by a title vs. directly preceded by one, and take this
        person's share of the siblings accordingly.
        """
        parent = block.parent
        if parent is None:
            return []

        siblings = []
        for child in parent.children:
            if isinstance(child, Tag):
                if child.name not in ("br", "hr") and child.name not in SKIP_TAGS:
                    siblings.append(child)
            elif isinstance(child, NavigableString):
                if not isinstance(child, INVISIBLE_STRING_TYPES) and child.strip():
                    siblings.append(child)

        my_index = None
        for i, sibling in enumerate(siblings):
            if sibling is block:
                my_index = i
                break
        if my_index is None:
            return []

        labels = []
        for sibling in siblings:
            if sibling is block or (isinstance(sibling, Tag) and self._count_names(sibling) > 0):
                labels.append("N")
            elif self._has_title_line(sibling):
                labels.append("T")
            else:
                labels.append("O")

        # Count name->title and title->name adjacencies (skipping "O" items).
        followed_by_title = 0
        preceded_by_title = 0
        for i, label in enumerate(labels):
            if label != "N":
                continue
            j = i + 1
            while j < len(labels) and labels[j] == "O":
                j += 1
            if j < len(labels) and labels[j] == "T":
                followed_by_title += 1
            j = i - 1
            while j >= 0 and labels[j] == "O":
                j -= 1
            if j >= 0 and labels[j] == "T":
                preceded_by_title += 1

        if followed_by_title >= preceded_by_title:
            # Name-first: my share is everything after me, up to the next name.
            end = len(siblings)
            for j in range(my_index + 1, len(siblings)):
                if labels[j] == "N":
                    end = j
                    break
            return siblings[my_index + 1:end]

        # Title-first: my share starts after the previous name, skipping that person's
        # trailing details (O items) until the first title...
        start = 0
        for j in range(my_index - 1, -1, -1):
            if labels[j] == "N":
                start = j + 1
                break
        while start < my_index and labels[start] == "O":
            start += 1
        segment = siblings[start:my_index]
        # ...plus my own trailing details (email, phone) after my name.
        j = my_index + 1
        while j < len(siblings) and labels[j] == "O":
            segment.append(siblings[j])
            j += 1
        return segment

    def _has_title_line(self, element):
        for line in self.lines(element):
            if self.rules.is_title(line):
                return True
        return False

    # ---- building one person ------------------------------------------------
    def _is_top_level(self, element):
        return element is None or element.name in TOP_LEVEL_TAGS

    def _build_person(self, candidate, used_ids, all_names):
        """Steps 3-4: find this person's card, titles and contact details."""
        rules = self.rules
        skip_lines = {candidate.line}            # don't mistake the name line for a title

        # 3a. Grow the card upward until it contains a title (one-liners already have one).
        block = candidate.element
        titles = []
        title_block = None
        if candidate.title:
            titles = [candidate.title]
            title_block = candidate.element
        steps = 0
        while not titles and steps < 8:
            found = self.titles_from_lines(self.lines(block), skip_lines)
            if found:
                titles = found
                title_block = block
                break
            parent = block.parent
            if self._is_top_level(parent):
                break
            if self._count_names(parent) > 1:          # would include another person
                break
            if len(self.flat_text(parent)) > rules.max_block_chars:
                break
            block = parent
            steps += 1

        # The "region" is everything that belongs to this person (for email/phone/link).
        anchored = True
        if not titles:
            # 4. Flat layout: look at the siblings instead.
            segment = self._sibling_segment(block)
            segment_lines = []
            for item in segment:
                segment_lines.extend(self.lines(item))
            titles = self.titles_from_lines(segment_lines, skip_lines)
            if not titles:
                return None                             # a name with no title: not a contact
            region = [block] + segment
        else:
            # 3b. Grow a little further (up to 3 levels) to catch the email/phone, still
            # never including another person.
            contact_block = title_block
            for _ in range(3):
                parent = contact_block.parent
                if self._is_top_level(parent):
                    break
                if self._count_names(parent) > 1 or len(self.flat_text(parent)) > rules.max_block_chars:
                    break
                contact_block = parent
            region = [contact_block]
            # A very large card is suspicious: lower the confidence.
            if isinstance(title_block, Tag) and len(self.flat_text(title_block)) > 700:
                anchored = False
        if len(titles) > rules.max_titles:
            anchored = False

        # Classify the titles; drop excluded ones (GME, research...).
        title_infos = []
        for title in titles:
            result = rules.classify(title)
            if result.ok:
                title_infos.append(TitleInfo(title, result.category, result.priority,
                                             anchored=anchored, matched=result.matched))
        for item in region:
            used_ids.add(id(item))
        if not title_infos:
            return None

        person = Person(name=candidate.name, credentials=list(candidate.credentials),
                        titles=title_infos, source_url=self.url)
        self._assign_email(person, region, all_names)

        phones = []
        for item in region:
            for phone in extract_phones(item):
                if phone not in phones:
                    phones.append(phone)
        if phones:
            person.phone = phones[0]

        person.profile_url = self._find_profile_url(candidate.element, region)
        return person

    def _assign_email(self, person, region, all_names):
        """Give the person an email from their own region, following the rules:
          * an address whose username matches their name wins ("listed");
          * office inboxes (meded@...) go to office_email, never to email;
          * otherwise use a non-office address only if it is the ONLY candidate and it
            doesn't match someone else's name ("listed_unmatched": it might belong to an
            assistant, so it only earns medium confidence)."""
        emails = []
        for item in region:
            for email in extract_emails(item):
                if email not in emails:
                    emails.append(email)

        mine = []
        generic = []
        others = []
        for email in emails:
            local_part = email.split("@")[0]
            if email_matches_name_loosely(local_part, person.name):   # it's inside their card
                mine.append(email)
            elif self.rules.is_generic_email(email):
                generic.append(email)
            elif not self._matches_other_name(local_part, person.name, all_names):
                others.append(email)

        if mine:
            person.email = mine[0]
            person.email_source = "listed"
        elif len(others) == 1:
            # Inside their card but not their name (could be an assistant's address):
            # keep it, but label it so it gets medium confidence instead of high.
            person.email = others[0]
            person.email_source = "listed_unmatched"
        if generic:
            person.office_email = generic[0]

    def _matches_other_name(self, local_part, my_name, all_names):
        for other in all_names:
            if other != my_name and email_matches_name(local_part, other):
                return True
        return False

    def _find_profile_url(self, name_element, region):
        """A link to the person's bio page: the link around/inside their name, or a
        "View profile"/"Bio" link in their card."""
        candidates = []
        if isinstance(name_element, Tag):
            if name_element.name == "a" and name_element.get("href"):
                candidates.append(name_element)
            enclosing = name_element.find_parent("a", href=True)
            if enclosing is not None:
                candidates.append(enclosing)
            candidates.extend(name_element.find_all("a", href=True))
        for item in region:
            if isinstance(item, Tag):
                for anchor in item.find_all("a", href=True):
                    link_text = anchor.get_text(" ")
                    aria_label = anchor.get("aria-label", "") or ""     # text read aloud to screen readers
                    if PROFILE_LINK_TEXT_RE.search(link_text) or PROFILE_LINK_TEXT_RE.search(aria_label):
                        candidates.append(anchor)

        for anchor in candidates:
            href = (anchor.get("href") or "").strip()
            if not href or href.startswith("#"):
                continue
            if re.match(r"^(mailto|tel|javascript):", href, re.IGNORECASE):
                continue
            if re.search(r"linkedin\.com|twitter\.com|x\.com/|facebook\.com|\.(pdf|jpg|png)$", href, re.IGNORECASE):
                continue
            return urljoin(self.url, href)        # make relative links absolute
        return ""

    # ---- step 5: titles nobody claimed --------------------------------------
    def _add_unclaimed_titles(self, title_candidates, people, person_by_candidate, used_ids):
        rules = self.rules
        for key, (element, text) in title_candidates.items():
            if self._inside_any(element, used_ids):
                continue
            if key in self.name_ids or self._has_ancestor_in(element, self.name_ids):
                continue
            for title in self.titles_from_lines([text]):
                result = rules.classify(title)
                if not result.ok or result.priority > rules.title_only_max_priority:
                    continue
                # Look up to 4 levels up for exactly one person to attach the title to.
                owner = None
                depth = 0
                for ancestor in element.parents:
                    if depth >= 4 or ancestor.name in ("body", "html", "[document]"):
                        break
                    count = self._count_names(ancestor)
                    if count == 1:
                        owner = person_by_candidate.get(self.first_name_inside.get(id(ancestor)))
                        break
                    if count > 1:
                        break
                    depth += 1

                info = TitleInfo(title, result.category, result.priority, anchored=False,
                                 matched=result.matched)
                if owner is not None:
                    existing_titles = [t.title for t in owner.titles]
                    if title not in existing_titles:
                        owner.titles.append(info)
                elif rules.emit_title_only:
                    # A role with nobody named: record it, with any office inbox nearby.
                    near = element.parent if element.parent is not None else element
                    office = [e for e in extract_emails(near) if rules.is_generic_email(e)]
                    person = Person(name="", titles=[info], source_url=self.url)
                    if office:
                        person.office_email = office[0]
                        person.email_source = "office"
                    people.append(person)
            used_ids.add(id(element))

    def _inside_any(self, element, ids):
        """Is `element` (or one of its ancestors) in the set of element ids?"""
        if id(element) in ids:
            return True
        return self._has_ancestor_in(element, ids)

    def _has_ancestor_in(self, element, ids):
        for ancestor in element.parents:
            if id(ancestor) in ids:
                return True
        return False
