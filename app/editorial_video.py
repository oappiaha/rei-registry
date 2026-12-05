"""Shared provider allowlist for editorial video embeds."""

import re
from urllib.parse import parse_qs, urlsplit


def video_source(value):
    """Normalize recognized provider URLs only. Never fetch user supplied URLs."""
    if not value:
        return "", ""
    try:
        u = urlsplit(value)
        if u.scheme != "https" or u.username or u.password or u.port:
            raise ValueError
        host = u.hostname
        parts = u.path.strip("/").split("/")
        if host in {"www.youtube.com", "youtube.com", "youtu.be", "www.youtube-nocookie.com"}:
            if host == "youtu.be" and len(parts) == 1:
                key = parts[0]
            elif parts == ["watch"]:
                key = parse_qs(u.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live"}:
                key = parts[1]
            else:
                raise ValueError
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", key):
                raise ValueError
            return "youtube", f"https://www.youtube-nocookie.com/embed/{key}?rel=0"
        if host in {"vimeo.com", "www.vimeo.com", "player.vimeo.com"}:
            if parts[0] == "video":
                parts = parts[1:]
            if not 1 <= len(parts) <= 2 or not re.fullmatch(r"\d{1,12}", parts[0]):
                raise ValueError
            token = parts[1] if len(parts) == 2 else parse_qs(u.query).get("h", [""])[0]
            if token and not re.fullmatch(r"[A-Za-z0-9]{6,64}", token):
                raise ValueError
            return "vimeo", f"https://player.vimeo.com/video/{parts[0]}" + (
                f"?h={token}&dnt=1" if token else "?dnt=1"
            )
    except (ValueError, IndexError):
        pass
    raise ValueError("Use a full https:// YouTube or Vimeo video link.")
