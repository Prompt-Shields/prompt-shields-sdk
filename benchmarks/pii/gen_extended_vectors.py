"""Generate the shared vectors for the opt-in PII detector (#351).

    PYTHONPATH=packages/sdk python benchmarks/pii/gen_extended_vectors.py          # write
    PYTHONPATH=packages/sdk python benchmarks/pii/gen_extended_vectors.py --check  # verify

``schemas/pii-extended/vectors.v1.json`` is generated from the SDK
(``prompt_shields.pii_extended``, rule-based) and checked by both sides:
``packages/sdk/tests/test_pii_extended_vectors.py`` and the gateway port
``gateway/src/middlewares/router/piiExtended.test.ts``. It holds:

- ``lexicon``: every word list the rules use, so the gateway port is checked
  word for word, not only on the examples below;
- ``cases``: hand-written texts (with detector options) and the categories
  the SDK reports for them;
- ``datasets``: for every example of the two benchmark files, the categories
  the SDK reports (by example id; the texts stay in ``benchmarks/pii/``).

If a change to the rules is intended, regenerate the file from the SDK and
update the gateway port in the same PR.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = ROOT / "schemas" / "pii-extended" / "vectors.v1.json"
DATASETS = ("dataset.v1.jsonl", "dataset.optin.v1.jsonl", "dataset.optin.v2.jsonl")

# (name, text, options). Options are detect_pii_categories_extended keywords.
CASES: list[tuple[str, str, dict]] = [
    ("empty", "", {}),
    ("plain-prose", "Please summarise the attached quarterly report.", {}),
    ("given-and-surname", "Ring Lars Andersson i morgon.", {}),
    ("given-name-alone", "Anna will join later.", {}),
    ("given-name-lowercase-next", "Maria is here.", {}),
    ("given-name-company", "Erik AB levererar i dag.", {}),
    ("given-name-month", "Karl May visited.", {}),
    ("particle-surname", "Contact Daan de Jong for details.", {}),
    ("two-particles", "Sophie van der Berg signed.", {}),
    ("hyphenated-given", "Anna-Karin Berg ringde.", {}),
    ("long-hyphen-chain", "Anna-B-C-D Berg", {}),
    ("title", "Frau Weber hat angerufen.", {}),
    ("title-with-dot", "M. Dubois arrive demain.", {}),
    ("title-lowercase-next", "Dr who knows", {}),
    ("cue-en", "Hi, my name is Priyanka.", {}),
    ("cue-sv", "Hej, jag heter Gunnel.", {}),
    ("cue-pl", "Nazywam się Kowalczyk.", {}),
    ("cue-comma", "my name is, Tom", {}),
    ("label", "Patient: Holmberg, born 1970.", {}),
    ("label-no-colon", "Patient Holmberg", {}),
    ("all-caps-surname", "Lars ANDERSSON", {}),
    ("digit-surname", "Lars B2B", {}),
    ("names-off", "Ring Lars Andersson i morgon.", {"names": False}),
    ("street-sv", "Jag bor på Storgatan 12.", {}),
    ("street-sv-comma", "Storgatan, 12", {}),
    ("street-no-separate", "Kongens gate 5, Oslo", {}),
    ("street-de", "Bahnhofstraße 3a", {}),
    ("street-fr", "12 rue de la Paix, Paris", {}),
    ("street-fr-bis", "4 bis avenue Foch", {}),
    ("street-it", "Via Roma, 3", {}),
    ("street-pl", "ul. Długa 5", {}),
    ("street-es", "Calle Mayor 12", {}),
    ("street-gb", "10 High Street", {}),
    ("street-gb-abbrev", "221B Baker St", {}),
    ("postcode-gb", "Post it to SW1A 1AA please.", {}),
    ("street-without-number", "Storgatan is busy today.", {}),
    ("version-not-street", "Upgrade to 10 Server Edition.", {}),
    ("addresses-off", "Jag bor på Storgatan 12.", {"addresses": False}),
    ("health-en", "She was diagnosed last year.", {}),
    ("health-stem-sv", "Han är sjukskriven.", {}),
    ("health-phrase", "Her blood pressure is high.", {}),
    ("health-ambiguous", "Run the diagnostics suite.", {}),
    ("health-recipe", "Das Rezept für Kuchen.", {}),
    ("financial-phrase", "Send your bank account number.", {}),
    ("financial-acronym", "Mein BIC lautet DEUTDEFF.", {}),
    ("financial-acronym-lowercase", "the bic pen", {}),
    ("financial-stem", "Mitt kontonummer är hemligt.", {}),
    ("financial-trigram", "Il numero di conto è pronto.", {}),
    ("iban-is-financial", "IBAN DE89 3704 0044 0532 0130 00", {}),
    ("iban-vocabulary-off", "DE89 3704 0044 0532 0130 00", {"vocabulary": False}),
    ("vocabulary-off", "She was diagnosed last year.", {"vocabulary": False}),
    ("all-off", "Lars Andersson, Storgatan 12, diagnos",
     {"names": False, "addresses": False, "vocabulary": False}),
    ("default-categories-kept", "Mail lars@example.com, Storgatan 12", {}),
    ("unicode-digits", "Storgatan ١٢", {}),
    ("title-lowercase", "Ring fru Berg i morgon.", {}),
    ("title-lowercase-abbrev", "Chiedi al dott. Russo.", {}),
    ("title-inflected", "Rozmawiałem z panią Nowak.", {}),
    ("title-lowercase-next-lowercase", "the pan is hot", {}),
    ("inflected-given-pl", "Zapytaj Piotra Nowaka.", {}),
    ("cue-new", "Mitt navn er Strand.", {}),
    ("label-new", "Ansprechpartner: Bauer", {}),
    ("sign-off-given", "Mvh\nKarin", {}),
    ("sign-off-two-words", "Kind regards,\nQuentin Blake", {}),
    ("sign-off-space", "Hilsen Quentin Blake", {}),
    ("sign-off-strict-space", "with regards Quentin Blake", {}),
    ("sign-off-team", "Kind regards, Customer Service", {}),
    ("sign-off-lowercase", "Viele Grüße aus Berlin", {}),
    ("name-before-street-word", "Karl Johans gate er stengt.", {}),
    ("name-after-street-word", "L'avenue Victor Hugo est fermée.", {}),
    ("street-sv-separate", "Södra vägen 7", {}),
    ("street-hyphenated", "Kaiser-Wilhelm-Straße 3", {}),
    ("street-abbrev-str", "Goethestr. 7", {}),
    ("street-it-particles", "Via dei Mille 8", {}),
    ("street-no-street-word-postcode", "Strøget 2, 5000 Odense C", {}),
    ("street-parts-postcode", "Kungsgatan 8B, 2 tr, 411 19 Göteborg", {}),
    ("postcode-without-town", "Room 12, 4000 people", {}),
    ("po-box", "PO Box 123", {}),
    ("po-box-de", "Postfach 10 12 34", {}),
    ("box-alone", "Put it in Box 3.", {}),
    ("mixed", "Namn: Lars Andersson, Storgatan 12, diagnos: astma, IBAN SE45 5000 0000 0583 9825 7466", {}),
]


def _sorted(words) -> list[str]:
    return sorted(words)


def build() -> dict:
    from prompt_shields import pii_extended as m

    lexicon = {
        "given_names": _sorted(m._GIVEN_NAMES),
        "particles": _sorted(m._PARTICLES),
        "not_surnames": _sorted(m._NOT_SURNAMES),
        "titles": _sorted(m._TITLES),
        "name_cues": [list(c) for c in m._NAME_CUES],
        "name_labels": _sorted(m._NAME_LABELS),
        "lower_titles": _sorted(m._LOWER_TITLES),
        "sign_offs": _sorted(m._SIGN_OFFS),
        "sign_offs_strict": _sorted(m._SIGN_OFFS_STRICT),
        "street_words_after": _sorted(m._STREET_WORDS_AFTER),
        "street_words_before": _sorted(m._STREET_WORDS_BEFORE),
        "vocabulary": {
            cat: {kind: _sorted(words) for kind, words in v.items()}
            for cat, v in sorted(m._VOCAB.items())
        },
    }
    cases = [
        {"name": name, "text": text, "options": opts,
         "expected": m.detect_pii_categories_extended(text, **opts)}
        for name, text, opts in CASES
    ]
    datasets = {}
    for fname in DATASETS:
        with (HERE / fname).open(encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]
        datasets[fname] = {r["id"]: m.detect_pii_categories_extended(r["text"]) for r in recs}
    return {
        "_comment": "Generated by benchmarks/pii/gen_extended_vectors.py from "
                    "prompt_shields.pii_extended (rule-based). Checked by the SDK and "
                    "the gateway port (gateway/src/middlewares/router/piiExtended.ts). "
                    "Do not edit by hand.",
        "version": 1,
        "lexicon": lexicon,
        "cases": cases,
        "datasets": datasets,
    }


def render(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the file is stale")
    args = ap.parse_args(argv)
    text = render(build())
    if args.check:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print(f"{OUT.relative_to(ROOT)} is stale: run {Path(__file__).relative_to(ROOT)}",
                  file=sys.stderr)
            return 1
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
