"""Signed aliases of existing invitation links, never new consent or account identities."""

import re

from itsdangerous import BadSignature, URLSafeTimedSerializer


def serializer(settings):
    return URLSafeTimedSerializer(
        settings.app_secret.get_secret_value(), salt="rei-invitation-reminder-v1"
    )


def issue(settings, link):
    return "r1." + serializer(settings).dumps({"h": link.token_hash, "e": str(link.event_id)})


def resolve(settings, token):
    if not re.fullmatch(r"r1\.[A-Za-z0-9_.-]{1,500}", token):
        return None
    try:
        value = serializer(settings).loads(token[3:], max_age=7 * 86400)
        if not isinstance(value, dict) or set(value) != {"h", "e"}:
            return None
        if not re.fullmatch(r"[0-9a-f]{64}", value["h"]):
            return None
        from uuid import UUID

        UUID(value["e"])
        return value
    except (BadSignature, ValueError, TypeError):
        return None
