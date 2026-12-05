"""Live identity proof against the isolated local database; no tokens printed."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.identity import now
from app.mailer import DeliveryFailure, cipher, dispatch_one
from app.models import RSVP, Consent, LoginSession, MagicLink, MailJob, Person

settings = Settings(
    database_url="postgresql+psycopg://rei_registry@127.0.0.1:55432/rei_registry_identity",
    base_url="http://127.0.0.1:8767",
    chip_url_base="http://127.0.0.1:8767",
    mail_backend="local",
    local_mail_dir=".local/identity-mail",
)
engine = make_engine(settings)
base = settings.base_url


def csrf(client, path):
    result = client.get(path)
    return re.search(r'name="csrf" value="([^"]+)"', result.text)[1]


email = json.loads(Path(".local/identity-browser-fixture.json").read_text())["email"]
with Session(engine) as db:
    person = db.scalar(select(Person).where(Person.email == email))
    assert person and person.name == "Amara" and not person.room_emails
    assert db.scalar(select(func.count(RSVP.id)).where(RSVP.person_id == person.id)) == 1
    assert db.scalar(select(func.count(Consent.id)).where(Consent.person_id == person.id)) == 2
    assert (
        db.scalar(
            select(func.count(LoginSession.token_hash)).where(LoginSession.person_id == person.id)
        )
        == 2
    )
    assert (
        db.scalar(
            select(func.count(MagicLink.token_hash)).where(
                MagicLink.email == email, MagicLink.used_at.is_(None)
            )
        )
        == 0
    )
print(
    "PASS: browser actions read back as one person/RSVP, consent grant+withdrawal, consumed links and server sessions"
)

with httpx.Client(base_url=base) as client:
    assert client.get("/readyz").json()["schema"] == "0002"
    assert client.post("/invite", data={"email": "bad"}).status_code == 403
    response = client.post("/login", data={"csrf": csrf(client, "/login"), "email": email})
    assert response.status_code == 200
with Session(engine) as db:
    jobs = db.scalars(
        select(MailJob).where(MailJob.status == "pending").order_by(MailJob.created_at.desc())
    ).all()
    selected = None
    for job in jobs:
        payload = json.loads(cipher(settings).decrypt(job.payload.encode()))
        if payload["to"] == [email]:
            selected = job.id
            token = payload["text"].split("#token=")[1].split()[0]
            break
    assert selected


def fail(*args):
    raise DeliveryFailure("simulated_transient")


assert dispatch_one(engine, settings, sender=fail)
with Session(engine) as db, db.begin():
    job = db.get(MailJob, selected)
    assert job.attempts == 1 and job.status == "pending" and job.payload
    job.next_attempt_at = now() - timedelta(seconds=1)
assert dispatch_one(engine, settings)
with Session(engine) as db:
    job = db.get(MailJob, selected)
    assert job.attempts == 2 and job.status == "sent" and job.payload is None
print(
    "PASS: explicit worker failure persisted retry; second delivery accepted and encrypted payload purged"
)


def redeem(_):
    with httpx.Client(base_url=base) as client:
        result = client.post("/session", data={"csrf": csrf(client, "/session"), "token": token})
        return result.status_code


with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(redeem, range(2)))
assert sorted(results) == [303, 400]
print("PASS: simultaneous link redemption gives exactly one successful session and one rejection")
with httpx.Client(base_url=base) as client:
    assert "№ 007" in client.get("/abcdef2345").text
    assert client.get("/r/abcdef2345").headers["location"] == base + "/abcdef2345"
    assert client.get("/healthz").status_code == 200
print("PASS: permanent rei and compatibility URL preserved on candidate")
engine.dispose()
