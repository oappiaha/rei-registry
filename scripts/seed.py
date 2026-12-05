"""Add one synthetic local fixture. Never overwrite an existing record."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.models import Colorway, Event, EventColorway, Style, Vessel

CHIP = "abcdef2345"


def sample_night_start():
    """Always a future night, so synthetic fixtures never age into a closed event."""
    day = datetime.now(UTC) + timedelta(days=30)
    return datetime(day.year, day.month, day.day, 23, tzinfo=UTC)


def seed(session: Session):
    session.execute(text("SELECT pg_advisory_xact_lock(72634901)"))
    if session.scalar(select(Event).where(Event.slug == "sample-night-01")) is None:
        session.add(
            Event(
                slug="sample-night-01",
                name="The Garden · Night 01",
                city="Brooklyn",
                starts_at=sample_night_start(),
            )
        )
        session.flush()
    existing = session.scalar(select(Vessel).where(Vessel.chip_id == CHIP))
    if existing:
        if existing.colorway.slug != "sample-haru-orange" or existing.edition != 7:
            raise RuntimeError("Fixture chip conflicts with an existing record")
        catalog(session, existing.colorway_id)
        return existing
    style = session.scalar(select(Style).where(Style.slug == "sample-haru"))
    if style is None:
        style = Style(slug="sample-haru", name="Haru")
        session.add(style)
        session.flush()
    color = session.scalar(select(Colorway).where(Colorway.slug == "sample-haru-orange"))
    if color is None:
        color = Colorway(
            style_id=style.id,
            slug="sample-haru-orange",
            name="orange",
            hex="#d4793a",
            price_cents=0,
            photo_path="/static/orange.png",
        )
        session.add(color)
        session.flush()
    elif color.style_id != style.id:
        raise RuntimeError("Fixture colorway conflicts with an existing style")
    unit = Vessel(
        colorway_id=color.id, chip_id=CHIP, edition=7, season="Sample season", birthplace="New York"
    )
    session.add(unit)
    session.flush()
    catalog(session, color.id)
    return unit


def catalog(session, colorway_id):
    event = session.scalar(select(Event).where(Event.slug == "sample-night-01"))
    if session.get(EventColorway, (event.id, colorway_id)) is None:
        session.add(EventColorway(event_id=event.id, colorway_id=colorway_id))
        session.flush()


def main():
    settings = Settings()
    if settings.app_env == "production":
        raise SystemExit("Synthetic fixtures are disabled in production")
    engine = make_engine(settings)
    try:
        with Session(engine) as session, session.begin():
            seed(session)
        print(f"Synthetic rei ready: {settings.chip_url(CHIP)}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
