"""One short-lived artwork choice for an existing music item: Cover Art Archive, else Discogs."""

import asyncio
import hashlib
import hmac
import json
import re
import time
from uuid import UUID

import httpx

from app import auth, config, i18n
from app.services import covers, discogs_fallback, musicbrainz, outbound, provider_result


_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def release_id(value) -> str | None:
    if isinstance(value, str) and len(value) == 36:
        try:
            rid = UUID(value)
        except ValueError:
            return None
        if rid.int and str(rid) == value.lower():
            return str(rid)
    return None


def _file_version(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def fingerprint(actor, item, release) -> str:
    # A new cover can have exactly the same path and second-resolution
    # updated_at as the old one. Include the file version in the signed state.
    dest = covers.COVERS_DIR / f"{item['id']}.jpg"
    state = [actor, dict(item), dict(release) if release else None, _file_version(dest)]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _signature(state, url, expires, *, preview=False):
    data = json.dumps(["music-cover-v1", state, url, expires, preview]).encode()
    return hmac.digest(auth.get_secret_key().encode(), data, "sha256").hex()


def valid_choice(state, url, choice, *, preview=False):
    if not choice or len(choice) > 80 or len(url) > 2048:
        return False
    expires, _, signature = choice.partition(".")
    return (expires.isascii() and expires.isdecimal() and int(expires) > time.time()
            and signature.isascii() and hmac.compare_digest(signature, _signature(state, url, expires, preview=preview)))


def _archive_host(url: httpx.URL) -> bool:
    return (url.scheme == "https" and not url.port and not url.userinfo
            and url.host.endswith(covers.ALLOWED_COVER_SUFFIXES))


def _archive_download(url, rid):
    # A CAA redirect can visit the public /download/ endpoint before the
    # rotating storage host. Only the exact release's own file is a valid hop.
    return re.fullmatch(rf"https://archive\.org/download/mbid-{rid}/[\w-]+\.(?:jpg|jpeg|png|webp|gif)", url)


def _image(url, rid):
    if not isinstance(url, str) or len(url) > 2048 or not covers.is_allowed_cover_url(url):
        return False
    # Validate both the displayed thumbnail and the actual download. The
    # archive normally returns its own URLs, sometimes direct IA derivatives.
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    if _archive_host(parsed):
        return f"/items/mbid-{rid}/" in parsed.path
    return bool(re.fullmatch(rf"https://coverartarchive\.org/release/{rid}/[\w-]+\.(?:jpg|jpeg|png|webp|gif)", url))


def _label(image):
    if image.get("album"):
        return i18n.gettext("Album cover from another release")
    types = image["types"]
    if image["front"] or "Front" in types:
        label = i18n.gettext("Front")
    elif image["back"] or "Back" in types:
        label = i18n.gettext("Back")
    elif "Medium" in types or "Disc" in types:
        label = i18n.gettext("Disc")
    else:
        label = next((v for v in types if v), i18n.gettext("Artwork"))[:48]
    comment = image["comment"].strip()[:80]
    return f"{label} · {comment}" if comment else label


def image_release(url) -> str | None:
    """The release an archive image belongs to, read from its own address.

    The album's cover comes from another pressing than the item's, so a signed
    choice is downloaded for the release its URL names, not the item's.
    """
    match = re.search(rf"/(?:release/|items/mbid-)({_UUID})/", url if isinstance(url, str) else "")
    return release_id(match[1]) if match else None


async def _album_cover(gid: str, client):
    """The Release Group's front image, as `cover_art` answers for a release."""
    result = await musicbrainz.group_cover_art(gid, client)
    if not result.found:
        return result
    return result.with_payload([
        dict(image, album=True) for image in result.payload[:1] if image_release(image["cover_url"])
    ])


async def choices(rid: str, state: str, gid: str | None = None):
    """The pressing's images, led by the album's cover when it has no front of its own."""
    async def check_host(request):
        url = str(request.url)
        if url == f"{config.coverart_url()}/release/{rid}" or (
                gid and url == f"{config.coverart_url()}/release-group/{gid}"):
            return
        # The album's index redirects to whichever pressing holds its cover.
        owner = _UUID if gid else rid
        if (not re.match(rf"https://archive\.org/download/mbid-{owner}/", url)
                and not (_archive_host(request.url) and re.search(rf"/items/mbid-{owner}/", request.url.path))):
            raise ValueError("Unexpected archive redirect")

    try:
        async with asyncio.timeout(20), httpx.AsyncClient(
            timeout=config.HTTP_TIMEOUT, event_hooks={"request": [check_host]},
        ) as client:
            result = await musicbrainz.cover_art(rid, client)
            if gid and result.found and not any(image["front"] for image in result.payload):
                album = await _album_cover(gid, client)
                if album.found:
                    result = result.with_payload(album.payload + result.payload)
                elif not result.payload:
                    result = album
    except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        return provider_result.transport_failed("coverartarchive")
    if not result.found:
        return result
    expires = str(int(time.time()) + 600)
    candidates = {}
    for image in result.payload:
        url, thumb = image["cover_url"], image["thumbnail"]
        owner = image_release(url) if image.get("album") else rid
        if url in candidates or not _image(url, owner) or not _image(thumb, owner):
            continue
        candidates[url] = dict(_signed(state, url, thumb, expires), label=_label(image),
                               front=bool(image["front"]))
    return result.with_payload(list(candidates.values()))


def _signed(state, url, thumb, expires):
    return dict(url=url, thumbnail=thumb,
                preview=f"{expires}.{_signature(state, thumb, expires, preview=True)}",
                choice=f"{expires}.{_signature(state, url, expires)}")


async def discogs_choices(item, state: str, token: str):
    """The covers Discogs has for the item's barcode, else for its title.

    The release id travels in the signed address's fragment, which is never
    sent, so a pick can be traced to its release (`discogs_release`).
    """
    try:
        async with asyncio.timeout(20), httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            result = await discogs_fallback.by_barcode(item["upc"], item["media_type"], client, token=token)
            if result.outcome == "no_match":
                result = await discogs_fallback.by_title(
                    item["title"], item["authors"], item["media_type"], client, token=token)
    except TimeoutError:
        return provider_result.transport_failed("discogs")
    if not result.found:
        return result
    expires = str(int(time.time()) + 600)
    candidates = []
    for row in result.payload:
        url, thumb = row["cover_url"], row["thumbnail"] or row["cover_url"]
        if not discogs_fallback.is_image(url) or not discogs_fallback.is_image(thumb):
            continue
        label = " · ".join(str(row[key]) for key in ("title", "release_date", "country") if row[key])
        candidates.append(dict(_signed(state, f"{url}#{row['discogs_release_id']}", thumb, expires),
                               label=label[:120], front=True))
    return result.with_payload(candidates)


def discogs_release(url: str) -> int | None:
    """The Discogs release a signed choice came from, or None for the archive's."""
    base, _, rid = url.partition("#")
    return int(rid) if discogs_fallback.is_image(base) and rid.isascii() and rid.isdecimal() else None


async def download(url: str, rid: str | None, *, preview=False) -> bytes | None:
    """Keep the bounded response in memory until the writer rechecks the item."""
    if discogs_fallback.is_image(url):
        rid = None
    elif not rid or not _image(url, rid):
        return None
    # The same configured root serves the archive index and image paths.
    if url.startswith(config.COVERART_URL_DEFAULT + "/"):
        url = config.coverart_url() + url[len(config.COVERART_URL_DEFAULT):]
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            for _ in range(5):
                response, content = await outbound.fetch_capped(
                    client, url, max_bytes=covers.MAX_COVER_SIZE, follow_redirects=False,
                )
                if response.is_redirect and response.next_request:
                    if not rid:
                        return None
                    url = str(response.next_request.url)
                    if not (_image(url, rid) or _archive_download(url, rid)):
                        return None
                    continue
                if (response.status_code == 200 and content and (preview or len(content) >= covers._DOWNLOAD_MIN_SIZE)
                        and covers.validate_uploaded_cover(content)):
                    return content
                break
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL):
        return None
    return None
