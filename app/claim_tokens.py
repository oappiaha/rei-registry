"""Carry a physical card through email sign-in, including another browser.

The signed alias only selects the next page. The underlying MagicLink remains
single-use and must prove the checkout email; claiming still requires a POST.
"""

import re

from itsdangerous import BadSignature, URLSafeTimedSerializer


def serializer(settings):
    return URLSafeTimedSerializer(
        settings.app_secret.get_secret_value(), salt="rei-claim-continuation-v1"
    )


def issue(settings, token_hash, chip):
    return "c1." + serializer(settings).dumps({"h": token_hash, "c": chip})


def resolve(settings, token):
    if not re.fullmatch(r"c1\.[A-Za-z0-9_.-]{1,500}", token):
        return None
    try:
        value = serializer(settings).loads(token[3:], max_age=7 * 86400)
        if not isinstance(value, dict) or set(value) != {"h", "c"}:
            return None
        if not re.fullmatch(r"[0-9a-f]{64}", value["h"]):
            return None
        if not re.fullmatch(r"[a-z2-7]{10}", value["c"]):
            return None
        return value
    except (BadSignature, ValueError, TypeError):
        return None
