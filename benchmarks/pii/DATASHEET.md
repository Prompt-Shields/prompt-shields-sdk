# Datasheet: Nordic/EU PII benchmark (#35)

A datasheet for the four labelled datasets in this folder, in the style of
"Datasheets for Datasets" (Gebru et al.). Results are in `report.md`; how the
detectors work and what changed is in `README.md`.

## Motivation

- **Purpose:** measure the precision and recall of the PII detectors that
  decide prompt sensitivity and pseudonymisation: the SDK's default
  `prompt_shields.pii`, the opt-in `prompt_shields.pii_extended`, and their
  gateway ports. The recall numbers feed the CI gate in `thresholds.json`.
- **Focus:** Nordic and EU text, because that is where the product is used and
  where general-purpose PII tools are weakest (personal identity numbers,
  IBANs, local phone formats, inflected names, local street forms).
- **Not for:** training a model, or measuring anything on real prompts. The
  numbers are an upper bound for real traffic (see Limitations).

## Composition

| file | version | examples | positive | hard negative | plain negative | categories labelled | how made |
|---|---|---:|---:|---:|---:|---|---|
| `dataset.v1.jsonl` | v1 | 716 | 474 | 209 | 33 | all 10 | generated, seed 35 |
| `dataset.optin.v1.jsonl` | v1 | 141 | 102 | 39 | 0 | person_name, postal_address, health_data, financial_data | hand-written |
| `dataset.optin.v2.jsonl` | v2 | 198 | 143 | 55 | 0 | person_name, postal_address | hand-written, frozen before tuning |
| `dataset.checksum.v1.jsonl` | v1 | 148 | 76 | 72 | 0 | national_id, iban | generated, seed 3501 |

Locales: se, no, dk, fi, de, fr, nl, es, it, pl, gb (the checksum set: se,
no, dk, fi only).

Label support on `dataset.v1.jsonl`: phone 132, person_name 104,
financial_data 104, email 99, iban 82, national_id 68, credit_card 44,
ip_address 44, health_data 22, postal_address 22.

What each set covers:

- **`dataset.v1.jsonl`:** emails, phone numbers (international, trunk-0 and
  grouped national forms), IBANs (compact and grouped), card numbers, IP
  addresses, national IDs (SE personnummer and samordningsnummer, NO
  fødselsnummer, D-number and Tenor test numbers, DK CPR, FI HETU, plus NL BSN,
  PL PESEL, ES DNI and FR NIR, which the detectors do not cover), person names,
  postal addresses, and health and financial topics, alone and mixed in one
  prompt. Hard negatives: dates, order, invoice and customer numbers
  (`YYYYMMDD-NNNN`, `YYMMDD-NNNN`, 11-digit numbers), tracking numbers, EAN-13,
  org and VAT numbers, firmware versions, build timestamps, UUIDs, ISBNs,
  `@handles`.
- **`dataset.optin.v1.jsonl` / `v2`:** names outside the detector's lists,
  inflected names, titles, sign-offs, surname-first forms, PO boxes, streets
  without a street word; hard negatives such as companies and clubs named
  like people, streets without a number, platform and gate numbers, and
  health or money words that are about no one.
- **`dataset.checksum.v1.jsonl`:** per Nordic locale, 12 valid personal
  identity numbers in local sentences, 12 with a broken checksum (one check
  digit or character changed: Luhn for SE, mod-11 for NO, mod-31 for FI; for
  DK an impossible date, or an unhyphenated number failing mod-11), 6 valid
  IBANs and 6 with one BBAN digit changed (a single-digit change always breaks
  mod-97). DK also has 4 hyphenated CPRs with a valid date that fail mod-11:
  they are labelled positive, because CPR numbers issued since 2007 need not
  pass mod-11.

Record fields: `id`, `locale`, `lang`, `kind` (`positive`, `negative`,
`hard_negative`), `text`, `labels` (sorted categories present). The checksum
set adds `check`: `valid`, `valid_no_mod11`, or which check is broken
(`luhn`, `mod11`, `mod31`, `date`, `mod97`).

Labels are per example and per category (is the category present), not
spans, because the detectors report presence.

## Collection and synthetic-data guarantee

**No example contains real personal data.** Nothing was collected from people,
logs, prompts or public records.

- Names: common first and last names combined at random, never paired with a
  real attribute.
- Emails: RFC 2606 reserved domains only (`example.com`, `*.example`, ...).
- Phones: regulator fiction ranges where one exists (SE 070-17406xx, UK
  07700 900xxx, FR 06 39 98) and random digits elsewhere.
- National IDs, IBANs, card numbers: random digits with a computed checksum,
  so a detector cannot tell them from real ones; any match with a real
  person's number is by chance, and the text never links it to anyone.
- IPs: documentation ranges (RFC 5737, RFC 3849).
- Addresses: real street-name shapes with random house numbers, never linked
  to a person who lives there.

`test_pii_benchmark.py` checks the email domains and IP ranges;
`test_pii_benchmark_report.py` checks that the checksum set holds no emails or
phone numbers.

## Labelling

The generated sets are labelled by construction (each placeholder carries its
category). The hand-written sets were labelled by their author when written.
`financial_data` is labelled on IBANs and on bank-account or tax-ID topics;
`health_data` on an individual's medical information.

## Versioning and maintenance

- Every dataset is committed. `generate.py` rebuilds all four
  deterministically; `generate.py --check` (run by `test_pii_benchmark.py`)
  fails if a committed file would change.
- Never edit a released file in place. To change examples, add a new version
  (`dataset.<name>.v2.jsonl`) and keep the old one, so earlier numbers stay
  reproducible. `report.md` lists each file's sha256.
- Held-out sets stay held out: do not tune rules on `dataset.optin.v2.jsonl`.
  Once a set has been used for tuning, say so in `README.md` and add a fresh
  held-out set.
- `report.py` writes `report.md` and `report.json`; `test_pii_benchmark_report.py`
  fails if they are stale, so a detector change shows up in the diff.

## Limitations

- **Synthetic and template-based:** real prompts are longer, messier and
  mix languages. Recall on real traffic will be lower, especially for names
  and for phone numbers without a `+` or trunk 0.
- **Author bias:** the same people wrote the rules and the hand-written sets.
  `README.md` explains what that means for the opt-in numbers.
- **Small per-locale support** (2 to 18 examples per category and locale):
  locale numbers are indicative; only the Nordic `national_id` keys are gated
  per locale.
- **Presence, not spans:** a detector that finds the right category for the
  wrong substring still counts as correct. Pseudonymisation (span-level) is
  tested separately.

## Thresholds and sign-off

The recall gates in `thresholds.json` are the measured recall rounded down to
two decimals, so any drop fails CI. **They are a proposal and still need
security sign-off (#35).** Security has to decide, per category: the minimum
recall (and whether to gate precision), whether the opt-in categories may
ever be used for blocking, and which locales need their own gate. When they
agree, update `thresholds.json` (including its `status`) and the test that
checks the status.
