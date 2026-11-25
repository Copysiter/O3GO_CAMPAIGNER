"""Apply registered regional rules only when a parsed phone number is invalid."""
from copy import copy

import phonenumbers
from phonenumbers import PhoneNumber

from .rules import NORMALIZATION_RULES


def normalize_number(number: PhoneNumber) -> PhoneNumber:
    """Return the original valid number or the first valid regional candidate.

    Each rule receives an independent copy of the original invalid number.
    Failed candidates are never chained, and a rule cannot change its country.
    """
    if phonenumbers.is_valid_number(number):
        return number

    for rule in NORMALIZATION_RULES:
        if number.country_code != rule.country_code:
            continue
        candidate = rule.apply(copy(number))
        if candidate is None or candidate.country_code != number.country_code:
            continue
        if not phonenumbers.is_valid_number_for_region(candidate, rule.region):
            continue
        if rule.number_types and phonenumbers.number_type(candidate) not in rule.number_types:
            continue
        return candidate

    raise ValueError("Номер не соответствует правилам телефонной нумерации")
