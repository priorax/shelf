"""Discogs as the second source for a record MusicBrainz cannot describe.

Asked only with a saved token, and only after MusicBrainz has no release for a
barcode, or the Cover Art Archive has no front image for the one it has.

A scan acts by itself, so it takes only what every matching pressing agrees
on (`agreed`): a barcode often names several, and picking the first would
state a pressing nobody confirmed (G74). Find cover shows the images and the
person picks one, so it may also search by title.

What is kept is the catalogue data (title, artist, label, year) and the one
image. The Discogs response is not stored, and the pressing stays unbound:
`discogs_selection` still holds only what a person selected.
"""

from __future__ import annotations

import re

import httpx

from app.services import discogs, provider_result, upc as upc_svc

IMAGE_HOST = "i.discogs.com"
SEARCH_LIMIT = 20

_FORMATS = {
    "vinyl": {"vinyl", "lp"},
    "cassette": {"cassette"},
    "cd": {"cd", "cdr"},
    "digital_music": {"file"},
}


def is_image(url) -> bool:
    """A Discogs image address, and nothing else on that host's behalf."""
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    return (parsed.scheme == "https" and parsed.host == IMAGE_HOST
            and not parsed.port and not parsed.userinfo)


def _matches(row: dict, media_type: str) -> bool:
    words = set(re.findall(r"[a-z]+", str(row.get("format_summary") or "").casefold()))
    return bool(words & _FORMATS.get(media_type, set()))


async def by_barcode(upc: str | None, media_type: str, client: httpx.AsyncClient, *, token: str):
    """The pressings of this format that carry the barcode, in either spelling."""
    result = provider_result.no_match("discogs")
    for code in upc_svc.barcode_spellings(upc or ""):
        result = await discogs.search_releases("", client, token=token, barcode=code, limit=SEARCH_LIMIT)
        if not result.found:
            return result
        rows = [row for row in result.payload if _matches(row, media_type)]
        if rows:
            return result.with_payload(rows)
    return provider_result.no_match("discogs", status=result.status)


async def by_title(title: str, artist: str | None, media_type: str, client: httpx.AsyncClient, *, token: str):
    """Pressings of this format by name: only for a person to choose from."""
    result = await discogs.search_releases(title, client, token=token, artist=artist, limit=SEARCH_LIMIT)
    if not result.found:
        return result
    return result.with_payload([row for row in result.payload if _matches(row, media_type)])


def _split(name: str) -> tuple[str | None, str]:
    """A search row's "Artist - Title". Discogs marks a namesake "(2)" and a variant "*"."""
    artist, dash, title = name.partition(" - ")
    if not dash:
        return None, name.strip()
    artist = re.sub(r"\s+\(\d+\)(?=$|\s|,)|\*(?=$|\s|,)", "", artist).strip()
    return artist or None, title.strip()


def agreed(rows: list[dict]) -> dict | None:
    """What all the pressings say, or None when they are not one album.

    A label or year they disagree on is left out. The image is the first one
    any of them has: they are the same album in the same format.
    """
    names = {str(row["title"]).casefold() for row in rows}
    if len(names) != 1:
        return None
    artist, title = _split(str(rows[0]["title"]))

    def common(key):
        values = {row.get(key) for row in rows}
        return values.pop() if len(values) == 1 else None

    label = common("label")
    year = str(common("release_date") or "")
    return {
        "title": title,
        "artist_credit": artist,
        # A search row joins every company on the sleeve; the label comes first.
        "label": label.split(", ")[0] if label else None,
        "publish_year": int(year) if re.fullmatch(r"\d{4}", year) else None,
        "cover_url": next((row["cover_url"] for row in rows if is_image(row.get("cover_url"))), None),
    }
