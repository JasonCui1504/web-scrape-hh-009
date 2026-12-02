"""
rules.py: the "rulebook". Answers questions about short pieces of text:

    is_title("Associate Dean for Curriculum")      -> True   (looks like a job title)
    parse_name("Dr. Jane A. Doe, MD, PhD")         -> ParsedName("Jane A. Doe", ["MD", "PhD"])
    parse_oneliner("Jane Doe, MD - Registrar")     -> OneLinePerson("Jane Doe", ["MD"], "Registrar")
    classify("Associate Dean for UME")             -> category "UME leadership", priority 1
    explain("...")                                 -> a printable report of the above

Every rule comes from config.yaml. The Rules class reads the config once and
"compiles" each regular expression, so checking thousands of lines later is fast.

A quick regular-expression (regex) refresher, for reading the patterns below:
    \b        a word boundary (start or end of a word)
    (?:a|b)   group "a or b" without capturing it
    [A-Z]     one character in a range;  [^a-z] = one character NOT in the range
    x? x* x+  optional / zero or more / one or more of x
    ^ $       start / end of the text
    (?<!x)    "not preceded by x" (lookbehind);  (?!x) = "not followed by x"
    re.IGNORECASE makes matching case-insensitive.
"""
import re
from dataclasses import dataclass
from typing import List, NamedTuple

from .text_tools import PHONE_RE, norm_ws

# --------------------------------------------------------------------------- #
# Fixed patterns (not in config.yaml because they rarely need tuning)
# --------------------------------------------------------------------------- #

# Honorifics at the start of a name: "Dr. ", "Prof. ", "Mrs. " (possibly several).
HONORIFIC_RE = re.compile(r"^(?:(?:dr|prof|professor|mr|mrs|ms|mx|miss|rev|sir|dame)\.?\s+)+", re.IGNORECASE)
# A label before a name: "Name: Jane Doe", "Contact: Jane Doe".
LABEL_RE = re.compile(r"^(?:name|contact|title|position|role|job title|director|lead)\s*:\s*", re.IGNORECASE)
# Name suffixes: Jr, Sr, II, III, IV, V.
SUFFIX_RE = re.compile(r"^(?:jr|sr|ii|iii|iv|v)\.?$", re.IGNORECASE)
# Lowercase words allowed in the MIDDLE of a name: "Ana de la Cruz", "Ludwig van Beethoven".
NAME_PARTICLES = {"de", "del", "della", "der", "di", "da", "dos", "das", "du", "la", "le", "van", "von",
                  "bin", "ben", "al", "el", "y", "e", "st", "st.", "ter", "ten", "den", "mac"}
# One word of a name: a capital letter (incl. accented), then letters ' - or .
NAME_WORD_RE = re.compile(r"^[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’\-\.]*$")
# Unknown credentials after a comma, e.g. ", MHPE": 2+ capitals within a short token.
GENERIC_CREDENTIAL_RE = re.compile(r"^[A-Z][A-Za-z]{0,3}[A-Z][A-Za-z]{0,4}(?:-[A-Z]{1,3})?$")
# Words that mean the text is a sentence, not a job title.
SENTENCE_WORDS_RE = re.compile(
    r"\b(?:is|was|were|are|will|has|have|had|serves|served|joined|joins|leads|led|oversees|said|says|"
    r"please|you|your|we|our|named|appointed|announces?|welcomes?|congratulat\w*|click|visit|learn|"
    r"read|view|meet|my|he|she|his|her|they|their)\b", re.IGNORECASE)
# Separators in one-line entries: " - ", " – ", " | ", "•", ": ", tab.
ONE_LINE_SEPARATOR_RE = re.compile(r"\s+[-–—|•·]\s+|\s*[–—|•·]\s*|:\s+|\t+")
# "Office of the Registrar": a role word inside this phrase doesn't make it a job title.
OFFICE_PHRASE_RE = re.compile(r"\b(?:office|offices)\s+(?:of|for)\s+(?:the\s+)?[A-Za-z&' ]+", re.IGNORECASE)
# Common-noun endings that real surnames (7+ letters) almost never have:
# "Management", "Relations", "Milestones" are not people.
NOT_A_NAME_ENDING_RE = re.compile(
    r"(?:tion|tions|sion|sions|ment|ments|ness|ship|ships|ology|ologies|ities|ics|ance|ances|ives|ists|ings)$",
    re.IGNORECASE)
# All-caps words like "UME" or "MD" are acronyms, except Mc/Mac/O'/D' names ("McDonald").
ACRONYM_RE = re.compile(r"[A-Z]{2,}")
CELTIC_PREFIX_RE = re.compile(r"^(?:Mc|Mac|O'|D')")

# Safety limit for the small lookup caches below.
CACHE_LIMIT = 50000


# --------------------------------------------------------------------------- #
# Small result types ("structs")
# --------------------------------------------------------------------------- #
# A NamedTuple is a tuple whose fields also have names: you can write parsed.name or
# parsed[0]. It also compares equal to a plain tuple, which keeps the tests simple.

class ParsedName(NamedTuple):
    name: str                  # "Jane A. Doe"
    credentials: List[str]     # ["MD", "PhD"]


class OneLinePerson(NamedTuple):
    name: str
    credentials: List[str]
    title: str


@dataclass
class Classification:
    """The result of classify(). A @dataclass is like a C++ struct: named fields with
    default values, plus an automatic constructor and printout."""
    category: str = ""          # e.g. "UME leadership" ("" = no category)
    priority: int = 0           # 1 = most important
    matched: str = ""           # the include regex that matched
    excluded_by: str = ""       # the exclude regex that matched (title dropped)
    kept_by: str = ""           # the keep regex that matched (exclusions ignored)
    leadership_word: str = ""   # e.g. "dean"

    @property
    def ok(self):
        """True if the title landed in a category and wasn't excluded."""
        return bool(self.category) and not self.excluded_by


# --------------------------------------------------------------------------- #
# The rulebook
# --------------------------------------------------------------------------- #

def _compile_all(patterns):
    """Turn a list of regex strings into a list of (original_text, compiled_regex) pairs.
    We keep the original text so --explain can show which rule matched."""
    compiled = []
    for pattern in patterns:
        compiled.append((pattern, re.compile(pattern, re.IGNORECASE)))
    return compiled


def _compile_whole_words(words):
    """Like _compile_all, but each word must match as a whole word: "dean" should match
    "Associate Dean" but not "Deanna" or "Deans"."""
    compiled = []
    for word in words:
        regex = re.compile(r"(?<![A-Za-z])(?:" + word + r")(?![A-Za-z])", re.IGNORECASE)
        compiled.append((word, regex))
    return compiled


def _any_match(compiled_pairs, text):
    for _pattern, regex in compiled_pairs:
        if regex.search(text):
            return True
    return False


class Rules:
    """All recognition and classification rules, compiled from the config."""

    def __init__(self, config):
        self.config = config

        self.leadership_words = _compile_whole_words(config["leadership_words"])
        self.title_words = _compile_whole_words(list(config["title_words"]) + list(config["leadership_words"]))
        self.exclude = _compile_all(config["exclude_regex"])
        self.keep = _compile_all(config["keep_regex"])
        self.non_title = _compile_all(config["non_title_regex"])
        self.context_exclude = _compile_all(config["context_exclude_regex"])
        self.generic_email = _compile_all(config["generic_email_regex"])

        self.non_name_words = set()
        for word in config["non_name_words"]:
            self.non_name_words.add(word.lower())
        self.credentials = set()
        for credential in config["credentials"]:
            self.credentials.add(credential.replace(".", ""))     # "M.D." -> "MD"

        # Categories, sorted so the most important (priority 1) is checked first.
        self.categories = []
        sorted_categories = sorted(config["role_categories"], key=_category_priority)
        for category in sorted_categories:
            self.categories.append({
                "name": category["name"],
                "priority": category["priority"],
                "require": bool(category.get("require_leadership_word", False)),
                "include": _compile_all(category["include_regex"]),
                # a title matching skip_regex skips this category (e.g. keep provosts at priority 5)
                "skip": _compile_all(category.get("skip_regex") or []),
            })

        extraction = config["extraction"]
        self.title_only_max_priority = extraction["title_only_max_priority"]
        self.max_titles = extraction["max_titles_per_person"]
        self.max_block_chars = extraction["max_block_chars"]
        self.emit_title_only = extraction["emit_title_only_rows"]

        # Caches (memoization): the same line of text is often checked many times.
        self._is_title_cache = {}
        self._parse_name_cache = {}

    # ------------------------------------------------------------------ #
    # Classification: which category does a job title belong to?
    # ------------------------------------------------------------------ #
    def classify(self, title):
        """Decide the category of a job title.

        A line can hold several titles: "Associate Dean, Curriculum; Vice-Chair for Faculty
        Development". Each part (split at ";", " | " or " / ") is classified on its own and
        the BEST part counts, so an excluded side-role doesn't hide a wanted main role.
        If no part is wanted, the result for the first part is returned (e.g. "excluded").
        """
        parts = split_title_parts(title)
        if len(parts) == 1:
            return self._classify_one(parts[0])
        best = None
        first = None
        for part in parts:
            result = self._classify_one(part)
            if first is None:
                first = result
            if result.ok and (best is None or result.priority < best.priority):
                best = result
        return best if best is not None else first

    def _classify_one(self, title):
        """Classify ONE title (no ";" inside).

        Steps:
          1. Note the first leadership word (dean, director...) if any.
          2. If a keep_regex matches, skip step 3 (exclusions don't apply).
          3. If an exclude_regex matches, stop: the title is dropped.
          4. Check categories from priority 1 downward; the first whose include_regex
             matches wins (skipping categories that need a leadership word when the
             title has none).
        """
        text = norm_ws(title)
        result = Classification()

        for word, regex in self.leadership_words:
            if regex.search(text):
                result.leadership_word = word
                break

        for pattern, regex in self.keep:
            if regex.search(text):
                result.kept_by = pattern
                break

        if not result.kept_by:
            for pattern, regex in self.exclude:
                if regex.search(text):
                    result.excluded_by = pattern
                    return result

        for category in self.categories:
            if category["require"] and not result.leadership_word:
                continue
            if _any_match(category["skip"], text):
                continue
            for pattern, regex in category["include"]:
                if regex.search(text):
                    result.category = category["name"]
                    result.priority = category["priority"]
                    result.matched = pattern
                    return result
        return result

    def matches_target(self, text, max_priority=4):
        """Does `text` match any include regex of the targeted categories (1..4)?
        Used when joining a title split over two lines."""
        for category in self.categories:
            if category["priority"] > max_priority:
                continue
            if _any_match(category["include"], text):
                return True
        return False

    def explain(self, title):
        """A printable, step-by-step account of how `title` is handled (for --explain)."""
        parts = split_title_parts(title)
        if len(parts) > 1:
            lines = [f"Title: {norm_ws(title)!r}",
                     f"  contains {len(parts)} titles (split at ; | or ' / '); each is checked, the best one counts:"]
            for part in parts:
                for line in self._explain_one(part).splitlines():
                    lines.append("    " + line)
            result = self.classify(title)
            if result.ok:
                lines.append(f"  OVERALL RESULT: {result.category} (priority {result.priority})")
            else:
                lines.append("  OVERALL RESULT: dropped")
            return "\n".join(lines)
        return self._explain_one(parts[0])

    def _explain_one(self, title):
        text = norm_ws(title)
        lines = [f"Title: {text!r}"]

        looks_like_title = self.is_title(text)
        if looks_like_title:
            lines.append("  looks like a job title to the extractor: yes")
        else:
            lines.append("  looks like a job title to the extractor: NO (needs a title/leadership word, "
                         "<=20 words, not a sentence, not non_title_regex)")
        for pattern, regex in self.non_title:
            if regex.search(text):
                lines.append(f"    non_title_regex matched: {pattern}")

        result = self._classify_one(text)
        lines.append(f"  leadership word: {result.leadership_word or '(none)'}")
        if result.kept_by:
            lines.append(f"  keep_regex matched (exclusions bypassed): {result.kept_by}")
        if result.excluded_by:
            lines.append(f"  EXCLUDED by exclude_regex: {result.excluded_by}")
            lines.append("  RESULT: dropped")
            return "\n".join(lines)

        for category in self.categories:
            hits = []
            for pattern, regex in category["include"]:
                if regex.search(text):
                    hits.append(pattern)
            requirement = " (requires leadership word)" if category["require"] else ""
            header = f"  [{category['priority']}] {category['name']}{requirement}"
            skipped_by = [p for p, rx in category["skip"] if rx.search(text)]
            if hits and skipped_by:
                lines.append(f"{header}: include matched {hits} but skip_regex {skipped_by} -> skipped")
            elif hits and category["require"] and not result.leadership_word:
                lines.append(f"{header}: include matched {hits} but no leadership word -> skipped")
            elif hits:
                lines.append(f"{header}: matched {hits}")
            else:
                lines.append(f"{header}: no match")

        if result.category:
            lines.append(f"  RESULT: {result.category} (priority {result.priority}) via {result.matched!r}")
        else:
            lines.append("  RESULT: no category -> dropped")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # Recognition: is this line a job title?
    # ------------------------------------------------------------------ #
    def is_title(self, text):
        """True if `text` looks like a job title (with caching)."""
        key = norm_ws(text)
        if key in self._is_title_cache:
            return self._is_title_cache[key]
        answer = self._is_title_uncached(key)
        if len(self._is_title_cache) < CACHE_LIMIT:
            self._is_title_cache[key] = answer
        return answer

    def _is_title_uncached(self, text):
        text = text.replace("’", "'").replace("‘", "'")    # curly quotes -> '

        # Too long to be a title?
        if not text or len(text) > 170 or len(text.split()) > 20:
            return False
        # Emails, web addresses and phone numbers are not titles.
        if "@" in text or PHONE_RE.search(text):
            return False
        if re.search(r"https?://|www\.|\b[\w-]+\.(?:edu|org|com|gov)\b", text, re.IGNORECASE):
            return False
        # Must contain a role word (dean, director, coordinator...), and that word must
        # not sit only inside an "Office of the X" phrase.
        text_without_office_phrase = OFFICE_PHRASE_RE.sub(" ", text)
        if not _any_match(self.title_words, text_without_office_phrase):
            return False
        # Section headings, event names, forms... (non_title_regex in config.yaml).
        if _any_match(self.non_title, text):
            return False
        # Sentences ("Dr. Doe is the dean...").
        if SENTENCE_WORDS_RE.search(text):
            return False
        if text.endswith((".", "!", "?")) and len(text.split()) > 6:
            if not re.search(r"\b(?:Jr|Inc|St)\.$", text):
                return False
        return True

    # ------------------------------------------------------------------ #
    # Recognition: is this text a person's name?
    # ------------------------------------------------------------------ #
    def is_credential(self, token, allow_unknown=True):
        """Is `token` a degree/credential like MD, PhD, M.Ed.?
        With allow_unknown=True, unknown short capitalized tokens like "MHPE" also count."""
        cleaned = token.strip().strip(",;").replace(".", "")
        if cleaned in self.credentials:
            return True
        if not allow_unknown:
            return False
        return bool(GENERIC_CREDENTIAL_RE.match(cleaned)) and len(cleaned) <= 9

    def parse_name(self, text):
        """Return ParsedName(name, credentials) if `text` is a person's name, else None.

        "Dr. Jane A. Doe, MD, PhD" -> ParsedName("Jane A. Doe", ["MD", "PhD"])
        "Doe, Jane, MEd"           -> ParsedName("Jane Doe", ["MEd"])
        "Medical Education"        -> None
        """
        key = norm_ws(text)
        if key in self._parse_name_cache:
            return self._parse_name_cache[key]
        answer = self._parse_name_uncached(key)
        if len(self._parse_name_cache) < CACHE_LIMIT:
            self._parse_name_cache[key] = answer
        return answer

    def _parse_name_uncached(self, text):
        # Step 1: strip labels/punctuation and alumni class years ("Annette Grajny, MD '04");
        # then reject anything with digits, @, / or a URL.
        text = LABEL_RE.sub("", text).strip(" ,;:-–—|•·*")
        text = re.sub(r"\s*['’]\d{2}\b", "", text).strip(" ,")
        if not text or len(text) > 90:
            return None
        if re.search(r"\d|@|/|https?:", text):
            return None

        # Step 2: drop nicknames in brackets/quotes: Robert (Bob) Smith -> Robert Smith.
        text = re.sub(r"\([^)]*\)|\"[^\"]*\"|“[^”]*”|‘[^’]*’", " ", text)
        text = norm_ws(text)
        text = HONORIFIC_RE.sub("", text).strip()

        # Step 3: split on commas. The first part is the name; later parts must be
        # credentials ("MD") or suffixes ("Jr."). Special case: "Last, First".
        parts = []
        for part in text.split(","):
            if part.strip():
                parts.append(part.strip())
        if not parts:
            return None
        name_part = parts[0]
        rest = parts[1:]
        credentials = []
        suffixes = []

        if rest:
            first_word_after_comma = rest[0].split()[0]
            if not self.is_credential(first_word_after_comma) and not SUFFIX_RE.match(rest[0]):
                # Could be "Doe, Jane" or "Doe, Jane, MD". Only accept short pieces
                # whose remaining parts are all credentials/suffixes.
                looks_reversed = len(name_part.split()) <= 2 and 1 <= len(rest[0].split()) <= 3
                if looks_reversed and self._all_credentials_or_suffixes(rest[1:]):
                    name_part = rest[0] + " " + name_part
                    rest = rest[1:]
                else:
                    return None          # e.g. "Jane Doe, Associate Dean" is not a bare name

        for part in rest:
            if SUFFIX_RE.match(part):
                suffixes.append(part)
            elif self._all_tokens_are_credentials(part):
                for token in part.split():
                    credentials.append(token.strip())
            else:
                return None

        # Step 4: credentials written without a comma at the end: "John Smith MD".
        words = name_part.split()
        while words and self.is_credential(words[-1], allow_unknown=False):
            credentials.insert(0, words.pop())
        while words and SUFFIX_RE.match(words[-1]):
            suffixes.insert(0, words.pop())

        # Step 5: a name has 2 to 5 words.
        if len(words) < 2 or len(words) > 5:
            return None

        # Step 6: "JANE DOE" -> "Jane Doe" (and "O'BRIEN" -> "O'Brien").
        long_words = [w for w in words if len(w.strip(".")) > 1]
        if long_words and all(w.isupper() for w in long_words):
            words = [_fix_all_caps_word(w) for w in words]

        # Step 7: check every word.
        for i, word in enumerate(words):
            lower = word.lower()
            is_middle = 0 < i < len(words) - 1
            if lower in NAME_PARTICLES and is_middle:
                continue                                    # "de", "van" in the middle
            if not NAME_WORD_RE.match(word):
                return None                                 # must start with a capital
            core = lower.strip(".’'")
            if len(core) <= 1:
                continue                                    # an initial like "A."
            if core in self.non_name_words:
                return None                                 # "Medical", "Office"...
            if len(core) > 4 and core.rstrip("s") in self.non_name_words:
                return None                                 # plurals: "Programs"
            if len(core) >= 7 and NOT_A_NAME_ENDING_RE.search(core):
                return None                                 # "Management"
            if ACRONYM_RE.search(word) and not CELTIC_PREFIX_RE.match(word):
                return None                                 # "UME", "MD"

        # Step 8: at least two real words (not just initials), and the last isn't an initial.
        real_words = 0
        for word in words:
            if len(word.strip(".")) > 1:
                real_words += 1
        if real_words < 2:
            return None
        if len(words[-1].strip(".")) < 2:
            return None

        return ParsedName(" ".join(words + suffixes), credentials)

    def _all_tokens_are_credentials(self, part):
        for token in part.split():
            if not self.is_credential(token):
                return False
        return True

    def _all_credentials_or_suffixes(self, parts):
        for part in parts:
            if not SUFFIX_RE.match(part) and not self._all_tokens_are_credentials(part):
                return False
        return True

    # ------------------------------------------------------------------ #
    # Recognition: a whole person on one line
    # ------------------------------------------------------------------ #
    def parse_oneliner(self, text):
        """Recognize a name AND a title on one line. Returns OneLinePerson or None.

        Handles:  "Jane Doe, MD - Associate Dean"     (name, separator, title)
                  "Registrar: John Smith"             (title, separator, name)
                  "Jane Doe (Registrar)"
                  "Jane Doe, MD, PhD, Associate Dean" (comma-separated)
                  "Chair, Dept. of Pediatrics, Tom Hanks, MD"
        """
        text = norm_ws(text)
        if len(text) > 230 or len(text) < 5:
            return None

        # Pattern A: split at each separator and test both orders.
        for match in ONE_LINE_SEPARATOR_RE.finditer(text):
            left = text[:match.start()].strip(" ,")
            right = text[match.end():].strip(" ,")
            if not left or not right:
                continue
            name = self.parse_name(left)
            if name and self.is_title(right):
                return OneLinePerson(name.name, name.credentials, right)
            name = self.parse_name(right)
            if name and self.is_title(left):
                return OneLinePerson(name.name, name.credentials, left)

        # Pattern B: "Name (Title)".
        match = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", text)
        if match:
            name = self.parse_name(match.group(1))
            if name and self.is_title(match.group(2)):
                return OneLinePerson(name.name, name.credentials, match.group(2).strip())

        # Pattern C: comma-separated. Try the longest name prefix first, so credentials
        # ("Jane Doe, MD, PhD") stay with the name.
        parts = [part.strip() for part in text.split(",")]
        if len(parts) >= 2:
            for k in range(len(parts) - 1, 0, -1):
                name = self.parse_name(", ".join(parts[:k]))
                if name:
                    rest = ", ".join(parts[k:])
                    if self.is_title(rest):
                        return OneLinePerson(name.name, name.credentials, rest)
                    break
            # ...or the title comes first: "Chair, Department of X, Jane Doe".
            for k in range(1, len(parts)):
                head = ", ".join(parts[:k])
                if self.is_title(head):
                    name = self.parse_name(", ".join(parts[k:]))
                    if name:
                        return OneLinePerson(name.name, name.credentials, head)
        return None

    # ------------------------------------------------------------------ #
    def is_generic_email(self, email):
        """Is this an office inbox (meded@, registrar@...) rather than a person?"""
        local_part = email.split("@")[0]
        return _any_match(self.generic_email, local_part)


def split_title_parts(title):
    """"Associate Dean, Curriculum; Professor of Medicine" -> ["Associate Dean, Curriculum",
    "Professor of Medicine"]. Splits at ";", " | " and " / " (with spaces, so
    "Technologist/Designer" stays one title)."""
    parts = []
    for part in re.split(r";|\s\|\s|\s/\s", title or ""):
        part = norm_ws(part)
        if part:
            parts.append(part)
    if not parts:
        parts = [norm_ws(title)]
    return parts


def _category_priority(category):
    """Sort key: categories are ordered by their priority number."""
    return category["priority"]


def _fix_all_caps_word(word):
    """"DOE" -> "Doe", "O'BRIEN" -> "O'Brien", "SMITH-JONES" -> "Smith-Jones"; initials unchanged."""
    if len(word.strip(".")) <= 1:
        return word
    word = word.capitalize()
    result = ""
    for i, ch in enumerate(word):
        if i > 0 and word[i - 1] in "-'’":
            result += ch.upper()
        else:
            result += ch
    return result
