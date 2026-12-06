"""Optional phone contact, normalized using the explicitly selected country."""

import json
import re
from pathlib import Path

import phonenumbers

# English country labels generated with Intl.DisplayNames; calling codes come
# from this application's installed libphonenumber metadata. No network lookup.
PHONE_COUNTRIES = json.loads((Path(__file__).parent / "data/phone-countries.json").read_text())


def normalized_phone(value, region=None):
    raw = str(value or "").strip()
    if not raw:
        return None
    country = str(region or "").strip().upper() or None
    if country is not None and country not in phonenumbers.SUPPORTED_REGIONS:
        raise ValueError("invalid_phone")
    # A selector supplies the country for national numbers. Legacy submissions
    # without it must still include an explicit international prefix.
    if len(raw) > 40 or not re.fullmatch(r"\+?[0-9 ()\.\-]{5,39}", raw):
        raise ValueError("invalid_phone")
    if not country and not raw.startswith("+"):
        raise ValueError("invalid_phone")
    if country and raw.startswith("00"):
        raw = "+" + raw[2:]
    try:
        number = phonenumbers.parse(raw, country)
    except phonenumbers.NumberParseException:
        raise ValueError("invalid_phone") from None
    if number.extension or not phonenumbers.is_valid_number(number):
        raise ValueError("invalid_phone")
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
