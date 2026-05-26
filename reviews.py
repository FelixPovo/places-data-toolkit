"""Review data model, relative-time parsing, and async thumbnail downloads."""
from __future__ import annotations

import asyncio
import io
import re
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

import httpx
from PIL import Image, UnidentifiedImageError

from config import (
    PHOTO_CONCURRENCY,
    PHOTO_THUMB_SIZE,
    PHOTO_TIMEOUT_SEC,
)


@dataclass
class Review:
    place_id: str        # Google CID/feature, used as photo folder name
    author: str
    rating: int          # 1–5
    text: str
    posted_on: str       # ISO YYYY-MM-DD (the date we attribute the review to)
    photo_urls: list[str] = field(default_factory=list)
    thumb_paths: list[str] = field(default_factory=list)  # filled in after download
    # Owner replies are tracked but currently filtered upstream.
    has_owner_reply: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# --- Relative-time parsing -------------------------------------------------

# Google review strings like:
#   "a minute ago", "10 minutes ago", "an hour ago", "3 hours ago",
#   "a day ago", "2 days ago", "a week ago", "3 weeks ago",
#   "a month ago", "11 months ago", "a year ago", "5 years ago",
#   "Edited 2 weeks ago"  -> we treat the edited time as the date
_REL_RE = re.compile(
    r"(?:edited\s+)?"
    r"(?P<n>a|an|\d+)\s+"
    r"(?P<unit>minute|hour|day|week|month|year)s?"
    r"\s+ago",
    re.IGNORECASE,
)

_UNIT_DAYS = {
    "minute": 0,        # same day
    "hour": 0,
    "day": 1,
    "week": 7,
    "month": 30,
    "year": 365,
}


def parse_relative(now: date, raw: str) -> "date | None":
    """Convert a Google relative time string into an absolute date.

    `now` is supplied so we can test with a fixed reference. Returns None
    when the string can't be parsed.
    """
    if not raw:
        return None
    m = _REL_RE.search(raw)
    if not m:
        return None
    n_str = m.group("n").lower()
    n = 1 if n_str in ("a", "an") else int(n_str)
    unit = m.group("unit").lower()
    days = n * _UNIT_DAYS[unit]
    return now - timedelta(days=days)


def in_window(posted: date, cutoff: date) -> bool:
    return posted >= cutoff


# --- Photo downloads -------------------------------------------------------

# Limit Pillow's max image dims to avoid decoding decompression bombs.
Image.MAX_IMAGE_PIXELS = 32_000_000


def _upgrade_photo_url(url: str) -> str:
    """Force a googleusercontent URL to a reasonable size for thumbnailing.

    Google's review photos look like:
        https://lh3.googleusercontent.com/.../=w200-h200-k-no-p
    We request =w320 so the source for our 120px thumb has enough detail.
    """
    if "googleusercontent.com" not in url:
        return url
    return re.sub(r"=w\d+-h\d+(-[a-zA-Z0-9\-]+)?$", "=w320-h320", url)


async def _download_one(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    url: str,
    dest: Path,
) -> "Path | None":
    async with semaphore:
        try:
            r = await client.get(_upgrade_photo_url(url), timeout=PHOTO_TIMEOUT_SEC)
            if r.status_code != 200 or not r.content:
                return None
            try:
                im = Image.open(io.BytesIO(r.content))
                im.thumbnail((PHOTO_THUMB_SIZE, PHOTO_THUMB_SIZE), Image.LANCZOS)
                im = im.convert("RGB")
                dest.parent.mkdir(parents=True, exist_ok=True)
                im.save(dest, "JPEG", quality=78, optimize=True)
                return dest
            except (UnidentifiedImageError, OSError):
                return None
        except (httpx.HTTPError, asyncio.TimeoutError):
            return None


async def download_thumbnails(
    reviews: Iterable[Review],
    photos_dir: Path,
) -> None:
    """Download and resize thumbnails for the photos on each review.

    Mutates each review's `thumb_paths` (list of paths relative to photos_dir's
    parent — i.e. relative to the project root) in place. Failed downloads
    silently drop out.
    """
    rs = list(reviews)
    if not rs:
        return
    sem = asyncio.Semaphore(PHOTO_CONCURRENCY)
    async with httpx.AsyncClient(http2=False, follow_redirects=True) as client:
        tasks = []
        plan: list[tuple[Review, int, Path]] = []
        for r in rs:
            if not r.photo_urls:
                continue
            place_dir = photos_dir / _safe_dir(r.place_id)
            for i, url in enumerate(r.photo_urls, start=1):
                # Filename uniqueness: <reviewdate>_<author-hash>_<i>.jpg
                stub = re.sub(r"[^A-Za-z0-9]+", "_", (r.author or "anon"))[:24]
                fname = f"{r.posted_on}_{stub}_{i}.jpg"
                dest = place_dir / fname
                plan.append((r, i, dest))
                tasks.append(_download_one(client, sem, url, dest))
        results = await asyncio.gather(*tasks, return_exceptions=False)

    # Stitch results back to each review.
    for (r, _i, dest), saved in zip(plan, results):
        if saved is not None:
            # Store path relative to project root (photos_dir's parent).
            r.thumb_paths.append(str(saved.resolve()))


def _safe_dir(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]+", "_", s)[:80] or "unknown"
