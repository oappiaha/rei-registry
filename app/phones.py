"""Optional international contact numbers; collecting one never grants SMS consent."""

import re

import phonenumbers


def normalized_phone(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    # Require an explicit country code; never guess a country from email, city or IP.
    # Keep ordinary phone punctuation, but reject extensions, vanity names and URLs.
    if len(raw) > 40 or not re.fullmatch(r"\+[0-9 ()\.\-]{5,39}", raw):
        raise ValueError("invalid_phone")
    try:
        number = phonenumbers.parse(raw, None)
    except phonenumbers.NumberParseException:
        raise ValueError("invalid_phone") from None
    if number.extension or not phonenumbers.is_valid_number(number):
        raise ValueError("invalid_phone")
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
