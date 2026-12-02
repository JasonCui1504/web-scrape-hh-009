"""
settings.py: constants used everywhere, plus loading and checking config.yaml.

The config is a big nested dictionary (a "map" in 106B terms) read from YAML. Several
layers can change it, applied in this order (later layers win):

    1. config.yaml next to scraper.py          (the shipped defaults)
    2. --config my_overrides.yaml              (optional extra file)
    3. --profile NAME                          (a preset from config.yaml's "profiles:")
    4. command-line flags like --max-pages 20

Each layer is "deep merged" onto the one before: nested dicts are merged key by key,
while lists and single values are replaced outright.

After merging, validate_config() checks every setting and raises ConfigError with a
readable list of problems, so a typo fails immediately instead of an hour into a crawl.
"""
import copy
import os
import re

import yaml

# The folder that contains scraper.py (one level above this package). Used to find
# config.yaml and schools.csv no matter which folder you start the program from.
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_DIR, "config.yaml")

# Confidence levels as numbers, so they can be compared ("is medium >= low?").
CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}

# Every column contacts.csv can have. config.yaml "output.columns" picks a subset/order.
ALL_COLUMNS = [
    "school", "state", "degree", "name", "credentials", "title", "role_category",
    "priority", "email", "email_source", "office_email", "phone", "profile_url",
    "confidence", "source_url", "school_url", "date_pulled",
]

# Columns of schools_report.csv (always all of them).
REPORT_COLUMNS = [
    "name", "state", "degree", "url", "alt_url", "status", "n_contacts",
    "n_priority1", "top_contacts", "pages_fetched", "office_emails", "notes",
]

# Possible values of the report's "status" column, in the order the report is sorted.
STATUSES = ["ok", "partial", "no_contacts", "no_url", "error"]


class ConfigError(Exception):
    """Raised when config.yaml (or an override) is missing or has invalid settings."""


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

def deep_merge(base, override):
    """Return a NEW dict: `base` with `override` merged on top.

    For each key in `override`:
      * if both sides hold a dict, merge those two dicts recursively;
      * otherwise the override's value simply replaces the base value.
    Neither input is modified (we work on a deep copy).
    """
    result = copy.deepcopy(base)
    if not override:
        return result
    for key, new_value in override.items():
        old_value = result.get(key)
        if isinstance(new_value, dict) and isinstance(old_value, dict):
            result[key] = deep_merge(old_value, new_value)      # recursive case
        else:
            result[key] = copy.deepcopy(new_value)              # replace
    return result


def read_yaml_file(path):
    """Read a YAML file and return its contents as a dict (or raise ConfigError)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except yaml.YAMLError as error:
        raise ConfigError(f"invalid YAML in {path}: {error}")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be a set of 'key: value' settings")
    return data


def load_config(extra_path=None, profile=None, overrides=None):
    """Build the final config: defaults -> extra file -> profile -> CLI overrides.

    Returns the merged, validated config dict.
    """
    config = read_yaml_file(DEFAULT_CONFIG_PATH)

    # Layer 2: an extra YAML file (skip it if it IS the default file).
    if extra_path:
        if os.path.abspath(extra_path) != os.path.abspath(DEFAULT_CONFIG_PATH):
            config = deep_merge(config, read_yaml_file(extra_path))

    # Layer 3: a named profile from the "profiles:" section.
    if profile:
        profiles = config.get("profiles") or {}
        if profile not in profiles:
            available = ", ".join(profiles) if profiles else "(none)"
            raise ConfigError(f"unknown profile '{profile}'. Available: {available}")
        config = deep_merge(config, profiles[profile] or {})
        config["_profile"] = profile            # remembered only for --dry-run output

    # Layer 4: values from command-line flags.
    if overrides:
        config = deep_merge(config, overrides)

    validate_config(config)
    return config


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
# Each check appends a human-readable message to `errors`. At the end, if the list is
# not empty, we raise one ConfigError that lists every problem at once.

def _is_int(value):
    # In Python, True/False are technically ints, so exclude bools explicitly.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_regex_list(patterns, label, errors):
    """Every entry must be a string that compiles as a regular expression."""
    for i, pattern in enumerate(patterns or []):
        if not isinstance(pattern, str):
            errors.append(f"{label}[{i}]: must be a string")
            continue
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as error:
            errors.append(f"{label}[{i}] bad regex {pattern!r}: {error}")


def _get_section(config, key, expected_type, errors):
    """Return config[key] if present and of the right type, else record an error."""
    if key not in config:
        errors.append(f"missing key: {key}")
        return None
    value = config[key]
    if not isinstance(value, expected_type):
        errors.append(f"{key}: expected {expected_type.__name__}, got {type(value).__name__}")
        return None
    return value


def validate_config(config):
    """Check every setting; raise ConfigError listing all problems found."""
    errors = []

    # --- simple lists -------------------------------------------------------
    list_keys = ["leadership_words", "title_words", "exclude_regex", "keep_regex", "non_title_regex",
                 "non_name_words", "credentials", "generic_email_regex", "bad_link_regex", "probe_paths",
                 "context_exclude_regex", "section_probe_paths", "office_email_skip_regex"]
    for key in list_keys:
        _get_section(config, key, list, errors)

    regex_keys = ["leadership_words", "title_words", "exclude_regex", "keep_regex", "non_title_regex",
                  "generic_email_regex", "bad_link_regex", "context_exclude_regex", "office_email_skip_regex"]
    for key in regex_keys:
        _check_regex_list(config.get(key), key, errors)

    for key in ["non_name_words", "credentials"]:
        for i, word in enumerate(config.get(key) or []):
            if not isinstance(word, str):
                # Classic YAML trap: unquoted on/off/yes/no become True/False.
                errors.append(f"{key}[{i}]: {word!r} must be a string (quote YAML words like on/off/yes/no)")

    all_paths = (config.get("probe_paths") or []) + (config.get("section_probe_paths") or [])
    for i, path in enumerate(all_paths):
        if not isinstance(path, str) or not path.startswith("/"):
            errors.append(f"probe_paths[{i}]: must be a string starting with '/'")

    # --- role categories ----------------------------------------------------
    categories = _get_section(config, "role_categories", list, errors)
    if categories is not None:
        if not categories:
            errors.append("role_categories: must not be empty")
        seen_names = set()
        for i, category in enumerate(categories):
            label = f"role_categories[{i}]"
            if not isinstance(category, dict):
                errors.append(f"{label}: must be a mapping")
                continue
            name = category.get("name")
            if not isinstance(name, str) or not name:
                errors.append(f"{label}.name: required string")
            elif name in seen_names:
                errors.append(f"{label}.name: duplicate '{name}'")
            seen_names.add(name)
            priority = category.get("priority")
            if not _is_int(priority) or priority < 1:
                errors.append(f"{label}.priority: required integer >= 1")
            include = category.get("include_regex")
            if not isinstance(include, list) or not include:
                errors.append(f"{label}.include_regex: required non-empty list")
            else:
                _check_regex_list(include, f"{label}.include_regex", errors)
            if "skip_regex" in category:
                if not isinstance(category["skip_regex"], list):
                    errors.append(f"{label}.skip_regex: must be a list")
                else:
                    _check_regex_list(category["skip_regex"], f"{label}.skip_regex", errors)
            if "require_leadership_word" in category:
                if not isinstance(category["require_leadership_word"], bool):
                    errors.append(f"{label}.require_leadership_word: must be true/false")

    # --- link keywords ------------------------------------------------------
    keywords = _get_section(config, "link_keywords", dict, errors)
    if keywords:
        for word, score in keywords.items():
            if not _is_number(score):
                errors.append(f"link_keywords['{word}']: score must be a number")

    # --- crawl --------------------------------------------------------------
    crawl = _get_section(config, "crawl", dict, errors)
    if crawl is not None:
        # (setting name, must be an int?, minimum allowed value or None)
        numeric_settings = [
            ("max_pages", True, 1), ("max_depth", True, 0), ("workers", True, 1),
            ("delay_seconds", False, 0), ("timeout", False, 1),
            ("min_link_score", False, None), ("probe_score", False, None),
            ("max_crawl_delay", False, 0), ("js_text_threshold", True, 0),
            ("max_page_bytes", True, 10000),
        ]
        for name, must_be_int, minimum in numeric_settings:
            value = crawl.get(name)
            ok_type = _is_int(value) if must_be_int else _is_number(value)
            if not ok_type:
                errors.append(f"crawl.{name}: required number")
            elif minimum is not None and value < minimum:
                errors.append(f"crawl.{name}: must be >= {minimum}")
        if not isinstance(crawl.get("respect_robots"), bool):
            errors.append("crawl.respect_robots: must be true/false")
        user_agent = crawl.get("user_agent")
        if not isinstance(user_agent, str) or "{contact}" not in user_agent:
            errors.append("crawl.user_agent: required string containing '{contact}'")

    # --- extraction ---------------------------------------------------------
    extraction = _get_section(config, "extraction", dict, errors)
    if extraction is not None:
        for name in ["title_only_max_priority", "max_titles_per_person", "max_block_chars"]:
            if not _is_int(extraction.get(name)):
                errors.append(f"extraction.{name}: required integer")
        if not isinstance(extraction.get("emit_title_only_rows"), bool):
            errors.append("extraction.emit_title_only_rows: must be true/false")

    # --- output -------------------------------------------------------------
    output = _get_section(config, "output", dict, errors)
    if output is not None:
        columns = output.get("columns")
        if not isinstance(columns, list) or not columns:
            errors.append("output.columns: required non-empty list")
        else:
            unknown = [c for c in columns if c not in ALL_COLUMNS]
            if unknown:
                errors.append(f"output.columns: unknown {unknown}; allowed: {ALL_COLUMNS}")
        priorities = output.get("priorities")
        if not isinstance(priorities, list) or not priorities or not all(_is_int(p) for p in priorities):
            errors.append("output.priorities: required non-empty list of integers")
        if output.get("min_confidence") not in CONFIDENCE_RANK:
            errors.append(f"output.min_confidence: one of {list(CONFIDENCE_RANK)}")
        if output.get("row_mode") not in ("person", "person_title"):
            errors.append("output.row_mode: 'person' or 'person_title'")
        if not isinstance(output.get("dir"), str):
            errors.append("output.dir: required string")

    # --- search -------------------------------------------------------------
    search = _get_section(config, "search", dict, errors)
    if search is not None:
        for name in ["engine_url", "resolve_query", "fallback_query"]:
            if not isinstance(search.get(name), str):
                errors.append(f"search.{name}: required string")
        if not isinstance(search.get("aggregator_domains"), list):
            errors.append("search.aggregator_domains: required list")
        if not _is_int(search.get("fallback_results")):
            errors.append("search.fallback_results: required integer")
        if not isinstance(search.get("enabled"), bool):
            errors.append("search.enabled: must be true/false")

    # --- email inference ----------------------------------------------------
    infer = _get_section(config, "infer_emails", dict, errors)
    if infer is not None:
        if not isinstance(infer.get("enabled"), bool):
            errors.append("infer_emails.enabled: must be true/false")
        if not _is_int(infer.get("min_examples")):
            errors.append("infer_emails.min_examples: required integer")

    if "profiles" in config and not isinstance(config["profiles"], dict):
        errors.append("profiles: must be a mapping of name -> overrides")

    if errors:
        raise ConfigError("config validation failed:\n  - " + "\n  - ".join(errors))
