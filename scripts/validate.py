#!/usr/bin/env python3
"""Static data-quality validator for the OpenFauna dataset.

Runs a set of deterministic, network-free checks over the files in data/ and
exits non-zero if any check fails. Designed to run in CI on every pull request.

Checks (each can be skipped with --skip <name>):
  structure  Every JSON data file (data/locales, data/validation, metadata,
             aliases, sources, media and curated names) parses to an object, has
             keys sorted ascending and ends with a newline.
  aliases    No alias key is an entry of any locale file (its name belongs under
             the canonical key); every alias canonical resolves (exists in
             en.json or is an allowlisted control label).
  shadowing  No locale uses the scientific name as the common-name value while
             base 'en' has a real common name, unless listed in
             data/validation/shadow_allowlist.json. This is the class of bug
             that hid bat common names behind their Latin names.
  casing     In lowercase-convention locales (fi, sv, no, pl) species common names
             start with a lowercase letter, except what keeps_capital allows:
             a Latin name in the key's genus, a synonym sharing the key's
             epithet, and separate-word genitive proper nouns (e.g. "Stellers
             sjolejon", "Thomas' galago"). It mirrors lowercaseInitial in
             cmd/import-taxonomy.
  dashes     No common-name value contains an em dash or en dash.
  english_echo
             No locale has more untranslated English fallbacks than its count
             in data/validation/english_echo_baseline.json.
  curated    Every entry of data/curated_names.json is present verbatim in its
             locale file.
  sources    Every link source in data/sources.json has a name and a url with
             an {id} placeholder.
  media_sources
             Every media source in data/media_sources.json has a name and a
             thumb template with an {id} placeholder.
  media      Every item in data/media.json names a known source, has an id and
             carries a license URI.
  labels     For each model label manifest in data/validation/labels/, the
             labels without a metadata record and the labels without a name
             equal data/validation/label_baseline.json exactly, so a change in
             label resolution is always a reviewed one.
  exclusions No cell listed in data/validation/taxonomy_exclusions.json is
             present in the locale data with its listed (wrong) value.
  fa_zwnj    No fa value holds a stray zero-width non-joiner (U+200C outside a
             word) or the bare form of a token listed in
             data/validation/fa_zwnj_tokens.json.

Usage:
  python3 scripts/validate.py                 # run all checks
  python3 scripts/validate.py --skip casing   # run all but the casing check
  python3 scripts/validate.py --quiet         # only print failures
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import unicodedata
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCALE_DIR = os.path.join(ROOT, "data", "locales")
ALIASES_FILE = os.path.join(ROOT, "data", "aliases.json")
METADATA_FILE = os.path.join(ROOT, "data", "metadata.json")
SOURCES_FILE = os.path.join(ROOT, "data", "sources.json")
MEDIA_SOURCES_FILE = os.path.join(ROOT, "data", "media_sources.json")
MEDIA_FILE = os.path.join(ROOT, "data", "media.json")
VALIDATION_DIR = os.path.join(ROOT, "data", "validation")
SHADOW_ALLOWLIST = os.path.join(VALIDATION_DIR, "shadow_allowlist.json")
CURATED_FILE = os.path.join(ROOT, "data", "curated_names.json")
ECHO_BASELINE = os.path.join(VALIDATION_DIR, "english_echo_baseline.json")
EXCLUSIONS_FILE = os.path.join(VALIDATION_DIR, "taxonomy_exclusions.json")
LABELS_DIR = os.path.join(VALIDATION_DIR, "labels")
LABEL_BASELINE = os.path.join(VALIDATION_DIR, "label_baseline.json")
FA_ZWNJ_TOKENS = os.path.join(VALIDATION_DIR, "fa_zwnj_tokens.json")

ZWNJ = "\u200c"

# Locales whose vernacular species names use a lowercase initial. Verified
# against the national authorities (Kotus/Luomus, Spakradet/Artdatabanken,
# Artsdatabanken/NNKF) and cross-checked with iNaturalist and eBird. da and is
# use Title Case by convention and are intentionally excluded.
LOWERCASE_LOCALES = ("fi", "sv", "no", "pl")

# English sound-event labels whose keys are binomial-shaped and would otherwise
# pollute the genus set (e.g. "Human vocal", "Power tools"). These are not
# species; their first token is not a real genus.
PSEUDO_GENERA = {"Human", "Power", "Motor", "Vehicle"}

# Alias canonicals that legitimately do not exist as a translated species
# (control-label aliases). The compiler treats them as no-ops.
ALIAS_CANONICAL_EXCEPTIONS = {"Noise"}

BINOMIAL_PREFIX = re.compile(r"^[A-Z][a-z]+ [a-z]+")


def read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def load_json(path: str):
    return json.loads(read_text(path))


def locale_paths() -> list[str]:
    return sorted(glob.glob(os.path.join(LOCALE_DIR, "*.json")))


def locale_name(path: str) -> str:
    return os.path.basename(path)[:-5]


def starts_upper(value: str) -> bool:
    for ch in value:
        if ch.isalpha():
            return ch.isupper()
    return False


class Report:
    def __init__(self, quiet: bool) -> None:
        self.quiet = quiet
        self.failures = 0

    def ok(self, check: str, msg: str) -> None:
        if not self.quiet:
            print(f"PASS  {check}: {msg}")

    def fail(self, check: str, lines: list[str]) -> None:
        self.failures += len(lines)
        print(f"FAIL  {check}: {len(lines)} problem(s)")
        for line in lines[:50]:
            print(f"        {line}")
        if len(lines) > 50:
            print(f"        ... and {len(lines) - 50} more")


def check_structure(report: Report) -> None:
    problems: list[str] = []
    files = locale_paths() + [ALIASES_FILE, METADATA_FILE, SOURCES_FILE,
                              MEDIA_SOURCES_FILE, MEDIA_FILE, SHADOW_ALLOWLIST, CURATED_FILE]
    files += sorted(set(glob.glob(os.path.join(VALIDATION_DIR, "**", "*.json"), recursive=True)) - set(files))
    for path in files:
        rel = os.path.relpath(path, ROOT)
        try:
            raw = read_text(path)
            data = json.loads(raw)
        except FileNotFoundError:
            problems.append(f"{rel}: file is missing")
            continue
        except json.JSONDecodeError as exc:
            problems.append(f"{rel}: invalid JSON ({exc})")
            continue
        if not raw.endswith("\n"):
            problems.append(f"{rel}: missing trailing newline")
        if not isinstance(data, dict):
            problems.append(f"{rel}: root is {type(data).__name__}, expected a JSON object")
            continue
        keys = list(data.keys())
        if keys != sorted(keys):
            problems.append(f"{rel}: keys are not sorted")
    if problems:
        report.fail("structure", problems)
    else:
        report.ok("structure", f"{len(files)} files well-formed, sorted, newline-terminated")


def check_aliases(report: Report, en: dict) -> None:
    aliases = load_json(ALIASES_FILE)
    problems: list[str] = []
    for path in locale_paths():
        loc = locale_name(path)
        for alias in sorted(aliases.keys() & load_json(path).keys()):
            if alias.startswith("_"):
                continue
            target = aliases[alias]
            if target == "" or target in aliases:
                fix = "its target is empty or itself an alias, which cmd/import-taxonomy leaves alone; retarget the alias"
            else:
                fix = f"its name belongs under {target!r} (cmd/import-taxonomy merges it)"
            problems.append(f"{loc}: {alias!r} is both an alias and a locale entry; {fix}")
    for alias, canonical in aliases.items():
        if alias.startswith("_"):
            continue
        if canonical not in en and canonical not in ALIAS_CANONICAL_EXCEPTIONS:
            problems.append(
                f"{alias!r} -> {canonical!r}: canonical missing from en.json (alias cannot inherit a translation)"
            )
    if problems:
        report.fail("aliases", problems)
    else:
        count = sum(1 for alias in aliases if not alias.startswith("_"))
        report.ok("aliases", f"{count} aliases consistent, no duplicates")


def check_shadowing(report: Report, en: dict) -> None:
    allow_doc = load_json(SHADOW_ALLOWLIST)
    allow = {loc: set(names) for loc, names in allow_doc.get("allow", {}).items()}
    has_en_name = {k for k, v in en.items() if v != k}
    problems: list[str] = []
    for path in locale_paths():
        loc = locale_name(path)
        if loc == "en":
            continue
        allowed = allow.get(loc, set())
        for key, value in load_json(path).items():
            if value == key and key in has_en_name and BINOMIAL_PREFIX.match(key):
                if key not in allowed:
                    problems.append(
                        f"{loc}: {key!r} uses the scientific name as its value while en has {en[key]!r}"
                    )
    if problems:
        report.fail("shadowing", problems)
        print("        (if a species genuinely has no native common name, "
              "add it to data/validation/shadow_allowlist.json)")
    else:
        report.ok("shadowing", "no scientific-name placeholders shadow a real en common name")


def build_genus_set(en: dict) -> set[str]:
    return {k.split(" ")[0] for k in en if BINOMIAL_PREFIX.match(k)} - PSEUDO_GENERA


def is_taxon_key(key: str, genus: set[str], en: dict, meta: dict) -> bool:
    if key.startswith("Human"):
        return False
    parts = key.split(" ")
    if len(parts) >= 2 and parts[0] in genus:
        return True
    if len(parts) == 1 and "_" in key:
        return False
    if len(parts) == 1 and en.get(key) and en[key] != key and not key.isupper():
        return True
    return key in meta


def keeps_capital(key: str, value: str) -> bool:
    """Mirror of lowercaseInitial in cmd/import-taxonomy/main.go; keep the two in step."""
    words, key_words = value.split(" "), key.split(" ")
    if words[0] == key_words[0]:
        return True  # Latin name in the key's genus
    if len(words) < 2:
        return False
    head = words[0]
    # a synonym sharing the key's epithet, or a separate-word genitive eponym
    return words[-1] == key_words[-1] or head.endswith(("s", "s’", "s'"))


def should_be_lowercase(key: str, value: str, genus: set[str], en: dict, meta: dict) -> bool:
    """True when a fi/sv/no taxon value ought to start lowercase but does not."""
    if not is_taxon_key(key, genus, en, meta):
        return False
    if not starts_upper(value):
        return False
    if value == en.get(key) and " " in value:
        return False  # multi-word English-phrase fallback, separate concern
    return not keeps_capital(key, value)


def check_casing(report: Report, en: dict, meta: dict) -> None:
    genus = build_genus_set(en)
    problems: list[str] = []
    for loc in LOWERCASE_LOCALES:
        path = os.path.join(LOCALE_DIR, f"{loc}.json")
        if not os.path.exists(path):
            continue
        for key, value in load_json(path).items():
            if should_be_lowercase(key, value, genus, en, meta):
                problems.append(f"{loc}: {key!r} -> {value!r} should start lowercase")
    if problems:
        report.fail("casing", problems)
    else:
        report.ok("casing", f"{', '.join(LOWERCASE_LOCALES)} species names follow the lowercase convention")


def check_dashes(report: Report) -> None:
    problems: list[str] = []
    for path in locale_paths():
        loc = locale_name(path)
        for key, value in load_json(path).items():
            if isinstance(value, str) and ("\u2014" in value or "\u2013" in value):
                problems.append(f"{loc}: {key!r} -> {value!r} contains an em/en dash")
    if problems:
        report.fail("dashes", problems)
    else:
        report.ok("dashes", "no em/en dashes in any common-name value")


def english_echo_counts(en: dict) -> dict:
    """Per-locale count of entries whose value equals the English common name
    verbatim (an untranslated English fallback). en's own real names are the
    reference; scientific-name shadows are excluded (the shadowing check owns
    those)."""
    en_real = {k: v for k, v in en.items()
               if isinstance(v, str) and v.strip() and v.strip().lower() != k.lower()}
    counts: dict[str, int] = {}
    for path in locale_paths():
        loc = locale_name(path)
        if loc.startswith("en"):
            continue
        n = 0
        for key, value in load_json(path).items():
            if not isinstance(value, str):
                continue
            ev = en_real.get(key)
            if ev is not None and value.strip() == ev.strip() and value.strip().lower() != key.lower():
                n += 1
        counts[loc] = n
    return counts


def check_english_echo(report: Report, en: dict) -> None:
    """Guard against new English fallbacks. A non-English locale value equal to the
    English common name is an untranslated placeholder; thousands remain for obscure
    species with no open-source name in the locale, which is acceptable, so this is a
    no-regression gate: each locale's count must not exceed the committed baseline in
    data/validation/english_echo_baseline.json. Refresh the baseline after a backfill
    that legitimately lowers the counts (python3 scripts/validate.py --write-echo-baseline)."""
    counts = english_echo_counts(en)
    if not os.path.exists(ECHO_BASELINE):
        report.fail("english_echo", [
            f"baseline {os.path.relpath(ECHO_BASELINE, ROOT)} is missing; the no-regression "
            "gate cannot run. Create it with: python3 scripts/validate.py --write-echo-baseline"])
        return
    baseline = load_json(ECHO_BASELINE).get("counts", {})
    problems: list[str] = []
    for loc in sorted(counts):
        base = baseline.get(loc)
        if base is None:
            problems.append(f"{loc}: {counts[loc]} English-fallback names but no baseline entry; "
                            "refresh the baseline (python3 scripts/validate.py --write-echo-baseline)")
        elif counts[loc] > base:
            problems.append(f"{loc}: {counts[loc]} English-fallback names, up from baseline {base} "
                            f"(+{counts[loc] - base}); translate them or revert")
    if problems:
        report.fail("english_echo", problems)
    else:
        report.ok("english_echo", f"no locale exceeds its English-fallback baseline "
                  f"({sum(counts.values())} total)")


def is_text(value) -> bool:
    """A string with something other than whitespace in it."""
    return isinstance(value, str) and bool(value.strip())


def label_gaps(en: dict, meta: dict, aliases: dict) -> dict[str, dict]:
    """Per model manifest: label names without a metadata record and label names
    without a common name (neither an en.json key nor an alias of one)."""
    gaps: dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join(LABELS_DIR, "*.txt"))):
        model = os.path.basename(path)[:-4]
        names = [line.strip() for line in read_text(path).splitlines() if line.strip()]
        gaps[model] = {
            "labels": len(names),
            "no_metadata": sorted(n for n in names if n not in meta),
            "no_name": sorted(n for n in names
                              if not is_text(en.get(n)) and not is_text(en.get(aliases.get(n)))),
        }
    return gaps


def check_labels(report: Report, en: dict, meta: dict) -> None:
    """Pin label resolution. The unresolved labels of every model manifest must equal
    the committed baseline: a newly unresolved label is a regression, a newly resolved
    one means the baseline is stale. Refresh it after a reviewed data change with
    python3 scripts/validate.py --write-label-baseline."""
    hint = "refresh with: python3 scripts/validate.py --write-label-baseline"
    if not glob.glob(os.path.join(LABELS_DIR, "*.txt")):
        report.fail("labels", [f"{os.path.relpath(LABELS_DIR, ROOT)} has no label manifests"])
        return
    if not os.path.exists(LABEL_BASELINE):
        report.fail("labels", [f"baseline {os.path.relpath(LABEL_BASELINE, ROOT)} is missing; {hint}"])
        return
    base = load_json(LABEL_BASELINE)
    gaps = label_gaps(en, meta, load_json(ALIASES_FILE))
    problems: list[str] = []
    for kind in ("no_metadata", "no_name"):
        base_kind = base.get(kind, {})
        for model in sorted(set(gaps) | set(base_kind)):
            if model not in gaps or model not in base_kind:
                where = "baseline" if model not in base_kind else "manifests"
                problems.append(f"{model}: {kind} is missing from the {where}; {hint}")
                continue
            now, then = set(gaps[model][kind]), set(base_kind[model])
            for name in sorted(now - then):
                problems.append(f"{model}: {name!r} is newly unresolved ({kind})")
            for name in sorted(then - now):
                problems.append(f"{model}: {name!r} is now resolved ({kind}) but still in the baseline; {hint}")
    if problems:
        report.fail("labels", problems)
        return
    for model, gap in gaps.items():
        report.ok("labels", f"{model}: {gap['labels']} labels, "
                  f"{len(gap['no_metadata'])} without metadata, {len(gap['no_name'])} without a name")


def check_exclusions(report: Report) -> None:
    """Cells listed in taxonomy_exclusions.json are known-wrong imported values. The
    importer never writes them, and a backfill or hand edit must not put one back."""
    if not os.path.exists(EXCLUSIONS_FILE):
        report.fail("exclusions", [f"{os.path.relpath(EXCLUSIONS_FILE, ROOT)} is missing; "
                                   "it is a required, version-controlled data file."])
        return
    excluded = load_json(EXCLUSIONS_FILE).get("exclude")
    if not isinstance(excluded, dict):
        report.fail("exclusions", [f"{os.path.relpath(EXCLUSIONS_FILE, ROOT)} has no \"exclude\" object"])
        return
    problems: list[str] = []
    count = 0
    for loc, cells in excluded.items():
        path = os.path.join(LOCALE_DIR, f"{loc}.json")
        if not isinstance(cells, dict):
            problems.append(f"{loc}: the exclusion list is not an object")
            continue
        if not os.path.exists(path):
            problems.append(f"{loc}: no locale file for the exclusion list")
            continue
        names = load_json(path)
        for sci, cell in cells.items():
            count += 1
            cell = cell if isinstance(cell, dict) else {}
            value, reason = cell.get("value"), cell.get("reason")
            if not (is_text(value) and is_text(reason)):
                problems.append(f"{loc}: {sci!r} needs a value and a reason")
            elif value != value.strip():
                problems.append(f"{loc}: {sci!r} has a value with leading or trailing whitespace")
            else:
                current = names.get(sci)
                if isinstance(current, str) and current.casefold() == value.casefold():
                    problems.append(f"{loc}: {sci!r} still has the excluded value {value!r}")
    if problems:
        report.fail("exclusions", problems)
    else:
        report.ok("exclusions", f"{count} excluded cells absent from the data")


def is_letter(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LM"


def has_stray_zwnj(value: str) -> bool:
    """True when a U+200C is not between two letters (leading, trailing, doubled,
    next to a space or punctuation), where it has no effect on letter joining."""
    return any(ch == ZWNJ and not (0 < i < len(value) - 1
                                   and is_letter(value[i - 1]) and is_letter(value[i + 1]))
               for i, ch in enumerate(value))


def word_tokens(value: str) -> list[str]:
    """Maximal runs of letters, marks and U+200C, the unit cmd/import-taxonomy
    looks up in fa_zwnj_tokens.json."""
    out, cur = [], []
    for ch in value:
        if ch == ZWNJ or is_letter(ch):
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out


def check_fa_zwnj(report: Report) -> None:
    """Persian joins or separates letters inside a word with U+200C. The token map
    lists words that must carry it; no fa value may hold the bare form of one, and
    no fa value may hold a U+200C outside a word."""
    rel = os.path.relpath(FA_ZWNJ_TOKENS, ROOT)
    if not os.path.exists(FA_ZWNJ_TOKENS):
        report.fail("fa_zwnj", [f"{rel} is missing; it is a required, version-controlled data file."])
        return
    tokens = load_json(FA_ZWNJ_TOKENS).get("tokens")
    if not isinstance(tokens, dict):
        report.fail("fa_zwnj", [f"{rel} has no \"tokens\" object"])
        return
    problems: list[str] = []
    if list(tokens) != sorted(tokens):
        problems.append(f"{rel}: tokens are not sorted")
    for bare, joined in tokens.items():
        if (not isinstance(joined, str) or not all(is_letter(ch) for ch in bare) or joined == bare
                or joined.replace(ZWNJ, "") != bare or has_stray_zwnj(joined)):
            problems.append(f"{rel}: {bare!r} -> {joined!r}: the key must be one word of letters "
                            "and the value the same word with U+200C inserted between letters")
    fa_path = os.path.join(LOCALE_DIR, "fa.json")
    for key, value in (load_json(fa_path) if os.path.exists(fa_path) else {}).items():
        if not isinstance(value, str):
            continue
        if has_stray_zwnj(value):
            problems.append(f"fa: {key!r} -> {value!r} has a U+200C that is not between two letters")
        for tok in word_tokens(value):
            if tok in tokens:
                problems.append(f"fa: {key!r} -> {value!r}: write {tok!r} as {tokens[tok]!r}")
    if problems:
        report.fail("fa_zwnj", problems)
    else:
        report.ok("fa_zwnj", f"no fa value holds the bare form of {len(tokens)} mapped tokens "
                  "or a stray U+200C")


def check_curated(report: Report, en: dict) -> None:
    """Every data/curated_names.json entry must appear verbatim in its locale file.
    The file holds hand-verified, reviewer-checked names (e.g. the issue #11 bat
    fixes); requiring an exact match locks them against silent regression. To change
    one, update curated_names.json in the same commit. An exact match also sidesteps
    the loanword case (es Orcinus orca "Orca", pt Herpailurus "Jaguarundi"), where the
    correct localized name legitimately equals the English name."""
    if not os.path.exists(CURATED_FILE):
        report.fail("curated", [
            f"{os.path.relpath(CURATED_FILE, ROOT)} is missing; the curated-name regression "
            "gate cannot run. It is a required, version-controlled data file."])
        return
    curated = load_json(CURATED_FILE).get("names", {})
    cache: dict[str, dict] = {}
    problems: list[str] = []
    for sci, locs in curated.items():
        for loc, expected in locs.items():
            path = os.path.join(LOCALE_DIR, f"{loc}.json")
            if loc not in cache:
                cache[loc] = load_json(path) if os.path.exists(path) else {}
            cur = cache[loc].get(sci)
            if not isinstance(cur, str) or not cur.strip():
                problems.append(f"{loc}: {sci!r} curated name is missing from the locale file")
            elif cur != expected:
                problems.append(f"{loc}: {sci!r} is {cur!r} but curated_names.json says {expected!r}")
    if problems:
        report.fail("curated", problems)
    else:
        n = sum(len(v) for v in curated.values())
        report.ok("curated", f"{n} curated names intact across locales")


def check_sources(report: Report) -> None:
    """data/sources.json must give every link source a name and a url template
    that contains the {id} placeholder, so the consumer can build a link."""
    try:
        sources = load_json(SOURCES_FILE)
    except (json.JSONDecodeError, FileNotFoundError) as exc:
        report.fail("sources", [f"cannot load sources.json: {exc}"])
        return
    if not isinstance(sources, dict):
        report.fail("sources", ["sources.json: root is not an object"])
        return
    problems: list[str] = []
    for key, src in sources.items():
        if not isinstance(src, dict):
            problems.append(f"{key}: entry is not an object")
            continue
        if not src.get("name"):
            problems.append(f"{key}: empty name")
        url = src.get("url", "")
        if not isinstance(url, str) or "{id}" not in url:
            problems.append(f"{key}: url missing {{id}} placeholder")
    if problems:
        report.fail("sources", problems)
    else:
        report.ok("sources", f"{len(sources)} link sources valid")


def check_media_sources(report: Report) -> None:
    """data/media_sources.json must give every media source a name and a thumb
    template that contains the {id} placeholder, mirroring check_sources."""
    try:
        sources = load_json(MEDIA_SOURCES_FILE)
    except (json.JSONDecodeError, FileNotFoundError) as exc:
        report.fail("media_sources", [f"cannot load media_sources.json: {exc}"])
        return
    if not isinstance(sources, dict):
        report.fail("media_sources", ["media_sources.json: root is not an object"])
        return
    problems: list[str] = []
    for key, src in sources.items():
        if not isinstance(src, dict):
            problems.append(f"{key}: entry is not an object")
            continue
        if not src.get("name"):
            problems.append(f"{key}: empty name")
        thumb = src.get("thumb", "")
        if not isinstance(thumb, str) or "{id}" not in thumb:
            problems.append(f"{key}: thumb missing {{id}} placeholder")
    if problems:
        report.fail("media_sources", problems)
    else:
        report.ok("media_sources", f"{len(sources)} media sources valid")


def check_media(report: Report) -> None:
    """data/media.json items must each name a known media source, carry a
    non-empty id, and carry a mandatory URI license. Mirrors
    dataset.ValidateMedia so the Python gate and the Go compiler agree."""
    try:
        media = load_json(MEDIA_FILE)
    except (json.JSONDecodeError, FileNotFoundError) as exc:
        report.fail("media", [f"cannot load media.json: {exc}"])
        return
    try:
        sources = load_json(MEDIA_SOURCES_FILE)
    except (json.JSONDecodeError, FileNotFoundError) as exc:
        report.fail("media", [f"cannot load media_sources.json: {exc}"])
        return
    if not isinstance(media, dict):
        report.fail("media", ["media.json: root is not an object"])
        return
    problems: list[str] = []
    count = 0
    for name, items in media.items():
        if not isinstance(items, list):
            problems.append(f"{name}: value is not a list")
            continue
        for i, item in enumerate(items):
            count += 1
            if not isinstance(item, dict):
                problems.append(f"{name}[{i}]: item is not an object")
                continue
            # Mirror Go's dataset.ValidateMedia, where source/id/license are typed
            # strings: require a string here too, so a null or non-string value is
            # rejected rather than coerced (str(None) == "None" would slip through),
            # and a list source cannot raise TypeError in the membership test.
            src = item.get("source")
            if not isinstance(src, str) or not src.strip():
                problems.append(f"{name}[{i}]: empty source")
            elif src not in sources:
                problems.append(f"{name}[{i}]: unknown source {src!r}")
            media_id = item.get("id")
            if not isinstance(media_id, str) or not media_id.strip():
                problems.append(f"{name}[{i}]: empty id")
            # Match Go's isLicenseURI: an absolute http(s) URI with a host. A bare
            # "https://" (no host) must fail here too, or it would pass the Python
            # gate but break the Go compiler.
            lic = item.get("license")
            if isinstance(lic, str):
                parsed_lic = urlparse(lic.strip())
                lic_ok = parsed_lic.scheme in ("http", "https") and bool(parsed_lic.netloc)
            else:
                lic_ok = False
            if not lic_ok:
                problems.append(f"{name}[{i}]: license must be a URI")
    if problems:
        report.fail("media", problems)
    else:
        report.ok("media", f"{count} media item(s) valid")


CHECKS = ("structure", "aliases", "shadowing", "casing", "dashes", "english_echo", "curated", "sources", "media_sources", "media", "labels", "exclusions", "fa_zwnj")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate OpenFauna dataset quality.")
    parser.add_argument("--skip", action="append", default=[], choices=CHECKS,
                        help="skip a named check (repeatable)")
    parser.add_argument("--quiet", action="store_true", help="only print failures")
    parser.add_argument("--write-echo-baseline", action="store_true",
                        help="record current per-locale English-fallback counts as the "
                             "baseline and exit (run after a legitimate backfill)")
    parser.add_argument("--write-label-baseline", action="store_true",
                        help="record the labels of every model manifest that lack metadata "
                             "or a name as the baseline and exit (run after a reviewed "
                             "data or manifest change)")
    args = parser.parse_args()

    if args.write_echo_baseline:
        en = load_json(os.path.join(LOCALE_DIR, "en.json"))
        counts = english_echo_counts(en)
        doc = {
            "_comment": "Per-locale count of values still equal to the English common name "
                        "(untranslated fallback). check_english_echo fails CI if any locale "
                        "exceeds its count here. Lower these by backfilling real translations, "
                        "then refresh with: python3 scripts/validate.py --write-echo-baseline",
            "counts": dict(sorted(counts.items())),
        }
        with open(ECHO_BASELINE, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        print(f"wrote {ECHO_BASELINE} ({sum(counts.values())} echoes across {len(counts)} locales)")
        return 0

    if args.write_label_baseline:
        gaps = label_gaps(load_json(os.path.join(LOCALE_DIR, "en.json")),
                          load_json(METADATA_FILE), load_json(ALIASES_FILE))
        doc = {
            "_comment": "Labels of each model manifest in data/validation/labels/ that have no "
                        "metadata record (no_metadata) or no common name (no_name). check_labels "
                        "fails CI if the current sets differ. Refresh after a reviewed change "
                        "with: python3 scripts/validate.py --write-label-baseline",
            "no_metadata": {m: g["no_metadata"] for m, g in sorted(gaps.items())},
            "no_name": {m: g["no_name"] for m, g in sorted(gaps.items())},
        }
        with open(LABEL_BASELINE, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        print(f"wrote {LABEL_BASELINE} ({len(gaps)} models)")
        return 0

    report = Report(args.quiet)

    if "structure" not in args.skip:
        check_structure(report)
        if report.failures:
            # Semantic checks assume well-formed dict files; do not run them on broken input.
            print(f"\nFAILED: {report.failures} structural problem(s). Skipping semantic checks.")
            return 1

    try:
        en = load_json(os.path.join(LOCALE_DIR, "en.json"))
        meta = load_json(METADATA_FILE)
    except (json.JSONDecodeError, FileNotFoundError) as exc:
        print(f"CRITICAL: failed to load essential data files (en.json or metadata.json): {exc}")
        return 1

    if "aliases" not in args.skip:
        check_aliases(report, en)
    if "shadowing" not in args.skip:
        check_shadowing(report, en)
    if "casing" not in args.skip:
        check_casing(report, en, meta)
    if "dashes" not in args.skip:
        check_dashes(report)
    if "english_echo" not in args.skip:
        check_english_echo(report, en)
    if "curated" not in args.skip:
        check_curated(report, en)
    if "sources" not in args.skip:
        check_sources(report)
    if "media_sources" not in args.skip:
        check_media_sources(report)
    if "media" not in args.skip:
        check_media(report)
    if "labels" not in args.skip:
        check_labels(report, en, meta)
    if "exclusions" not in args.skip:
        check_exclusions(report)
    if "fa_zwnj" not in args.skip:
        check_fa_zwnj(report)

    if report.failures:
        print(f"\nFAILED: {report.failures} problem(s) found.")
        return 1
    if not args.quiet:
        print("\nOK: all data-quality checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
