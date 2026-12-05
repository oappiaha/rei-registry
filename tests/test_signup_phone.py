import pytest
from sqlalchemy import func, select
from test_identity import confirm, csrf, identity, last_token  # noqa: F401

from app.identity import now
from app.models import RSVP, Consent, MagicLink, MailJob, Person
from app.phones import normalized_phone
from app.privacy import erase


@pytest.mark.parametrize(
    "raw,canonical",
    [
        ("", None),
        ("  ", None),
        ("+1 (202) 555-0123", "+12025550123"),
        ("+44 20 8366 1177", "+442083661177"),
        ("+33 1 42 34 56 78", "+33142345678"),
        ("+233 24 123 4567", "+233241234567"),
        ("+81 3 1234 5678", "+81312345678"),
        ("+61 2 9374 4000", "+61293744000"),
    ],
)
def test_international_normalization(raw, canonical):
    assert normalized_phone(raw) == canonical


@pytest.mark.parametrize(
    "raw",
    [
        "2025550123",  # ambiguous country
        "+12001230101",  # possible length but invalid exchange
        "+4420",
        "+999123456789",
        "+1 202 555 0123 ext 4",
        "+1-800-FLOWERS",
        "https://example.com/+442083661177",
        "+44\n2083661177",
        "+" + "1" * 50,
    ],
)
def test_invalid_phone_rejected(raw):
    with pytest.raises(ValueError, match="invalid_phone"):
        normalized_phone(raw)


def join(client, *, phone=None, checked=False, email="phone@example.com", name="Phone guest"):
    values = {"csrf": csrf(client, "/join"), "email": email, "name": name}
    if phone is not None:
        values["phone"] = phone
    if checked:
        values["room_emails"] = "yes"
    return client.post("/join", data=values)


@pytest.mark.parametrize("checked", [False, True])
def test_phone_waits_for_email_proof_and_does_not_change_consent(identity, checked):  # noqa: F811
    client, conn, settings, _, _ = identity
    assert join(client, phone="+44 20 8366 1177", checked=checked).status_code == 200
    assert conn.scalar(select(func.count(Person.id))) == 0
    assert conn.scalar(select(MagicLink.pending_phone)) == "+442083661177"
    token = last_token(conn, settings)
    assert client.get("/session").status_code == 200  # scanner cannot prove email
    assert conn.scalar(select(func.count(Person.id))) == 0
    result = confirm(client, token)
    assert result.status_code == 303 and result.headers["location"] == "/you"
    row = conn.execute(select(Person.phone, Person.room_emails, Person.email_proven_at)).one()
    assert row.phone == "+442083661177" and row.room_emails is checked
    assert row.email_proven_at is not None
    assert conn.scalar(select(MagicLink.pending_phone)) is None
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    assert conn.scalars(select(Consent.purpose)).all() == ["future_room_emails"]
    assert confirm(client, token).status_code == 400
    assert conn.scalar(select(Person.phone)) == "+442083661177"


@pytest.mark.parametrize("phone", [None, "", "   "])
def test_phone_is_optional(identity, phone):  # noqa: F811
    client, conn, settings, _, _ = identity
    assert join(client, phone=phone).status_code == 200
    assert confirm(client, last_token(conn, settings)).status_code == 303
    assert conn.scalar(select(Person.phone)) is None


def test_invalid_phone_keeps_form_and_creates_no_link_or_mail(identity):  # noqa: F811
    client, conn, _, _, _ = identity
    result = join(client, phone="020 8366 1177", name="Guest <script>alert(1)</script>")
    assert result.status_code == 422
    assert 'name="phone"' in result.text and 'aria-invalid="true"' in result.text
    assert 'value="020 8366 1177"' in result.text
    assert 'value="phone@example.com"' in result.text
    assert "<script>alert(1)</script>" not in result.text
    assert "Enter a valid phone number with its country code" in result.text
    for model in (Person, MagicLink, MailJob, Consent):
        assert conn.scalar(select(func.count()).select_from(model)) == 0
    # Correcting the field, with consent still unchecked, succeeds.
    assert join(client, phone="+33 1 42 34 56 78").status_code == 200


def test_signup_cannot_replace_existing_phone_or_name(identity):  # noqa: F811
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        db.add(
            Person(
                email="phone@example.com",
                name="Original",
                phone="+12025550123",
                city="Paris",
                source="signup",
                email_proven_at=now(),
            )
        )
    assert join(client, phone="+44 20 8366 1177").status_code == 200
    assert conn.scalar(select(Person.phone)) == "+12025550123"
    assert confirm(client, last_token(conn, settings)).status_code == 303
    assert conn.execute(select(Person.phone, Person.name, Person.city)).one() == (
        "+12025550123",
        "Original",
        "Paris",
    )
    assert conn.scalar(select(MagicLink.pending_phone)) is None


def test_erasure_removes_profile_and_pending_phone(identity):  # noqa: F811
    client, conn, settings, _, factory = identity
    assert join(client, phone="+44 20 8366 1177").status_code == 200
    assert confirm(client, last_token(conn, settings)).status_code == 303
    assert join(client, phone="+33 1 42 34 56 78").status_code == 200
    pending = last_token(conn, settings)
    with factory() as db, db.begin():
        result = erase(db, settings, "phone@example.com", "phone-test", "phone-erasure")
    assert result["mode"] == "deleted"
    assert conn.scalar(select(func.count(Person.id))) == 0
    assert conn.scalar(select(func.count(MagicLink.token_hash))) == 0
    assert confirm(client, pending).status_code == 400


def test_phone_does_not_bypass_csrf(identity):  # noqa: F811
    client, conn, _, _, _ = identity
    result = client.post(
        "/join", data={"email": "phone@example.com", "name": "Test", "phone": "+442083661177"}
    )
    assert result.status_code == 403
    assert conn.scalar(select(func.count(MagicLink.token_hash))) == 0
