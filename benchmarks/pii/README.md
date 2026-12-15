# Nordic/EU PII benchmark (#35)

A labelled benchmark and recall gate for the pattern PII detector in
`packages/sdk/prompt_shields/pii.py` (+ `national_ids.py`) and its gateway port,
`gateway/src/middlewares/router/pii.ts`. The gateway uses the port to escalate sensitivity.

| file | what |
|---|---|
| `DATASHEET.md` | What the datasets contain, how they were made (synthetic only), versioning rules and limitations. |
| `generate.py` | Deterministic generator (seed 35; seed 3501 for the checksum set). `--check` fails if any dataset is stale. |
| `dataset.v1.jsonl` | 716 synthetic examples: 11 locales (se, no, dk, fi, de, fr, nl, es, it, pl, gb), 503 positive, 33 neutral, 209 hard negatives. |
| `dataset.optin.v1.jsonl` | 141 hand-written examples for the opt-in categories (#351): 102 positive, 39 hard negatives, the same 11 locales. Held out when written; its name and address misses were used to tune the rules since. |
| `dataset.optin.v2.jsonl` | 198 hand-written held-out examples for `person_name` and `postal_address` only: 143 positive, 55 hard negatives, 18 per locale. Written and frozen before the name and address rules were changed, never tuned on. |
| `dataset.checksum.v1.jsonl` | 148 generated examples for se, no, dk and fi: valid personal identity numbers and IBANs (positive) next to the same shapes with a broken checksum or impossible date (hard negative). Scores `national_id` and `iban` only. |
| `report.py` | Writes `report.md` and `report.json`: precision, recall and F1 per category for the default and the opt-in detector on every dataset, plus every recall gate with its margin. `--check` fails if they are stale; `--gate` exits 1 on a gate failure, `--gate --warn-only` only prints it. |
| `report.md`, `report.json` | The committed report. Regenerate with `PYTHONPATH=packages/sdk python benchmarks/pii/report.py`. |
| `score.py` | Scorer for the SDK detector: per-category precision/recall/F1 plus recall by locale. `--gate` applies the thresholds, `--misses CAT` lists the misses and false positives. `--extended` scores the opt-in detector, `--holdout` scores it on the first held-out set, `--holdout2` on the second, `--checksum` scores the checksum set. |
| `thresholds.json` | The recall gate: per category, or `category@locale`. The `opt_in` section gates the opt-in detector, the `checksum` section both detectors on the checksum set. `status` says whether security has signed the values off (not yet). |
| `gen_extended_vectors.py` | Writes `schemas/pii-extended/vectors.v1.json` from the SDK's opt-in detector: its word lists, hand-written cases, and its output on both datasets. `--check` fails if the file is stale. |

The gate runs in CI through the existing test jobs:
`packages/sdk/tests/test_pii_benchmark.py` covers the SDK,
`packages/sdk/tests/test_pii_benchmark_report.py` covers the checksum set for
both SDK detectors and fails if the committed report is stale,
`packages/sdk/tests/test_pii_extended.py` covers the opt-in detector,
`gateway/src/middlewares/router/piiBenchmark.test.ts` covers the gateway
(including the checksum set, for both gateway detectors), and
`gateway/src/middlewares/router/piiExtended.test.ts` covers the gateway port of
the opt-in detector (set `PS_PII_BENCH_REPORT=1` to print their reports). The
shared vectors are checked by `packages/sdk/tests/test_pii_extended_vectors.py`
and by `piiExtended.test.ts`.

**Thresholds need security sign-off (#35).** Every gate value is the
measured recall rounded down, so a drop fails CI, but the values are a
proposal, not an agreed bar. See "Thresholds and sign-off" in `DATASHEET.md`
for what security has to decide.

## Synthetic data only

No example contains real personal data:

- Names are common first and last names, combined at random.
- Emails use RFC 2606 reserved domains only.
- Phones use regulator fiction ranges where one exists (SE 070-17406xx, UK 07700 900xxx, FR 06 39 98) and random digits elsewhere.
- National IDs (SE personnummer and samordningsnummer, NO fødselsnummer, D-numbers and Tenor numbers, DK CPR, FI HETU, NL BSN, PL PESEL, ES DNI, FR NIR), IBANs (11 countries, compact and in groups of four) and card numbers are random but pass their checksums.
- IPs come from the documentation ranges (RFC 5737 and RFC 3849).

A test checks the email domains and the IP ranges.

Hard negatives are values that look like PII: dates, order, invoice and customer numbers (`YYYYMMDD-NNNN`, `YYMMDD-NNNN`, 11-digit numbers), tracking numbers, EAN-13 codes, org and VAT numbers, firmware versions, build timestamps, UUIDs, ISBNs and `@handles`.

## Scoring

The detectors report which categories are present, never spans, so scoring
works the same way. For each example and each category:

- TP: the category is labelled and detected.
- FP: the category is detected but not labelled.
- FN: the category is labelled but missed.

`financial_data` is labelled on examples that contain IBANs and on bank-account
or tax-ID topics. `health_data` is labelled on an individual's medical
information. `person_name` and `postal_address` are labelled, but the default
detectors never report them: only the opt-in SDK detector does (see below).

## Results (SDK and gateway, identical on every example)

| category | support | TP | FP | FN | precision | recall | F1 | gate |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| credit_card | 44 | 44 | 3 | 0 | 0.936 | 1.000 | 0.967 | 1.00 |
| email | 99 | 99 | 0 | 0 | 1.000 | 1.000 | 1.000 | 1.00 |
| financial_data | 104 | 27 | 0 | 77 | 1.000 | 0.260 | 0.412 | 0.25 |
| health_data | 22 | 2 | 0 | 20 | 1.000 | 0.091 | 0.167 | 0.09 |
| iban | 82 | 82 | 0 | 0 | 1.000 | 1.000 | 1.000 | 1.00 |
| ip_address | 44 | 38 | 14 | 6 | 0.731 | 0.864 | 0.792 | 0.86 |
| national_id | 68 | 60 | 13 | 8 | 0.822 | 0.882 | 0.851 | 0.88 (1.00 for each of se/no/dk/fi) |
| phone | 132 | 109 | 155 | 23 | 0.413 | 0.826 | 0.551 | 0.82 |
| person_name | 104 | 0 | 0 | 104 | - | 0.000 | - | not detected (opt-in only) |
| postal_address | 22 | 0 | 0 | 22 | - | 0.000 | - | not detected (opt-in only) |

Each gate value is the measured recall, rounded down to 2 decimals. The values
are a proposal and still need sign-off from security.

### Before the fixes in this change (same dataset)

| category | precision | recall |
|---|---:|---:|
| credit_card | 0.376 | 1.000 |
| iban | 0.780 | 0.476 |
| phone | 0.190 | 0.462 |

The other categories did not change. The fixes, made in both the SDK and the gateway:

- **IBAN:** grouped (`SE45 5000 0000 …`) as well as compact form, with a mod-97 check. An IBAN that passes the checksum is masked before the other patterns run, so its digits never also count as a card or phone number. Only the checksum-valid part is masked, so a card number written right after an IBAN is still found. A spaced IBAN used to be reported as `credit_card` only.
- **Credit card:** Luhn check. When a 13-19 digit match fails it, the search retries from the match's next digit group, so a card number after an unrelated number (`Ref 12 4111 1111 1111 1111`) is still found.
- **Phone:** grouped international (`+46 70 174 06 12`) and trunk-0 national (`070-174 06 12`, `06 39 98 22 48`, `(07700) 900 290`) formats. The US-shaped pattern no longer matches inside longer digit runs (letters next to it are still allowed, as in `555-123-4567x89`).
- **Email (SDK):** the regex is anchored like the gateway's (#245). The unanchored one was quadratic: about 0.5 s on 20 KB, and seconds on 100 KB.

## Opt-in detector: names, addresses, multilingual vocabulary (#351)

`prompt_shields.pii_extended.detect_pii_categories_extended` (SDK; rule-based
part ported to the gateway as `detectPiiCategoriesExtended`) returns
what the default detector returns, plus `person_name` and `postal_address`, and
matches `health_data` and `financial_data` with multilingual keyword lists
(and counts a checksum-valid IBAN as `financial_data`). It is opt-in: nothing
calls it, and the default detector, `find_pii_spans`, telemetry, the router,
the pseudonymiser and the gateway's default detector are unchanged. **These categories are
for detection and telemetry only. They must not be used for blocking until
security signs off their thresholds (#35).**

The default backend is rule-based (pure Python, no dependencies, linear time):
a common given name followed by a capitalised surname, a title ("Frau Weber",
"M. Dubois") or a cue ("my name is", "jag heter", "Namn:") for names; a street
with a house number in each locale's forms, or a UK postcode, for addresses.
`ner="spacy"` adds a spaCy model's `PER` entities (`prompt-shields[ner]` extra
plus a model, `xx_ent_wiki_sm` by default).

`dataset.v1.jsonl` was used to build the rules, so its numbers are optimistic:
its names are drawn from short lists of common names, and the rules' given-name
list includes them. `dataset.optin.v1.jsonl` is a separate hand-written set
with other names (some outside the given-name list, some inflected), streets
and sentences, plus hard negatives (capitalised non-names, streets without a
number, "diagnostics", "Rezept", "prescrizione"). The rules were not changed
after it was first scored, until the recall work below, which used its
`person_name` and `postal_address` misses. For those two categories it is now
a tuning set, and `dataset.optin.v2.jsonl` is the held-out set.

### Name and address recall (#351 follow-up)

`dataset.optin.v2.jsonl` was written before the name and address rules
changed, scored once, and frozen (its sha256 was recorded before any rule
change). The rules were then tuned on the misses of `dataset.optin.v1.jsonl`
and on general knowledge of each language, and scored on v2 once more at the
end, without changes after that. It has 9 people and 6 addresses per locale,
including names outside any list, inflected names, lowercase and abbreviated
titles, sign-offs, surname-first forms, PO boxes and streets without a street
word; and 5 hard negatives per locale (companies, sports clubs, products,
streets without a number, platform and gate numbers). Only `person_name` and
`postal_address` are labelled there.

**Caveat:** the same author wrote v2 and the rules, and knew which kinds of
phrasing v2 contains when choosing which rule families to add. Freezing the
set before the change keeps the measurement from being fitted example by
example, but not from that bias, so the v2 numbers are an upper bound. Expect
lower recall on real prompts, mostly for names with no title, cue or sign-off
whose given name is not in the list.

What changed, in the SDK and the gateway port alike:

- **Names:** about 1,100 given names (from about 300), covering the common
  names of the 11 languages, plus common Polish inflected forms ("Piotra",
  "Annę"); lowercase and inflected titles ("mevrouw Visser", "fru Berg",
  "Herrn Schulz", "pana Nowaka", "dott. Russo"); e-mail sign-offs followed by
  a given name or two capitalised words ("Med vänlig hälsning\nKarin",
  "Kind regards, Quentin Blake"; the English ones need a comma or line break,
  so "with regards to Microsoft Teams" is not a name); more cues ("mitt navn
  er", "il mio nome è", "mam na imię") and form labels ("Kontaktperson:",
  "Ansprechpartner:", "Vorname:"). A given name and surname next to a street
  word are not a name ("Karl Johans gate", "avenue Victor Hugo"). "Team",
  "Support", "Service", "Station" and a few similar words never count as a
  surname. "Claude" is left out of the given names: "Claude Code" is common
  in prompts.
- **Addresses:** more street words (Swedish "-stigen", "-backen", "-torget";
  Danish "-plads"; Finnish "-kaari", "-ranta"; German "-damm", "-ufer",
  "-str."; Dutch "-steeg", "-dreef"), separate street words ("Södra vägen 7"),
  hyphenated streets ("Kaiser-Wilhelm-Straße 3"), more Romance and Polish
  forms ("Via dei Mille 8", "Rambla", "Plac"), more English street types
  ("Park", "Rise", "Green"); any capitalised street with a number followed by
  a postcode and a capitalised town ("Strøget 2, 5000 Odense C", "Am Markt 5,
  28195 Bremen", "Box 1234, 103 95 Stockholm"); and PO boxes ("PO Box 123",
  "Postfach 10 12 34", "Postbus 1234").

Before and after, rule-based (`ner=None`):

| set | category | recall before | precision before | recall after | precision after |
|---|---|---:|---:|---:|---:|
| v2 held-out (support 99 / 66) | person_name | 0.283 | 1.000 | **0.990** | **0.990** |
| v2 held-out | postal_address | 0.758 | 1.000 | **1.000** | **1.000** |
| v1 held-out, now tuning (48 / 22) | person_name | 0.688 | 0.971 | 1.000 | 1.000 |
| v1 held-out, now tuning | postal_address | 0.818 | 1.000 | 1.000 | 1.000 |
| dataset.v1 (104 / 22) | person_name | 1.000 | 1.000 | 1.000 | 1.000 |
| dataset.v1 | postal_address | 1.000 | 1.000 | 1.000 | 1.000 |

`health_data` and `financial_data` did not change on any set. v2 recall by
locale, before → after (9 names and 6 addresses per locale):

| category | de | dk | es | fi | fr | gb | it | nl | no | pl | se |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| person_name | 0.33 → 1.00 | 0.33 → 1.00 | 0.56 → 1.00 | 0.33 → 1.00 | 0.22 → 1.00 | 0.33 → 0.89 | 0.11 → 1.00 | 0.11 → 1.00 | 0.33 → 1.00 | 0.11 → 1.00 | 0.33 → 1.00 |
| postal_address | 0.33 → 1.00 | 1.00 → 1.00 | 0.67 → 1.00 | 0.83 → 1.00 | 0.83 → 1.00 | 1.00 → 1.00 | 0.67 → 1.00 | 0.83 → 1.00 | 0.67 → 1.00 | 0.83 → 1.00 | 0.67 → 1.00 |

What v2 still gets wrong: "Mr O'Brien" (the apostrophe splits the surname
into "O" and "Brien") and one false positive, "Albert Heijn" (a supermarket
named after its founder). The gates are the measured values rounded down:
`min_recall_holdout_v2` is 0.98 for names and 1.00 for addresses, and
`min_recall_holdout` for names and addresses is raised to 1.00. Both test
suites also require precision of at least 0.95 for names and addresses on
every set.

### Rule-based (`ner=None`), gated in CI

| category | v1 recall (support) | v1 precision | held-out v1 recall (support) | held-out v1 precision | held-out v2 recall (support) | held-out v2 precision | gate v1 / held-out v1 / v2 |
|---|---:|---:|---:|---:|---:|---:|---:|
| person_name | 1.000 (104) | 1.000 | 1.000 (48) | 1.000 | 0.990 (99) | 0.990 | 1.00 / 1.00 / 0.98 |
| postal_address | 1.000 (22) | 1.000 | 1.000 (22) | 1.000 | 1.000 (66) | 1.000 | 1.00 / 1.00 / 1.00 |
| health_data | 0.955 (22) | 1.000 | 0.864 (22) | 0.950 | - | - | 0.95 / 0.86 / - |
| financial_data | 1.000 (104) | 1.000 | 0.955 (22) | 1.000 | - | - | 1.00 / 0.95 / - |

Held-out v1 recall by locale (support in brackets):

| category | de | dk | es | fi | fr | gb | it | nl | no | pl | se |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| financial_data | 1.000 (2) | 1.000 (2) | 1.000 (2) | 0.500 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) |
| health_data | 0.500 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 0.500 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 0.500 (2) | 1.000 (2) |
| person_name | 1.000 (5) | 1.000 (4) | 1.000 (4) | 1.000 (4) | 1.000 (4) | 1.000 (5) | 1.000 (4) | 1.000 (4) | 1.000 (4) | 1.000 (4) | 1.000 (6) |
| postal_address | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) | 1.000 (2) |

On v1 every locale is at 1.000 for the four categories, except `health_data@it` (0.500, 2 examples:
"La pressione era alta" has no keyword, because "pressione" alone is too
ambiguous). On v1 the default categories are unchanged, so the opt-in detector
also passes the default gate. Per-locale support is small (2 to 9 examples),
so locale numbers are indicative only and are not gated.

What held-out v1 still misses (health and financial; names and addresses
were tuned on it, see above):

- **Health:** "Allergie ... festgestellt", "zwolnieniu lekarskim" (inflected),
  "off sick"; one false positive ("Kør en diagnose på printeren").
- **Financial:** inflected Finnish "tilinumerosi".

### spaCy NER (`ner="spacy"`, `xx_ent_wiki_sm` 3.8.0), measured once, not gated

The extra is not installed in CI, so this backend is measured here and not gated.

| person_name | recall | precision |
|---|---:|---:|
| v1, rules + spaCy | 1.000 | 0.515 (98 FP) |
| v1, spaCy alone | 0.962 | 0.505 |
| held-out, rules + spaCy | 0.958 | 0.807 (11 FP) |
| held-out, spaCy alone | 0.917 | 0.800 |

The multilingual model finds names the rules miss, but it tags many
capitalised words in short prompts as people. That is too noisy for blocking,
and noisy for telemetry.

### Gateway port (rule-based)

`gateway/src/middlewares/router/piiExtended.ts` ports the rule-based detector
to TypeScript. The spaCy backend is not ported (no Node runtime). Nothing in
the gateway calls the port yet. It reports exactly what the SDK reports on
every example of both datasets and on the hand-written cases in
`schemas/pii-extended/vectors.v1.json`, and its word lists are checked against
the SDK's word for word, so its recall and precision are the SDK's (the table
above) and it runs the same `opt_in` gate.

### Latency (per prompt, one CPU, the 857 prompts of both datasets)

| detector | p50 | p95 | 1 MB input |
|---|---:|---:|---:|
| SDK default `detect_pii_categories` | 0.017 ms | 0.039 ms | 0.18 s |
| SDK opt-in, rules | 0.038 ms | 0.066 ms | 0.5 to 0.7 s |
| SDK opt-in, rules + spaCy | 1.5 ms | 2.4 ms | not measured |
| gateway default `detectPiiCategories` | 0.004 ms | 0.011 ms | 30 to 40 ms |
| gateway opt-in `detectPiiCategoriesExtended` | 0.008 ms | 0.024 ms | 120 to 145 ms |

Measured on a 4-CPU development container (Python 3, Node via jest), median of
a few runs; the 1 MB inputs are repeated prose, capitalised words, and given
names with hyphens. The issue allows a gateway detector only if its p95
overhead is under 10 ms; the port adds about 0.013 ms at p95 on benchmark
prompts. `piiExtended.test.ts` asserts p95 under 10 ms and a 500 KB input under
5 s, as loose guards against regressions.

The name and address recall work was measured against the previous rules
side by side, on the 1,055 prompts of all three sets, on a heavily loaded
machine (median of 15 interleaved rounds, so only the ratio is meaningful):

| detector | p50 before → after | p95 before → after |
|---|---:|---:|
| SDK opt-in, rules | 0.039 → 0.043 ms | 0.082 → 0.092 ms |
| gateway opt-in | 0.0082 → 0.0090 ms | 0.026 → 0.030 ms |

The gateway adds about 0.005 ms at p95, far under the 10 ms budget. On
synthetic 250 KB inputs (capitalised words, hyphen chains, numbers, titles)
the SDK stays within 0.8x to 1.6x of the previous rules and scales linearly;
on a 530 KB mixed input the gateway took 479 ms against 603 ms before.

## Checksum set (valid vs. invalid Nordic IDs and IBANs)

Both detectors, in the SDK and the gateway, on `dataset.checksum.v1.jsonl`:

| category | support | TP | FP | FN | precision | recall | gate |
|---|---:|---:|---:|---:|---:|---:|---:|
| national_id | 52 | 52 | 0 | 0 | 1.000 | 1.000 | 1.00 (and 1.00 for each of se/no/dk/fi) |
| iban | 24 | 24 | 0 | 0 | 1.000 | 1.000 | 1.00 |

Every broken checksum (48 IDs, 24 IBANs) is rejected and every valid one is
found, including DK CPRs that fail mod-11 in the hyphenated form. The tests
also assert no false positives on this set. This does not contradict the DK
gap below: random `YYMMDD-NNNN` numbers with a valid date are still flagged,
because the hyphenated CPR has no checksum to fail.

## Known gaps (not fixed here)

- **Health and financial data outside English (default detector):** the default detector is keyword-based and English-only, so recall is 0.09 for health and 0.26 for financial. The opt-in detector covers 11 languages (see above).
- **Phones without a `+` or trunk 0:** NO, DK, PL and ES numbers such as `41 15 51 25` or `569 605 158` are missed. They look the same as other grouped numbers, so catching them needs context words.
- **Phone precision:** the US-shaped pattern matches most 10- to 14-digit runs (national IDs, order numbers, timestamps).
- **EU national IDs:** NL BSN, PL PESEL, ES DNI and FR NIR are not detected (`national_id` recall for those locales is 0).
- **DK CPR false positives:** a hyphenated CPR only needs a valid date, so invoice numbers like `YYMMDD-NNNN` are flagged. SE, NO and FI IDs pass their checksum about 1 time in 10 by chance.
- **IP addresses:** IPv6 is not detected, and dotted firmware versions are flagged as IPv4.
- **Names and postal addresses:** only the opt-in detectors report them, with the gaps listed above. Names need a known given name, a title, a cue or a sign-off; a bare surname or an unknown given name is missed, and companies named after people ("Albert Heijn") are reported. The gateway has a port of the rule-based one; its only caller is the opt-in extended PII telemetry signal (#436).
