"""Import reviewed, local Journal packets without overwriting existing editorial work.

Dry run: python -m scripts.import_journal content/journal/director-diaries.json
Apply: add --apply --publish. No network access, marketing or commerce side effects.
"""

import argparse
import hashlib
import io
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.editorial import SLUG_RE, checked_image, video_source
from app.identity import now
from app.models import EditorialEntry


def load_packet(path):
    path = Path(path).resolve()
    entries = json.loads(path.read_text())["entries"]
    prepared = []
    for item in entries:
        if not SLUG_RE.fullmatch(item["slug"]) or not 1 <= len(item["title"]) <= 160:
            raise ValueError("Invalid Journal title or slug")
        video_source(item["video_url"])
        date = datetime.fromisoformat(item["published_at"])
        if date.tzinfo is None or len(item["body"]) > 20000:
            raise ValueError("Invalid Journal date or text")
        photo = (path.parent / item["cover"]["file"]).resolve()
        if not photo.is_relative_to(path.parent):
            raise ValueError("Journal photo must be inside the packet directory")
        raw = photo.read_bytes()
        if hashlib.sha256(raw).hexdigest() != item["cover"]["sha256"]:
            raise ValueError("Journal photo checksum mismatch")
        image = checked_image(SimpleNamespace(file=io.BytesIO(raw)))
        prepared.append((item, date, image))
    if len({i[0]["slug"] for i in prepared}) != len(prepared):
        raise ValueError("Duplicate Journal slug")
    return prepared


def import_packet(db, media, packet, *, apply=False, publish=False):
    results = []
    for item, date, image in packet:
        row = db.scalar(select(EditorialEntry).where(EditorialEntry.slug == item["slug"]))
        if row:
            if row.kind != "world" or (row.details or {}).get("source_id") != item["source_id"]:
                raise ValueError("Journal slug already belongs to another entry")
            results.append({"slug": item["slug"], "action": "preserved"})
            continue
        results.append({"slug": item["slug"], "action": "create"})
        if not apply:
            continue
        folder = Path(media)
        folder.mkdir(parents=True, exist_ok=True)
        filename = hashlib.sha256(image).hexdigest()[:32] + ".webp"
        target = folder / filename
        if not target.exists():
            with target.open("xb") as handle:
                handle.write(image)
            target.chmod(0o640)
        elif target.read_bytes() != image:
            raise ValueError("Journal photo content mismatch")
        db.add(
            EditorialEntry(
                kind="world",
                slug=item["slug"],
                title=item["title"],
                body=item["body"],
                summary="",
                season="",
                channel="",
                video_url=item["video_url"],
                cover_file=filename,
                cover_alt=item["cover"]["alt"],
                gallery_files=[],
                details={
                    "world_role": "story",
                    "journal_only": True,
                    "source_id": item["source_id"],
                    "source_url": item["source_url"],
                    "author": item["author"],
                    "story_date": date.date().isoformat(),
                },
                status="published" if publish else "draft",
                version=1,
                published_at=date if publish else None,
                updated_at=now(),
                updated_by="reviewed-journal-import",
            )
        )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packet", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    packet = load_packet(args.packet)
    settings = Settings()
    with Session(make_engine(settings)) as db, db.begin():
        result = import_packet(
            db, settings.content_media_dir, packet, apply=args.apply, publish=args.publish
        )
    print(json.dumps({"apply": args.apply, "publish": args.publish, "entries": result}))


if __name__ == "__main__":
    main()
