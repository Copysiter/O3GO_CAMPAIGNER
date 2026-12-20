"""Regional rules must not weaken validation or change already valid numbers."""
import phonenumbers
import pytest

from services.phone import normalize
from services.phone.rules import NormalizationRule


def test_valid_number_bypasses_rules(monkeypatch):
    def unexpected_rule(number):
        pytest.fail("Rules must not run on valid numbers")

    monkeypatch.setattr(normalize, "NORMALIZATION_RULES", (
        NormalizationRule("unexpected", 55, "BR", unexpected_rule),
    ))
    original = phonenumbers.parse("+551171234567")
    assert normalize.normalize_number(original) is original


def test_rules_for_other_calling_codes_are_not_called(monkeypatch):
    def unexpected_rule(number):
        pytest.fail("Rules must not run on another country's number")

    monkeypatch.setattr(normalize, "NORMALIZATION_RULES", (
        NormalizationRule("unexpected", 1, "US", unexpected_rule),
    ))
    with pytest.raises(ValueError):
        normalize.normalize_number(phonenumbers.parse("+551181234567"))


@pytest.mark.parametrize("candidate, region, number_types", [
    ("+5510981234567", "BR", ()),  # Invalid DDD.
    ("+79991234567", "RU", ()),  # A rule cannot switch the calling code.
    ("+5511981234567", "US", ()),  # Must match the declared region.
    ("+551123456789", "BR", (phonenumbers.PhoneNumberType.MOBILE,)),
])
def test_rule_candidates_are_validated(monkeypatch, candidate, region, number_types):
    monkeypatch.setattr(normalize, "NORMALIZATION_RULES", (
        NormalizationRule(
            "invalid_candidate", 55, region,
            lambda number: phonenumbers.parse(candidate), number_types,
        ),
    ))
    original = phonenumbers.parse("+551181234567")
    with pytest.raises(ValueError):
        normalize.normalize_number(original)
    assert original.national_number == 1181234567


def test_failed_rules_do_not_mutate_original_or_feed_later_rules(monkeypatch):
    def failed_rule(number):
        number.national_number = 1081234567
        return number

    def successful_rule(number):
        assert number.national_number == 1181234567
        number.national_number = 11981234567
        return number

    monkeypatch.setattr(normalize, "NORMALIZATION_RULES", (
        NormalizationRule("not_applicable", 55, "BR", lambda number: None),
        NormalizationRule("failed", 55, "BR", failed_rule),
        NormalizationRule("successful", 55, "BR", successful_rule),
    ))
    original = phonenumbers.parse("+551181234567")
    result = normalize.normalize_number(original)
    assert result.national_number == 11981234567
    assert original.national_number == 1181234567
