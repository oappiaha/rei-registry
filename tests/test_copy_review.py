"""Copy/UI review 2026-10-31: entry copy, one logo, branded confirmation mail, greeting, Garden guide."""

import json
import re
from html.parser import HTMLParser

from sqlalchemy import select, update
from test_identity import confirm, csrf, last_token, request_invite

from app.mailer import FOOTER, cipher, compose, queue_mail, render_html
from app.models import MailJob, Person

pytest_plugins = ["test_identity"]

GARDEN = "/garden/sample-night-01"
TOKEN = "A" * 43
LINK_RE = re.compile(r"^http://[^\s\"'<>]+/session#token=([A-Za-z0-9_-]{43})$")


class Links(HTMLParser):
    """Collects every href/src and the visible text so assertions run on parsed HTML."""

    def __init__(self):
        super().__init__()
        self.hrefs, self.srcs, self.text, self.tags = [], [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attrs = dict(attrs)
        if "href" in attrs:
            self.hrefs.append(attrs["href"])
        if "src" in attrs:
            self.srcs.append(attrs["src"])

    def handle_data(self, data):
        self.text.append(data)


def parsed(markup):
    parser = Links()
    parser.feed(markup)
    return parser


def latest_mail(conn, settings):
    payload = conn.execute(select(MailJob.payload).order_by(MailJob.created_at.desc())).scalar()
    return json.loads(cipher(settings).decrypt(payload.encode()))


# ---------- entry doors ----------


def test_invitation_copy_and_single_logo(identity):
    page = identity[0].get("/invite").text
    assert '<h1 class="q brand-title" id="entry-q">rei by Rei</h1>' in page
    assert "who are you before the paint" not in page
    assert "We’ll email a link to confirm your place." not in page
    assert ">accept invitation</button>" in page
    assert "Event updates are separate from future-room emails." not in page
    assert "<header" not in page and page.count('class="wreath"') == 1


def test_membership_welcome_links_to_separate_returning_signin(identity):
    page = identity[0].get("/login").text
    assert 'action="/join"' in page and 'name="name"' in page
    assert page.count('href="/login?signin=1"') == 1
    signin = identity[0].get("/login?signin=1").text
    assert 'action="/login"' in signin and 'name="name"' not in signin
    assert signin.count('href="/join"') == 1


def test_check_page_is_short_and_identical_for_known_and_unknown_addresses(identity):
    client, conn, settings, _, _ = identity
    sent = request_invite(client)
    assert sent.status_code == 200
    body = sent.text
    assert '<h1 class="q">check your inbox.</h1>' in body
    assert "Open your email to continue." not in body
    assert 'id="sent-to" hidden' in body  # filled in by this browser only, never by the server
    assert 'href="/invite?event=sample-night-01" data-retry>send the invitation again</a>' in body
    for gone in ("If this address can continue", "one use", "seven days", "on its way"):
        assert gone not in body
    assert "<header" not in body and body.count('class="wreath"') == 1
    assert confirm(client, last_token(conn, settings)).status_code == 303

    def login(email):
        client.cookies.clear()
        response = client.post("/login", data={"csrf": csrf(client, "/login"), "email": email})
        assert response.status_code == 200
        return re.sub(r'name="csrf" value="[^"]+"', "", response.text)

    known, unknown = login("amara@example.com"), login("nobody-here@example.com")
    assert known == unknown and "Open your email to continue." not in known


# ---------- confirmation mail ----------


def test_confirmation_mail_html_matches_text_link_and_keeps_parsers_working(identity):
    client, conn, settings, _, _ = identity
    assert request_invite(client).status_code == 200
    mail = latest_mail(conn, settings)
    intro, link, footer = mail["text"].split("\n\n")
    assert footer == FOOTER and LINK_RE.match(link)
    assert set(mail) == {"from", "to", "subject", "text", "html"}
    html = parsed(mail["html"])
    # Button and fallback both carry exactly the text link; the token stays in the fragment.
    assert html.hrefs == [link, link]
    assert html.srcs == [f"{settings.base_url}/static/rei-logo-email.png"]
    visible = " ".join(" ".join(html.text).split())
    assert "Confirm your invitation" in visible
    assert intro in visible and "rei by Rei" in visible and FOOTER in visible
    assert "script" not in html.tags and "style" not in html.tags
    # The confirm page still needs an explicit POST: opening the link uses nothing.
    assert client.get(link.split("#")[0].removeprefix(settings.base_url)).status_code == 200
    assert conn.scalar(select(MailJob.id)) is not None


def test_mail_html_escapes_catalog_text_and_link():
    hostile = {"style": '<script>alert("x")</script>', "colorway": "a&b \"q\" 'r'", "edition": 7}
    subject, intro = compose("packing", {"order_id": 3, "rei": hostile})
    markup = render_html(
        subject, intro, 'http://x.test/session#token=a"><img src=y>', "http://x.test"
    )
    assert "<script>" not in markup and "&lt;script&gt;" in markup
    assert "a&amp;b &quot;q&quot; &#x27;r&#x27;" in markup
    html = parsed(markup)
    assert html.hrefs == ['http://x.test/session#token=a"><img src=y>'] * 2
    assert html.srcs == ["http://x.test/static/rei-logo-email.png"]
    assert html.tags.count("img") == 1
    assert subject == "your Rei has been assigned"


def test_queue_mail_html_for_every_purpose_uses_the_same_link(identity):
    _, conn, settings, _, factory = identity
    unit = {"style": "Haru", "colorway": "orange", "edition": 7}
    contexts = [
        ("login", None),
        ("invitation", None),
        ("signup", None),
        ("purchase", {"order_id": 5, "rei": unit}),
        ("online", {"order_id": 7, "items": 2}),
        ("packing", {"order_id": 8, "reis": [unit, {**unit, "edition": 8}]}),
    ]
    with factory() as db, db.begin():
        for purpose, context in contexts:
            queue_mail(db, settings, "k@example.com", TOKEN, purpose=purpose, context=context)
    rows = conn.execute(select(MailJob.payload).order_by(MailJob.created_at)).scalars().all()
    for row in rows[-len(contexts) :]:
        mail = json.loads(cipher(settings).decrypt(row.encode()))
        link = mail["text"].split("\n\n")[1]
        assert link == f"{settings.base_url}/session#token={TOKEN}"
        assert parsed(mail["html"]).hrefs == [link, link]
        assert mail["text"].count("http") == 1


# ---------- signed in ----------


def test_you_greets_by_name_escaped_with_fallback(identity):
    client, conn, settings, _, factory = identity
    request_invite(client, name="<b>Ama</b> & co")
    assert confirm(client, last_token(conn, settings)).status_code == 303
    page = client.get("/you").text
    assert (
        '<h1 class="t">hi, <span class="you-name">&lt;b&gt;Ama&lt;/b&gt; &amp; co</span>.</h1>'
        in page
    )
    assert "<b>Ama</b>" not in page
    for placeholder in ("your rei", "   "):
        with factory() as db, db.begin():
            db.execute(update(Person).values(name=placeholder))
        assert '<h1 class="t">hi.</h1>' in client.get("/you").text


def test_garden_has_no_banner_quiet_links_and_an_optional_guide(identity):
    client, conn, settings, _, _ = identity
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    page = client.get(GARDEN).text
    assert "you're in" not in page and "you&#39;re in" not in page
    assert "tap a star" not in page and "member-card" not in page
    assert 'class="garden-intro" data-member' in page
    assert 'href="/invitation/sample-night-01">invitation</a>' in page
    assert 'href="/calendar/sample-night-01.ics">add to calendar</a>' in page
    # Guide: closed native dialog (never open without JavaScript), three steps, replay hidden.
    assert '<dialog class="guide" id="garden-guide"' in page and "<dialog open" not in page
    assert page.count("data-guide-step") == 3
    for word in (">Explore<", ">Pull<", ">Your Rei's<", ">skip<", ">next<", ">done<"):
        assert word in page
    assert "data-guide-open hidden>how it works</button>" in page
    for claim in ("checkout", "atlas is", "buy"):
        guide = page[page.index("<dialog") : page.index("</dialog>")]
        assert claim not in guide.lower()


def test_record_pull_labels(identity, monkeypatch):
    monkeypatch.setattr("app.main.Session", identity[4])
    client, conn, settings, _, _ = identity
    record = "/v/sample-haru-orange"
    assert 'href="/login">sign in to pull</a>' in client.get(record).text
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    page = client.get(record).text
    assert "&nbsp;</span>pull</button>" in page and "mark what pulls you</button>" not in page
    client.post(
        GARDEN + "/pulls/sample-haru-orange",
        data={"csrf": csrf(client, "/login"), "selected": "yes"},
    )
    # Saved: the button inverts to black and reads "pulled · remove" (Garden motion spec).
    assert "✦</span>&nbsp;</span>pulled · remove</button>" in client.get(record).text


def test_invitation_and_returning_login_have_distinct_mail(identity):
    client, conn, settings, _, _ = identity
    assert request_invite(client).status_code == 200
    invite = latest_mail(conn, settings)
    assert invite["subject"] == "Confirm Your Invitation · rei by Rei"
    assert "Confirm your invitation to The Garden." in invite["text"]
    assert "Confirm your invitation" in invite["html"]
    assert confirm(client, last_token(conn, settings)).status_code == 303
    client.cookies.clear()
    assert (
        client.post(
            "/login", data={"csrf": csrf(client, "/login"), "email": "amara@example.com"}
        ).status_code
        == 200
    )
    login = latest_mail(conn, settings)
    assert login["subject"] == "Sign In · rei by Rei"
    assert "Welcome back. Sign in to the world of Rei." in login["text"]
    assert ">Sign in</a>" in login["html"]
    assert "Confirm your invitation" not in login["html"]
    token = last_token(conn, settings)
    assert client.get("/session").status_code == 200
    assert confirm(client, token).status_code == 303
    assert confirm(client, token).status_code != 303
