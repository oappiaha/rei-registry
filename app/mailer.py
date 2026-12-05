"""Durable encrypted mail payloads; delivery never runs inside a web request."""

import base64
import hashlib
import html
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import MailJob


def cipher(settings):
    key = hashlib.sha256(("mail-v1:" + settings.app_secret.get_secret_value()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


PURPOSES = (
    "login",
    "invitation",
    "signup",
    "purchase",
    "online",
    "packing",
    "reminder_24h",
    "reminder_event_day",
)
FOOTER = "One use. Expires in 7 days. If this wasn't you, ignore this email."


def _plain(value, limit=100):
    """Bound catalog text for plaintext mail: printable characters only, no line breaks."""
    if not isinstance(value, str):
        raise TypeError("mail context text")
    text = " ".join(value.split())
    if not text or len(text) > limit or not text.isprintable():
        raise ValueError("mail context text")
    return text


def _order(context):
    order_id = context.get("order_id")
    if type(order_id) is not int or order_id <= 0:
        raise ValueError("mail context order")
    return str(order_id)


def _rei(context, required):
    rei = context.get("rei")
    if rei is None and not required:
        return None
    if not isinstance(rei, dict) or set(rei) != {"style", "colorway", "edition"}:
        raise ValueError("mail context rei")
    if type(rei["edition"]) is not int or rei["edition"] <= 0:
        raise ValueError("mail context rei")
    return f"{_plain(rei['style'])} · {_plain(rei['colorway'])} · № {rei['edition']:03d}"


def _reis(context):
    """Bounded list of distinct units for one grouped packing mail (1..100)."""
    reis = context.get("reis")
    if not isinstance(reis, list) or not 1 <= len(reis) <= 100:
        raise ValueError("mail context reis")
    rendered = [_rei({"rei": rei}, required=True) for rei in reis]
    if len(set(rendered)) != len(rendered):
        raise ValueError("mail context reis")
    return rendered


def compose(purpose, context):
    """Purpose-specific plaintext. Only bound local facts; links are added by queue_mail.

    Returns (subject, intro) where intro is one paragraph (single newlines inside). The
    sign-in link always forms the second paragraph so existing parsers keep working.
    """
    context = context or {}
    if purpose not in PURPOSES:
        raise ValueError("unknown mail purpose")
    if not isinstance(context, dict):
        raise TypeError("mail context")
    if purpose in ("reminder_24h", "reminder_event_day"):
        if set(context) != {"event", "when"}:
            raise ValueError("reminder context keys")
        event, when = _plain(context["event"]), _plain(context["when"])
        if purpose == "reminder_event_day":
            return (
                "The Garden Is Today · rei by Rei",
                f"Your invitation to {event} is still waiting.\n{when}. Confirm your invitation below.",
            )
        return (
            "Your Invitation Is Waiting · rei by Rei",
            f"One more step to {event}.\n{when}. Confirm your invitation below.",
        )
    if purpose in ("login", "invitation", "signup"):
        if context:
            raise ValueError("identity mail takes no context")
        return {
            "login": ("Sign In · rei by Rei", "Welcome back. Sign in to the world of Rei."),
            "invitation": (
                "Confirm Your Invitation · rei by Rei",
                "Confirm your invitation to The Garden.",
            ),
            "signup": (
                "Confirm Your Email · rei by Rei",
                "Confirm your email to enter the world of Rei.",
            ),
        }[purpose]
    allowed = {"purchase": {"order_id", "rei"}, "online": {"order_id", "items", "pickup"}}.get(
        purpose, {"order_id", "rei", "reis"}
    )
    if set(context) - allowed:
        raise ValueError("mail context keys")
    order = _order(context)
    if purpose == "purchase":
        rei = _rei(context, required=False)
        lines = [
            "Thank you. Your paid Rei is waiting in your rei account to claim.",
            "Order reference: " + order + ".",
        ]
        if rei:
            lines.append("Your Rei: " + rei + ".")
        lines.append(
            "Open the link below, confirm, then choose claim on You. "
            "The final purchase check happens when you claim."
        )
        return "your Rei is waiting", "\n".join(lines)
    if purpose == "online":
        items = context.get("items")
        if type(items) is not int or items <= 0:
            raise ValueError("mail context items")
        if context.get("pickup") is True:
            return "your Rei is ready to claim", "\n".join(
                [
                    "Thank you. Your payment is confirmed.",
                    "Order reference: " + order + ". Items: " + str(items) + ".",
                    "Open the link below to sign in, then tap the card on your bag to claim it.",
                    "Your order is also saved in You.",
                ]
            )
        return "your Rei order was received", "\n".join(
            [
                "Thank you. Your order was received and is awaiting assignment.",
                "Order reference: " + order + ". Items: " + str(items) + ".",
                "Your Rei has not been assigned yet. We will email you again when it is.",
                "Open the link below, confirm, then see your order on You.",
            ]
        )
    if "reis" in context:
        # One grouped assignment for a packing batch; a single unit keeps the original copy.
        if "rei" in context:
            raise ValueError("mail context rei")
        reis = _reis(context)
        if len(reis) == 1:
            return compose(purpose, {"order_id": context["order_id"], "rei": context["reis"][0]})
        return "your Rei's have been assigned", "\n".join(
            [
                f"{len(reis)} Rei's have been assigned to your order.",
                "Order reference: " + order + ".",
                *("Your Rei: " + rei + "." for rei in reis),
                (
                    "Open the link below, confirm, then claim them on You when you are ready, "
                    "together or one at a time. The final purchase check happens when you claim."
                ),
            ]
        )
    rei = _rei(context, required=True)
    return "your Rei has been assigned", "\n".join(
        [
            "Your Rei has been assigned to your order.",
            "Order reference: " + order + ".",
            "Your Rei: " + rei + ".",
            (
                "Open the link below, confirm, then choose claim on You when you are ready. "
                "The final purchase check happens when you claim."
            ),
        ]
    )


CTA = "Confirm your email"
INK = "#0a0a0a"
GREY = "#666666"


def render_html(subject, intro, link, base_url, *, cta=CTA, footer=FOOTER):
    """Branded HTML twin of the plaintext body: logo, the same sentences, one button.

    Every interpolated value is escaped. The link is the same fragment-token URL as the text
    part, so opening it only shows the confirm page; nothing is used until the person submits.
    Inline styles and tables only, so ordinary mail clients render it without remote CSS.
    """
    esc = html.escape
    href = esc(link, quote=True)
    logo = esc(f"{base_url}/static/rei-logo-email.png", quote=True)
    serif = "Georgia,'Times New Roman',serif"
    body = "".join(
        f'<p style="margin:0 0 14px;font:16px/1.6 {serif};color:{INK}">{esc(line)}</p>'
        for line in intro.split("\n")
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light">'
        f"<title>{esc(subject)}</title></head>"
        f'<body style="margin:0;padding:0;background:#ffffff;color:{INK}">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background:#ffffff"><tr><td align="center" style="padding:40px 16px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="max-width:480px;border:1px solid {INK};background:#ffffff">'
        '<tr><td align="center" style="padding:36px 32px 8px">'
        f'<img src="{logo}" width="64" height="60" alt="rei by Rei" '
        'style="display:block;width:64px;height:auto;border:0;margin:0 auto">'
        f'<p style="margin:14px 0 0;font:20px/1.2 {serif};letter-spacing:.02em;color:{INK}">'
        "rei by Rei</p></td></tr>"
        f'<tr><td align="center" style="padding:24px 32px 6px;text-align:center">{body}</td></tr>'
        '<tr><td align="center" style="padding:6px 32px 8px">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
        f'<td align="center" bgcolor="{INK}" style="background:{INK}">'
        f'<a href="{href}" style="display:inline-block;padding:15px 30px;'
        "font:13px/1.2 'Helvetica Neue',Arial,sans-serif;letter-spacing:.16em;"
        f'text-transform:uppercase;color:#ffffff;text-decoration:none;background:{INK}">'
        f"{esc(cta)}</a></td></tr></table></td></tr>"
        '<tr><td align="center" style="padding:18px 32px 30px;text-align:center">'
        f'<p style="margin:0 0 6px;font:13px/1.5 {serif};color:{GREY}">'
        "If the button does not work, open this link:</p>"
        f'<p style="margin:0 0 18px;font:13px/1.5 {serif};word-break:break-all">'
        f'<a href="{href}" style="color:{INK}">{esc(link)}</a></p>'
        f'<p style="margin:0;padding-top:14px;border-top:1px solid #e6e6e6;'
        f'font:12px/1.5 {serif};color:{GREY}">{esc(footer)}</p>'
        "</td></tr></table></td></tr></table></body></html>"
    )


def queue_mail(
    db, settings, email, token, *, purpose="login", context=None, confirm_room_emails=False
):
    """Durable encrypted job. An invalid purpose/context raises before anything is queued, so
    the caller's transaction fails instead of sending the wrong message."""
    if purpose == "online" and settings.shopify_pooled_checkout:
        context = {**(context or {}), "pickup": True}
    subject, intro = compose(purpose, context)
    if confirm_room_emails:
        if purpose not in {"invitation", "signup", "reminder_24h", "reminder_event_day"}:
            raise ValueError("Only signup mail can confirm email preferences")
        intro += " You also chose future-room emails; confirming verifies that choice."
    link = f"{settings.base_url}/session#token={token}"
    footer = (
        "One use. Confirm before the event opens. If this wasn't you, ignore this email."
        if purpose.startswith("reminder_")
        else FOOTER
    )
    payload = {
        "from": settings.email_from,
        "to": [email],
        "subject": subject,
        "text": intro + "\n\n" + link + "\n\n" + footer,
        "html": render_html(
            subject,
            intro,
            link,
            settings.base_url,
            cta={
                "login": "Sign in",
                "invitation": "Confirm your invitation",
                "online": "Open your order" if settings.shopify_pooled_checkout else CTA,
                "reminder_24h": "Accept invitation",
                "reminder_event_day": "Accept invitation",
            }.get(purpose, CTA),
            footer=footer,
        ),
    }
    job = MailJob(
        created_at=datetime.now(UTC),
        payload=cipher(settings).encrypt(json.dumps(payload).encode()).decode(),
    )
    db.add(job)
    return job


class DeliveryFailure(Exception):
    def __init__(self, code, retryable=True):
        self.code = code
        self.retryable = retryable


def deliver(settings, job_id, payload, client=None):
    if settings.mail_backend == "local":
        root = Path(settings.local_mail_dir)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = root / f"{job_id}.json"
        if not target.exists():
            temp = root / f"{job_id}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as file:
                json.dump(payload, file)
            os.replace(temp, target)
        return f"local:{job_id}"
    with httpx.Client(timeout=10) if client is None else client as transport:
        try:
            response = transport.post(
                "https://api.resend.com/emails",
                json=payload,
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}",
                    "Idempotency-Key": f"rei-mail/{job_id}",
                },
            )
        except httpx.TransportError:
            raise DeliveryFailure("transport") from None
    if response.status_code not in (200, 201):
        raise DeliveryFailure(
            f"http_{response.status_code}",
            response.status_code in (408, 409, 429) or response.status_code >= 500,
        )
    try:
        result = response.json()["id"]
        if not isinstance(result, str) or len(result) > 200:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise DeliveryFailure("invalid_response") from None
    return result


def dispatch_one(engine, settings, sender=deliver):
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        # Lock stays held during bounded delivery I/O. SKIP LOCKED permits
        # concurrent workers without sending the same row concurrently.
        job = db.scalar(
            select(MailJob)
            .where(
                MailJob.status == "pending",
                MailJob.next_attempt_at <= now,
                or_(MailJob.error_code.is_(None), ~MailJob.error_code.startswith("reminder:")),
            )
            .order_by(MailJob.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if not job:
            return False
        if job.created_at < now - timedelta(hours=23):
            job.status, job.payload, job.error_code = "failed", None, "expired"
            return True
        job.first_attempt_at = job.first_attempt_at or now
        job.attempts += 1
        try:
            payload = json.loads(cipher(settings).decrypt((job.payload or "").encode()))
            if not isinstance(payload, dict):
                raise TypeError("payload shape")
            provider_id = sender(settings, job.id, payload)
        except (DeliveryFailure, InvalidToken, OSError, ValueError, TypeError) as exc:
            if isinstance(exc, DeliveryFailure):
                code, retryable = exc.code, exc.retryable
            elif isinstance(exc, (ValueError, TypeError)):
                # Decrypted bytes are not a JSON object; a retry cannot change that.
                code, retryable = "payload_unreadable", False
            else:
                code, retryable = "local_delivery_error", True
            job.error_code = code
            if not retryable or job.attempts >= 8:
                job.status, job.payload = "failed", None
            else:
                job.next_attempt_at = now + timedelta(seconds=min(3600, 30 * 2**job.attempts))
        else:
            job.status, job.sent_at, job.provider_id = "sent", now, provider_id
            job.payload, job.error_code = None, None
        return True
