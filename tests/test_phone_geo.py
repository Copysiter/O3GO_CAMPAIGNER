import pytest

from services.phone.geo import normalize_phone


@pytest.mark.parametrize("raw, expected, country", [
    ("+7 999 123-45-67", "79991234567", "RU"),
    ("79991234567", "79991234567", "RU"),
    ("+7 (701) 123-45-67", "77011234567", "KZ"),
    ("919876543210", "919876543210", "IN"),
    ("+80012345678", "80012345678", None),
])
def test_normalizes_international_and_distinguishes_shared_country_code(raw, expected, country):
    assert normalize_phone(raw) == {"dst_addr": expected, "geo": country}


def test_national_format_requires_an_explicit_country():
    with pytest.raises(ValueError):
        normalize_phone("89991234567")
    assert normalize_phone("89991234567", "RU") == {"dst_addr": "79991234567", "geo": "RU"}


@pytest.mark.parametrize("raw", ["", "79", "garbage", "79991234567;Иван", "+1 800 FLOWERS"])
def test_rejects_invalid_and_non_phone_content(raw):
    with pytest.raises(ValueError):
        normalize_phone(raw)


@pytest.mark.parametrize("raw, region, expected", [
    ("551161234567", None, "5511961234567"),
    ("551181234567", None, "5511981234567"),
    ("551191234567", None, "5511991234567"),
    ("+55 (11) 8123-4567", None, "5511981234567"),
    ("(11) 8123-4567", "BR", "5511981234567"),
    ("+55 11 8123-4567", "RU", "5511981234567"),
])
def test_migrates_legacy_brazil_mobile_numbers(raw, region, expected):
    result = normalize_phone(raw, region)
    assert result == {"dst_addr": expected, "geo": "BR"}
    assert normalize_phone(result["dst_addr"]) == result


@pytest.mark.parametrize("raw", [
    "5511981234567",  # Current mobile number.
    "551171234567",  # Mobile radio services retain eight subscriber digits.
    "551123456789",  # Landline numbers must not receive the mobile prefix.
])
def test_keeps_valid_brazil_numbers_unchanged(raw):
    assert normalize_phone(raw) == {"dst_addr": raw, "geo": "BR"}


@pytest.mark.parametrize("raw", [
    "551081234567",  # Unassigned DDD, even after adding the ninth digit.
    "555281234567",  # DDD 52 is not assigned.
    "55118123456",  # Too few subscriber digits.
    "5511881234567",  # Already eleven national digits, but invalid prefix.
    "551101234567",  # Subscriber prefix 0 is not a legacy mobile prefix.
    "551111234567",  # Subscriber prefix 1 is not a legacy mobile prefix.
    "561181234567",  # A matching length must not trigger the rule for Chile.
    "7999123456",  # Invalid numbers from another region remain errors.
])
def test_does_not_repair_numbers_outside_brazil_legacy_mobile_rule(raw):
    with pytest.raises(ValueError, match="правилам телефонной нумерации"):
        normalize_phone(raw)
