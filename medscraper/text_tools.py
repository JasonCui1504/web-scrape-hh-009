"""
text_tools.py: turn HTML into readable lines of text, and find emails/phones in it.

Background: how BeautifulSoup sees a page
-----------------------------------------
BeautifulSoup parses HTML into a TREE (like the trees from 106B). Each node is either:
  * a Tag, e.g. <div>, <p>, <a href="...">, which has children; or
  * a NavigableString: a piece of plain text (always a leaf).

    <div class="card">                    Tag "div"
      <h3>Jane Doe</h3>                     Tag "h3" -> string "Jane Doe"
      <p>Associate Dean</p>                 Tag "p"  -> string "Associate Dean"
    </div>

To read a page the way a person sees it, we need the text split into LINES:
["Jane Doe", "Associate Dean"]. A browser starts a new line at "block" tags (div, p, h3,
li, td...) and at <br>, but not at "inline" tags (a, span, strong...). text_lines() walks
the tree recursively and does the same.
"""
import re
from urllib.parse import unquote

from bs4 import NavigableString, Tag
from bs4.element import CData, Comment, Declaration, Doctype, ProcessingInstruction

# Tags whose contents are never visible text (scripts, styles, form widgets...).
SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "object", "embed", "head",
             "meta", "link", "select", "option", "input", "textarea", "button", "canvas", "video",
             "audio", "map", "math"}

# Tags that a browser displays on their own line ("block-level" elements).
BLOCK_TAGS = {"address", "article", "aside", "blockquote", "dd", "details", "dialog", "div", "dl",
              "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
              "h5", "h6", "header", "hgroup", "li", "main", "nav", "ol", "p", "pre", "section",
              "summary", "table", "tbody", "thead", "tfoot", "tr", "td", "th", "ul", "caption",
              "body", "html", "center", "picture"}

# Small inline tags that never start a new line, even when they touch another tag.
NO_LINE_BREAK_TAGS = {"sup", "sub", "small", "abbr", "wbr", "img"}

# Many sites use <span class="name"> / <span class="title"> and CSS to put them on separate
# lines. If an inline tag's class contains one of these words, we treat it as a block too.
# (?:^|[-_\s]) means "at the start, or after - _ or a space", so "card-title" matches but
# "subtitled" does not.
FIELD_CLASS_RE = re.compile(
    r"(?:^|[-_\s])(?:name|title|position|role|job|jobtitle|email|e-mail|phone|tel|dept|department|"
    r"credentials?|degree|subtitle|designation|org)(?:$|[-_\s])", re.IGNORECASE)

# String node types that are not visible text (HTML comments, <!DOCTYPE>, etc.).
INVISIBLE_STRING_TYPES = (Comment, CData, Declaration, Doctype, ProcessingInstruction)

# A character that never appears in real text, used to mark "start a new line here".
LINE_BREAK = "\x00"


def norm_ws(text):
    """Collapse all whitespace (spaces, tabs, newlines, non-breaking spaces) to single
    spaces and trim the ends. "  Jane \n  Doe " -> "Jane Doe"."""
    if not text:
        return ""
    text = text.replace("\xa0", " ")          # non-breaking space
    text = text.replace("​", "")          # zero-width space
    return re.sub(r"\s+", " ", text).strip()


def is_block(tag):
    """True if this tag should start its own line (block tag, or a "field" class)."""
    if tag.name in BLOCK_TAGS:
        return True
    css_class = tag.get("class")
    if css_class:
        if isinstance(css_class, list):
            css_class = " ".join(css_class)
        if FIELD_CLASS_RE.search(str(css_class)):
            return True
    return False


def _collect_text(node, pieces):
    """Recursive helper for text_lines(): append the text under `node` to `pieces`,
    inserting LINE_BREAK markers wherever a browser would start a new line."""
    previous_inline_tag = None   # last inline tag we saw, if nothing visible came after it

    for child in node.children:
        if isinstance(child, Tag):
            if child.name in SKIP_TAGS:
                continue
            if child.name in ("br", "hr"):
                pieces.append(LINE_BREAK)
                previous_inline_tag = None
                continue
            if is_block(child):
                pieces.append(LINE_BREAK)
                _collect_text(child, pieces)              # recursive case
                pieces.append(LINE_BREAK)
                previous_inline_tag = None
            else:
                # Two inline tags touching with NO whitespace between them, e.g.
                # <span>Jane Doe</span><span>Registrar</span>, are almost always shown
                # on separate lines by CSS, so we split them too.
                if previous_inline_tag is not None:
                    if child.name not in NO_LINE_BREAK_TAGS and previous_inline_tag.name not in NO_LINE_BREAK_TAGS:
                        pieces.append(LINE_BREAK)
                _collect_text(child, pieces)              # recursive case
                previous_inline_tag = child
        elif isinstance(child, NavigableString):
            if isinstance(child, INVISIBLE_STRING_TYPES):
                continue
            text = str(child)
            pieces.append(text)
            if text.strip():
                previous_inline_tag = None


def text_lines(element):
    """Return the visible text of `element` as a list of non-empty display lines.

    Example: <div><h3>Jane Doe</h3><p>Dean</p></div>  ->  ["Jane Doe", "Dean"]
    """
    if element is None:
        return []
    if isinstance(element, NavigableString):
        if isinstance(element, INVISIBLE_STRING_TYPES):
            return []
        text = norm_ws(str(element))
        return [text] if text else []

    pieces = []
    if is_block(element):
        pieces.append(LINE_BREAK)
    _collect_text(element, pieces)

    lines = []
    for raw_line in "".join(pieces).split(LINE_BREAK):
        line = norm_ws(raw_line)
        if line:
            lines.append(line)
    return lines


# --------------------------------------------------------------------------- #
# Emails
# --------------------------------------------------------------------------- #

# An email address: local part, "@", domain, and a top-level domain of 2+ letters.
# The (?<!...) and (?!...) parts make sure we don't start or end in the middle of a word.
EMAIL_RE = re.compile(
    r"(?<![\w.+-])"                                  # not preceded by an email character
    r"([A-Za-z0-9][A-Za-z0-9._%+\-]*"                # local part (before the @)
    r"@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"     # first domain label
    r"(?:\.[A-Za-z0-9\-]+)*"                          # more labels (.med.school)
    r"\.[A-Za-z]{2,24})"                              # .edu / .org ...
    r"(?![\w-])")                                     # not followed by an email character

# "logo@2x.png" looks like an email but is an image file name.
FILE_EXTENSION_RE = re.compile(r"\.(png|jpe?g|gif|svg|webp|css|js)$", re.IGNORECASE)

# Obfuscated forms: "jdoe [at] school [dot] edu", "jdoe(at)school(dot)edu".
BRACKET_AT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*", re.IGNORECASE)
BRACKET_DOT_RE = re.compile(r"\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*", re.IGNORECASE)
# Plain-word form: "jdoe at school dot edu".
WORD_AT_RE = re.compile(r"\b([A-Za-z0-9][\w.+-]*)\s+at\s+([A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)+)\b",
                        re.IGNORECASE)


def deobfuscate(text):
    """Rewrite obfuscated emails into normal form so EMAIL_RE can find them."""
    text = BRACKET_AT_RE.sub("@", text)
    text = BRACKET_DOT_RE.sub(".", text)

    def rewrite_word_form(match):
        # Only accept "x at y dot edu" if it really ends in a common email ending,
        # otherwise ordinary sentences ("meet at noon dot...") could be misread.
        domain = re.sub(r"\s+dot\s+", ".", match.group(2), flags=re.IGNORECASE)
        if re.search(r"\.(edu|org|com|net|gov|us)$", domain, re.IGNORECASE):
            return match.group(1) + "@" + domain
        return match.group(0)        # leave the text unchanged

    return WORD_AT_RE.sub(rewrite_word_form, text)


def emails_in_text(text):
    """All email addresses in a piece of text, lowercased, without duplicates, in order."""
    found = []
    for match in EMAIL_RE.finditer(deobfuscate(text or "")):
        email = match.group(1).strip(".").lower()
        if FILE_EXTENSION_RE.search(email):
            continue
        if email not in found:
            found.append(email)
    return found


def _links_inside(element):
    """All <a href=...> tags in `element`, including `element` itself if it is one."""
    anchors = []
    if element.name == "a":
        anchors.append(element)
    anchors.extend(element.find_all("a", href=True))
    return anchors


def extract_emails(element):
    """Emails in `element`: from mailto: links and from the visible text."""
    found = []
    if element is None:
        return found
    if isinstance(element, NavigableString):
        return emails_in_text(str(element))

    for anchor in _links_inside(element):
        href = (anchor.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            address = unquote(href[len("mailto:"):]).split("?")[0]   # drop ?subject=...
            for email in emails_in_text(address):
                if email not in found:
                    found.append(email)

    for email in emails_in_text(" \n ".join(text_lines(element))):
        if email not in found:
            found.append(email)
    return found


# --------------------------------------------------------------------------- #
# Phone numbers (US format)
# --------------------------------------------------------------------------- #

# Matches 555-123-4567, (555) 123-4567, 555.123.4567, +1 555 123 4567 ...
# Groups 1-3 capture the area code, exchange and line number.
PHONE_RE = re.compile(r"(?<![\d\-])(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?(\d{3})[\s.\-](\d{4})(?![\d])")


def _format_phone(match):
    return f"({match.group(1)}) {match.group(2)}-{match.group(3)}"


def extract_phones(element):
    """Phone numbers in `element` (tel: links first, then text), formatted (555) 123-4567.
    Numbers written right after the word "fax" are skipped."""
    found = []
    if element is None:
        return found

    if isinstance(element, Tag):
        for anchor in _links_inside(element):
            href = (anchor.get("href") or "").strip()
            if href.lower().startswith("tel:"):
                match = PHONE_RE.search(unquote(href[len("tel:"):]))
                if match:
                    phone = _format_phone(match)
                    if phone not in found:
                        found.append(phone)

    for line in text_lines(element):
        for match in PHONE_RE.finditer(line):
            text_before = line[max(0, match.start() - 12):match.start()].lower()
            if "fax" in text_before:
                continue
            phone = _format_phone(match)
            if phone not in found:
                found.append(phone)
    return found


# --------------------------------------------------------------------------- #
# Matching emails to names
# --------------------------------------------------------------------------- #

NAME_SUFFIXES = ("jr", "sr", "ii", "iii", "iv")


def name_tokens(name):
    """Lowercase letter-only words of a name, minus suffixes.
    "Mary O'Brien-Smith, Jr." -> ["mary", "obriensmith"]"""
    tokens = []
    for word in re.split(r"\s+", name or ""):
        letters = re.sub(r"[^a-z]", "", word.lower())
        if letters and letters not in NAME_SUFFIXES:
            tokens.append(letters)
    return tokens


def name_key(name):
    """A key that is the same for "Dr. Ann B. Lee" and "Ann Lee": "first|last".
    Used to detect the same person appearing twice."""
    tokens = name_tokens(name)
    full_words = [t for t in tokens if len(t) > 1]   # ignore middle initials
    if not full_words:
        full_words = tokens
    if not full_words:
        return ""
    return full_words[0] + "|" + full_words[-1]


def email_matches_name(local_part, name):
    """Does the part of an email before the @ look like it belongs to `name`?

    Accepts the common university patterns, for "Jane Doe":
        jdoe, jane.doe, janedoe, doej, doe.jane, jane_doe2, janed, doe
    Hyphenated last names also match on either half ("Smith-Jones" -> smithj).
    """
    tokens = name_tokens(name)
    if len(tokens) < 2:
        return False

    # First name: normally the first word, but skip a leading initial ("J. Michael Smith").
    first = tokens[0]
    if len(tokens[0]) <= 1 and len(tokens) >= 3:
        first = tokens[1]

    # Possible last names: the whole last word, plus each half of a hyphenated name.
    last_word = re.split(r"\s+", name.strip())[-1]
    last_names = {tokens[-1]}
    for half in re.split(r"[-']", last_word):
        last_names.add(re.sub(r"[^a-z]", "", half.lower()))
    last_names = {last for last in last_names if len(last) >= 2}

    local = re.sub(r"[^a-z]", "", (local_part or "").lower())   # "jane.doe2" -> "janedoe"
    if not local:
        return False

    for last in last_names:
        if last in local:
            leftover = local.replace(last, "", 1)    # e.g. "jdoe" minus "doe" -> "j"
            if leftover == "":
                return True                          # just the last name: "doe"
            if first in leftover:
                return True                          # "janedoe", "doe.jane"
            if leftover[0] == first[0] or leftover[-1] == first[0]:
                return True                          # "jdoe", "doej"

    # "janed": full first name followed by the start of the last name.
    if len(first) >= 3 and local.startswith(first):
        leftover = local[len(first):]
        if leftover:
            for last in last_names:
                if last.startswith(leftover):
                    return True
    return False


def email_matches_name_loosely(local_part, name):
    """A more forgiving version of email_matches_name(), used ONLY for an email found
    inside the person's own card (where it is very likely theirs anyway). Also accepts:

        surname anywhere, with a nickname/other first name   Omolola Ogunyemi -> lolaogunyemi
        a middle name used as the first name                   Michael Garrett Helms -> garrett.helms
        a shortened surname (5+ letters of a 7+ letter one)    Ronald Edelstein -> roedelst
        initials (plus digits)                                 Whitney Ayers -> wa10
    """
    if email_matches_name(local_part, name):
        return True
    tokens = name_tokens(name)
    if len(tokens) < 2:
        return False
    local = re.sub(r"[^a-z]", "", (local_part or "").lower())
    if not local:
        return False
    last = tokens[-1]
    other_words = tokens[:-1]

    # Surname (4+ letters) appears in full: "brandy.hemion", "william.harmon".
    if len(last) >= 4 and last in local:
        return True
    # Short surname plus another part of the name: "lee.day", "matt.orr".
    if len(last) >= 2 and last in local:
        leftover = local.replace(last, "", 1)
        for word in other_words:
            if len(leftover) >= 3 and (word.startswith(leftover) or leftover.startswith(word)):
                return True
    # Two different words of the name both appear: "kirby.cranford" for Kirby Cranford Lee.
    words_found = 0
    for word in tokens:
        if len(word) >= 3 and word in local:
            words_found += 1
    if words_found >= 2:
        return True
    # A shortened long surname: "edelst", "narasimh", "pogrebni", "robin835".
    if len(last) >= 7 and last[:5] in local:
        return True
    # Initials: "wa" for Whitney Ayers, "jmd" for Jane M. Doe.
    initials_all = "".join(word[0] for word in tokens)
    initials_first_last = tokens[0][0] + last[0]
    if local in (initials_all, initials_first_last):
        return True
    return False
