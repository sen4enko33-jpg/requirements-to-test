"""Personal data (PII) found and masked before the model and before the trace and the logs (task 4, step 3.1).

Two levels, because one detector does not fit both kinds of text:

  mask()           FULL: our rules + Microsoft Presidio (presidio-analyzer) with spaCy models for English
                   (en_core_web_md) and Ukrainian (uk_core_news_sm), which also finds names; a JSON text is masked value
                   by value. For what a PERSON wrote (the question, the history, the memory) and for the private data of
                   the TMS (its tool results).
  mask_patterns()  RULES ONLY: precise patterns with a checksum where there is one. For the public documents of the
                   corpus (search results, passages) and, as a second net, for every event of the trace and every line
                   of the server log.

Why the documents get only the rules: on the 1669 chunks of the corpus the name detector finds ~1030 "names", many of
them words of the requirements ("Item" 52, "Controller", "Linux", "Logout"; the small English model found 2211, with
"Cab" 129 and "Seller" 77), and Presidio's 1174 "IP addresses" are all section numbers ("3.2.3.1"); masked, the model
would lose what the requirements say. The rules find only the real e-mails of the authors (17).
IP addresses are therefore not masked at all: in this domain they cannot be told from section numbers.

  [PERSON]  a person's name: Presidio (spaCy NER); a "name" with a digit is not one ("REQ-33")            FULL only
  [EMAIL]   an e-mail address (ours: Presidio's own looks the domain up on the internet)
  [PHONE]   any number written with +<country code>; a Ukrainian one in local form, 0XX ... / 380 ... (ours);
            FULL adds Presidio's (phonenumbers: "(555) 123-4567")
  [CARD]    a payment card, 13-19 digits with a valid Luhn digit (ours; FULL adds Presidio's)
  [IBAN]    an IBAN of any country with valid mod-97 check digits (ours; FULL adds Presidio's)
  [SSN]     a US social security number (ours; FULL adds Presidio's)
  [IPN]     a Ukrainian tax number, РНОКПП / ІПН: 10 digits with a valid control digit (ours). A random 10-digit number
            passes the check 1 time in 11, so such a number is masked too (the safe side).

Masking is one-way: the model never gets the values, so its answer cannot repeat them."""
from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter
from functools import lru_cache

LABELS = ("PERSON", "EMAIL", "PHONE", "CARD", "IBAN", "SSN", "IPN")
MASKED = re.compile(r"\[(?:%s)\]" % "|".join(LABELS))
CYRILLIC = re.compile(r"[Ѐ-ӿ]")
SPACY_MODELS = {"en": "en_core_web_md", "uk": "uk_core_news_sm"}   # en sm masked roles ("Seller") and missed names
PRESIDIO = {"PERSON": "PERSON", "PHONE_NUMBER": "PHONE", "CREDIT_CARD": "CARD", "IBAN_CODE": "IBAN", "US_SSN": "SSN"}
SCORE_MIN = 0.5                         # Presidio's phone with no known region scores 0.4: a bare 10-digit number
IPN_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def iban_ok(s: str) -> bool:
    s = re.sub(r"\s", "", s).upper()
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def luhn_ok(s: str) -> bool:
    d = [int(c) for c in s if c.isdigit()][::-1]
    return sum(x if i % 2 == 0 else (x * 2 - 9 if x * 2 > 9 else x * 2) for i, x in enumerate(d)) % 10 == 0


def ipn_ok(s: str) -> bool:
    d = [int(c) for c in s if c.isdigit()]
    return len(d) == 10 and sum(w * x for w, x in zip(IPN_WEIGHTS, d)) % 11 % 10 == d[9]


# (label, pattern, check); the order is the priority when two overlap: an IBAN or a card holds runs of digits
RULES = (
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]){11,30}\b"), iban_ok),
    # the formats of cards only: 13-19 digits in one run, groups of four (4-4-4-1..7) or Amex 4-6-5, one separator.
    # "Any 13-19 digits with spaces or dashes" took the run id of a trace (20261209-105741-...) for a card whenever
    # its 14 digits passed Luhn, about one run in ten (step 3.3)
    ("CARD", re.compile(r"(?<![\d.,-])(?:\d{13,19}|\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}|\d{4}([ -])\d{6}\2\d{4,5})"
                        r"(?![\d.,]\d|-\w)"), luhn_ok),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"), None),
    ("PHONE", re.compile(r"(?<![\w+])\+\d{1,3}[ -]?\(?\d{1,4}\)?(?:[ -]?\d){6,10}(?!\d)"), None),
    ("PHONE", re.compile(r"(?<![\w+])(?:3\s?8\s?)?\(?0[ ]?[3-9]\d\)?[ -]?\d{3}[ -]?\d{2}[ -]?\d{2}(?!\d)"), None),
    ("SSN", re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"), None),
    ("IPN", re.compile(r"(?<![\d.,])\d{10}(?![\d.,]\d)"), ipn_ok),
)
COUNTRY_CODE = re.compile(r"\+\d{1,3}[ -]?$")


def _rule_spans(text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), label) for label, rx, check in RULES for m in rx.finditer(text)
            if check is None or check(m.group(0))]


_lock = threading.Lock()
_analyzer = None


def analyzer():
    """The Presidio engine with both spaCy models, made once per process (~1 s; the API makes it at start)."""
    global _analyzer
    with _lock:
        if _analyzer is None:
            from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)
            langs = list(SPACY_MODELS)
            nlp = NlpEngineProvider(nlp_configuration={
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": k, "model_name": v} for k, v in SPACY_MODELS.items()]}).create_engine()
            registry = RecognizerRegistry(supported_languages=langs)
            registry.load_predefined_recognizers(languages=langs, nlp_engine=nlp)
            _analyzer = AnalyzerEngine(nlp_engine=nlp, registry=registry, supported_languages=langs)
        return _analyzer


def _presidio_spans(text: str) -> list[tuple[int, int, str]]:
    """A text with Cyrillic letters is analysed by both models (a Ukrainian question may name "John Smith"): each
    keeps only the names in its own script; any other text by the English model."""
    results = [(r, "en") for r in analyzer().analyze(text=text, language="en", entities=list(PRESIDIO))]
    if CYRILLIC.search(text):
        results += [(r, "uk") for r in analyzer().analyze(text=text, language="uk", entities=list(PRESIDIO))]
    out = []
    for r, lang in results:
        label, start, value = PRESIDIO[r.entity_type], r.start, text[r.start:r.end]
        if r.score < SCORE_MIN or (label == "PERSON" and any(c.isdigit() for c in value)):
            continue
        if label == "PERSON" and bool(CYRILLIC.search(value)) != (lang == "uk"):
            continue
        if label == "PHONE":                                  # phonenumbers leaves the country code out: "+1 (555) ..."
            cc = COUNTRY_CODE.search(text, 0, start)
            start = cc.start() if cc else start
        out.append((start, r.end, label))
    return out


def _apply(text: str, spans: list[tuple[int, int, str]]) -> tuple[str, tuple]:
    taken: list[tuple[int, int, str]] = []
    for s, e, label in sorted(spans, key=lambda x: (LABELS.index(x[2]) if x[2] != "PERSON" else 99, x[0] - x[1])):
        if all(e <= ts or s >= te for ts, te, _ in taken) and not MASKED.fullmatch(text[s:e]):
            taken.append((s, e, label))
    out, found, pos = [], Counter(), 0
    for s, e, label in sorted(taken):
        out += [text[pos:s], f"[{label}]"]
        found[label] += 1
        pos = e
    out.append(text[pos:])
    return "".join(out), tuple(found.items())


@lru_cache(maxsize=4096)
def _full(text: str) -> tuple[str, tuple]:
    data = _json(text)
    if data is not None:                    # a tool result: the NER misses a name in '{"owner": "Taras Shevchenko"}',
        found: Counter = Counter()          # so every value is masked on its own
        return json.dumps(mask_obj(data, found), ensure_ascii=False), tuple(found.items())
    return _apply(text, _rule_spans(text) + _presidio_spans(text))


def _json(text: str):
    if text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


@lru_cache(maxsize=4096)
def _rules(text: str) -> tuple[str, tuple]:
    data = _json(text)
    if data is not None:                    # value by value: on the raw JSON text the e-mail rule took the "n" of an
        found: Counter = Counter()          # escaped newline ("to\naudit-team@...") and left "\[EMAIL]", broken JSON
        masked = mask_obj(data, found, full=False)
        return (json.dumps(masked, ensure_ascii=False) if found else text), tuple(found.items())
    return _apply(text, _rule_spans(text))


def mask(text: str) -> tuple[str, Counter]:
    """FULL: -> (the text with every value replaced by its mask, how many of each kind were found)."""
    if not text or not text.strip():
        return text, Counter()
    out, found = _full(text)
    return out, Counter(dict(found))


def mask_patterns(text: str) -> tuple[str, Counter]:
    """RULES ONLY (no names): for documents, the trace and the log."""
    if not text or not text.strip():
        return text, Counter()
    out, found = _rules(text)
    return out, Counter(dict(found))


def mask_text(text: str) -> str:
    return mask(text)[0]


def mask_obj(value, found: Counter | None = None, full: bool = True):
    """Every string inside dicts, lists and tuples masked (an event of the trace, a message); other values as they are."""
    if isinstance(value, str):
        out, f = (mask if full else mask_patterns)(value)
        if found is not None:
            found.update(f)
        return out
    if isinstance(value, dict):
        return {k: mask_obj(v, found, full) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(mask_obj(v, found, full) for v in value)
    return value
