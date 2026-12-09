"""detected_pii_extended (#351): the gateway's opt-in extended PII detector
reports {category: count}. The collector accepts and validates it (so it is
not counted as an ignored field) without storing it; anything but short
category names and positive counts drops the field."""

import pytest
from collector import loss_accounting
from collector.ingest import REPORTED_FIELDS, IngestEvent


def _ev(**kw):
    return IngestEvent(vendor="openai", model="gpt-4o-mini", **kw)


def test_category_counts_are_accepted():
    ev = _ev(detected_pii_extended={"person_name": 2, "postal_address": 1, "email": 1})
    assert ev.detected_pii_extended == {"person_name": 2, "postal_address": 1, "email": 1}
    assert _ev().detected_pii_extended is None


@pytest.mark.parametrize(
    "value",
    [
        {},
        ["person_name"],
        "person_name",
        {"person_name": 0},
        {"person_name": -1},
        {"person_name": True},
        {"person_name": "1"},
        {"Anna Schmidt": 1},
        {"person_name": 1, "matched text here": 1},
        {f"c{i}": 1 for i in range(65)},
    ],
)
def test_anything_else_drops_the_field(value):
    assert _ev(detected_pii_extended=value).detected_pii_extended is None


def test_known_field_and_invalid_values_reported():
    raw = [
        {"vendor": "openai", "detected_pii_extended": {"person_name": 1}},
        {"vendor": "openai", "detected_pii_extended": {"Anna Schmidt": 1}},
    ]
    assert loss_accounting.ignored_fields(raw, set(IngestEvent.model_fields)) == {}
    parsed = [IngestEvent(**e) for e in raw]
    assert loss_accounting.invalid_fields(raw, parsed, REPORTED_FIELDS) == {
        "detected_pii_extended:invalid": 1
    }
