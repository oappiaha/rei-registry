"""Typed presentation data for The World and Rei TV. No commerce or mail side effects."""

import hashlib
import json
import re
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.editorial_channels import channel_catalog
from app.editorial_media import media_view
from app.editorial_video import video_source
from app.identity import now
from app.models import EditorialEntry

TEXT_LIMITS = {
    "world_role": 10,
    "series": 120,
    "place": 160,
    "story_date": 10,
    "date_label": 80,
    "quote": 500,
    "tape_label": 120,
    "doorway_channel": 40,
    "featured_films": 1600,
    "teletext_bumps": 2000,
    **{f"teletext_{p}": 3000 for p in (100, 400, 500, 600, 888)},
}


def defaults():
    return {
        **{key: "" for key in TEXT_LIMITS},
        "world_role": "story",
        "doorway_channel": "vignettes",
        "gallery_meta": [],
        "journal_only": False,
    }


def metadata(data, previous=None, *, channel_keys=None):
    result = {**defaults(), **(previous or {})}
    errors = {}
    if "journal_only" in data:
        value = data["journal_only"]
        if value not in (True, False, "0", "1", "true", "false", "on"):
            errors["journal_only"] = "Choose whether this story belongs only in Journal."
        else:
            result["journal_only"] = value in (True, "1", "true", "on")
    for field, limit in TEXT_LIMITS.items():
        value = (
            str(data.get(field, result[field])).replace("\r\n", "\n").replace("\r", "\n").strip()
        )
        if len(value) > limit or any(ord(c) < 32 and c not in "\n\r\t" for c in value):
            errors[field] = f"Keep {field.replace('_', ' ')} within {limit} characters."
        result[field] = value
    if result["world_role"] not in {"story", "season"}:
        errors["world_role"] = "Choose a story or the current season."
    if channel_keys is not None and result["doorway_channel"] not in channel_keys:
        errors["doorway_channel"] = "Choose a channel for the TV doorway."
    if result["story_date"]:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", result["story_date"]):
                raise ValueError
            date.fromisoformat(result["story_date"])
        except ValueError:
            errors["story_date"] = "Choose a valid date."
    ids = [s.strip() for s in result["featured_films"].split(",") if s.strip()]
    if len(ids) > 12 or any(
        not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", s) or len(s) > 120 for s in ids
    ):
        errors["featured_films"] = "Choose up to 12 film web addresses, separated by commas."
    result["featured_films"] = ",".join(dict.fromkeys(ids))
    if "gallery_meta" in data:
        try:
            items = json.loads(str(data["gallery_meta"]))
            if not isinstance(items, list) or len(items) > 8:
                raise ValueError
            clean = []
            for item in items:
                if not isinstance(item, dict):
                    raise TypeError
                alt, caption = item.get("alt", ""), item.get("caption", "")
                if (
                    not isinstance(alt, str)
                    or not isinstance(caption, str)
                    or max(len(alt), len(caption)) > 250
                ):
                    raise ValueError
                aspect = item.get("aspect", "4/5")
                if (
                    aspect not in {"4/5", "3/4", "1/1", "16/9", "3/2"}
                    or type(item.get("showQuote", False)) is not bool
                ):
                    raise ValueError
                clean.append(
                    {
                        "alt": alt,
                        "caption": caption,
                        "aspect": aspect,
                        "showQuote": item.get("showQuote", False),
                    }
                )
            result["gallery_meta"] = clean
        except (ValueError, TypeError):
            errors["gallery_meta"] = "Check photo captions and proportions."
    return result, errors


def photos(row):
    meta = (row.details or {}).get("gallery_meta", [])
    return [
        {
            "src": "/media/editorial/" + f,
            "alt": (meta[i].get("alt") if i < len(meta) else "") or f"{row.title} · photo {i + 1}",
            "caption": meta[i].get("caption", "") if i < len(meta) else "",
            "aspect": meta[i].get("aspect", "4/5") if i < len(meta) else "4/5",
            "showQuote": meta[i].get("showQuote", False) if i < len(meta) else False,
        }
        for i, f in enumerate(row.gallery_files)
    ]


def content_for(db, preview=None, *, drafts=False, series=None, journal=False):
    rows = list(
        db.scalars(
            select(EditorialEntry)
            .options(selectinload(EditorialEntry.media))
            .where(True if drafts else EditorialEntry.status == "published")
            .order_by(
                EditorialEntry.sort_order, EditorialEntry.published_at.desc(), EditorialEntry.id
            )
        )
    )
    if preview:
        additional = [preview]
        series = (preview.details or {}).get("series")
        if preview.kind == "tv" and series:
            additional = list(
                db.scalars(
                    select(EditorialEntry).where(
                        EditorialEntry.kind == "tv",
                        EditorialEntry.channel == preview.channel,
                        EditorialEntry.details["series"].astext == series,
                    )
                )
            )
        added = {r.id for r in additional}
        rows = [r for r in rows if r.id not in added] + additional
        rows.sort(key=lambda r: (r.sort_order, str(r.id)))
    if series:
        rows = [r for r in rows if r.kind != "tv" or (r.details or {}).get("series") == series]
    films, tapes = [], []
    for r in rows:
        if r.kind != "tv":
            continue
        answers = [(c.media, c.label) for c in r.clips if c.included and c.media.status == "ready"]
        if not r.clips and r.media and r.media.status == "ready":
            answers = [(r.media, "")]
        if not answers:
            continue
        ids = []
        for index, (asset, participant) in enumerate(answers):
            media = media_view(asset)
            # First answer preserves existing /tv?film=<entry slug> and World links.
            fid = r.slug if index == 0 else r.slug + "--" + str(asset.id)
            ids.append(fid)
            films.append(
                {
                    "id": fid,
                    "title": r.title,
                    "channel": r.channel,
                    "duration": media["duration"],
                    "src": media["src"],
                    "poster": "/media/editorial/" + r.cover_file
                    if r.cover_file
                    else media["poster"],
                    "tapeLabel": (r.details or {}).get("tape_label") or r.title,
                    "summary": r.summary,
                    "tapeId": r.slug,
                    "participant": participant,
                }
            )
        tapes.append(
            {
                "id": r.slug,
                "title": r.title,
                "series": (r.details or {}).get("series", ""),
                "channel": r.channel,
                "filmIds": ids,
                "duration": sum(a.duration for a, _ in answers),
                "poster": films[-len(answers)]["poster"],
                "tapeLabel": (r.details or {}).get("tape_label") or r.title,
            }
        )
    film_ids = {f["id"] for f in films}
    channels = [
        {
            "id": c["key"],
            "number": c["number"],
            "name": c["label"],
            "tagline": c["tagline"],
            "color": c["color"],
            "films": [f["id"] for f in films if f["channel"] == c["key"]],
        }
        for c in channel_catalog(db)
    ]
    seasons = [
        r for r in rows if r.kind == "world" and (r.details or {}).get("world_role") == "season"
    ]
    season_row = preview if preview in seasons else (seasons[0] if seasons else None)
    season = None
    teletext = {"pages": {}, "bumps": []}
    if season_row:
        r, meta = season_row, season_row.details or {}
        season = {
            "id": r.slug,
            "kicker": r.season,
            "title": r.title,
            "intro": r.body or r.summary,
            "hero": {
                "src": "/media/editorial/" + r.cover_file if r.cover_file else "",
                "alt": r.cover_alt,
                "focus": "50% 50%",
            },
            "campaign": photos(r)[:3],
            "films": [
                f.strip()
                for f in meta.get("featured_films", "").split(",")
                if f.strip() in film_ids
            ],
            "doorwayChannel": meta.get("doorway_channel") or "vignettes",
        }
        teletext = {
            "pages": {str(p): meta.get(f"teletext_{p}", "") for p in (100, 400, 500, 600, 888)},
            "bumps": [line for line in meta.get("teletext_bumps", "").splitlines() if line.strip()],
        }
    stories = []
    for r in rows:
        meta = r.details or {}
        if r.kind != "world" or meta.get("world_role") == "season":
            continue
        if meta.get("journal_only") and not journal:
            continue
        stamp = meta.get("story_date") or (
            r.published_at.date().isoformat() if r.published_at else ""
        )
        images = photos(r)
        if not images and r.cover_file:
            images = [
                {
                    "src": "/media/editorial/" + r.cover_file,
                    "alt": r.cover_alt,
                    "caption": "",
                    "aspect": "4/5",
                    "showQuote": False,
                }
            ]
        try:
            provider, embed = video_source(r.video_url)
        except ValueError:
            provider, embed = "", ""
        stories.append(
            {
                "id": r.slug,
                "title": r.title,
                "place": meta.get("place", ""),
                "date": stamp,
                "dateLabel": meta.get("date_label") or stamp,
                "body": r.body or r.summary,
                "quote": meta.get("quote", ""),
                "photos": images,
                "videoProvider": provider,
                "embedUrl": embed,
                "videoPoster": "/media/editorial/" + r.cover_file if r.cover_file else "",
                "videoAspect": "9/16"
                if provider == "youtube" and "/shorts/" in (r.video_url or "")
                else "16/9",
                "url": f"/{'journal' if meta.get('journal_only') else 'world'}/{r.slug}",
            }
        )
    stories.sort(key=lambda s: s["date"], reverse=True)
    payload = {
        "season": season,
        "channels": channels,
        "films": films,
        "tapes": tapes,
        "stories": stories,
        "teletext": teletext,
        "epochMs": 1767243600000,
    }
    payload["revision"] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[
        :16
    ]
    payload["serverNow"] = int(now().timestamp() * 1000)
    return payload
