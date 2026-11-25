"""Explicit numbering-plan migrations; adding a region only requires a new rule."""
from copy import copy
from dataclasses import dataclass
from typing import Callable, Optional

import phonenumbers
from phonenumbers import PhoneNumber, PhoneNumberType


@dataclass(frozen=True)
class NormalizationRule:
    """Propose a candidate; the dispatcher validates its country and number type."""

    name: str
    country_code: int
    region: str
    apply: Callable[[PhoneNumber], Optional[PhoneNumber]]
    number_types: tuple[int, ...] = ()


def brazil_mobile_ninth_digit(number: PhoneNumber) -> Optional[PhoneNumber]:
    """Migrate a legacy mobile's eight subscriber digits to nine after its DDD.

    Valid landlines and mobile radio services (subscriber prefix 7) must stay
    unchanged. See libphonenumber's BR metadata:
    https://github.com/google/libphonenumber/blob/master/resources/PhoneNumberMetadata.xml
    """
    national = phonenumbers.national_significant_number(number)
    if number.country_code != 55 or len(national) != 10 or national[2] not in "689":
        return None
    candidate = copy(number)
    candidate.national_number = int(national[:2] + "9" + national[2:])
    return candidate


# Rules run in order against the original number, never against another rule's
# output. Keep country/type constraints here so every rule gets the same checks.
NORMALIZATION_RULES = (
    NormalizationRule(
        name="br_mobile_ninth_digit",
        country_code=55,
        region="BR",
        apply=brazil_mobile_ninth_digit,
        number_types=(PhoneNumberType.MOBILE,),
    ),
)
