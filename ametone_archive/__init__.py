"""Internet Archive source for Ametone (source plugin API 1; interface in Ametone's backend/ametone/sources.py).

Search finds music on archive.org (its music collections only, no audiobooks or radio) that carries an open licence (Creative Commons or public domain) and lists
their tracks; a link to an item's page or to one of its files imports that track. archive.org's APIs are free and
need no key. Only openly licensed items are offered: anyone can upload to archive.org, and an item without a licence
is not known to be free to use.
"""
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

UA = "Ametone-archive/1.5.0 (+https://github.com/ametone-app/Ametone)"
HOSTS = ("archive.org", "www.archive.org")
AUDIO = {"VBR MP3", "MP3", "Flac", "FLAC", "24bit Flac", "Ogg Vorbis", "Apple Lossless Audio", "WAVE", "AIFF"}
LOSSLESS = {"Flac", "FLAC", "24bit Flac", "Apple Lossless Audio", "WAVE", "AIFF"}
OPEN = "(licenseurl:*creativecommons.org* OR licenseurl:*publicdomain*)"
# Music only: archive.org's "audio" also holds audiobooks (LibriVox), radio shows, lectures and sermons, which crowded
# out the music. These collections are music: the music section (78s and the like), netlabels,
# Jamendo's albums and the Live Music Archive's openly licensed concerts.
MUSIC = "collection:(audio_music OR netlabels OR 78rpm OR jamendo-albums OR etree OR georgeblood)"


EXTS = {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wav", ".aif", ".aiff"}
MAX_BYTES = 4 << 30


def _escape(query: str) -> str:
    """The words typed, as words: the search's own syntax characters are escaped, so a query cannot reach past its
    brackets into the music and licence filters."""
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", query).strip() or "*"


class NotOpen(ValueError):
    """The item has no open licence."""


def _get(url: str, timeout: float = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _seconds(v) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip()
    try:
        if ":" in s:
            n = 0.0
            for part in s.split(":"):
                n = n * 60 + float(part)
            return n
        return float(s)
    except ValueError:
        return None


def _meta(identifier: str) -> dict:
    d = _get(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}")
    if not d.get("metadata"):
        raise ValueError("archive.org has no such item.")
    return d


def _is_open(m: dict) -> bool:
    """A Creative Commons licence or public-domain mark: the licence address must be on creativecommons.org itself
    (a substring test let any address that merely mentioned it pass)."""
    try:
        u = urllib.parse.urlparse(str(_first(m.get("licenseurl")) or "").strip())
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and host in ("creativecommons.org", "www.creativecommons.org") and \
        u.path.startswith(("/licenses/", "/publicdomain/"))


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _all(v) -> list:
    """Every creator archive.org names (one text, or a list of them)."""
    return [str(x).strip() for x in (v if isinstance(v, list) else [v]) if x and str(x).strip()]


def _tracks(d: dict) -> list:
    """The item's tracks: its original audio files (a lossless original wins over a lossy one of the same name)."""
    out = {}
    for f in d.get("files", []):
        if f.get("format") not in AUDIO or f.get("source") != "original":
            continue
        stem = os.path.splitext(f["name"])[0]
        have = out.get(stem)
        if have and have.get("format") in LOSSLESS:
            continue
        out[stem] = f
    files = list(out.values())
    files.sort(key=lambda f: (int(re.sub(r"\D.*", "", str(f.get("track") or "")) or 9999), f["name"]))
    return files


def _item_id(identifier: str, name: str) -> str:
    return "ia-" + hashlib.sha1(f"{identifier}/{name}".encode()).hexdigest()[:20]


def _track_url(identifier: str, name: str) -> str:
    return f"https://archive.org/details/{urllib.parse.quote(identifier)}/{urllib.parse.quote(name)}"


def _parse(url: str) -> Optional[tuple]:
    """(identifier, file name or None) for an archive.org details or download link, else None."""
    try:
        p = urllib.parse.urlparse(url.strip() if "://" in url else "https://" + url.strip())
    except Exception:
        return None
    if (p.hostname or "").lower() not in HOSTS:
        return None
    parts = [urllib.parse.unquote(x) for x in p.path.split("/") if x]
    if len(parts) < 2 or parts[0] not in ("details", "download"):
        raise ValueError("Use the link of an archive.org item or one of its tracks.")
    return parts[1], ("/".join(parts[2:]) or None)


def _pick(identifier: str, name: Optional[str]) -> tuple:
    d = _meta(identifier)
    m = d["metadata"]
    if not _is_open(m):
        raise NotOpen("This archive.org item has no open licence (Creative Commons or public domain), so Ametone does not import it.")
    tracks = _tracks(d)
    if name:
        # A track, or another audio file of the item (a derived copy); never a file of another kind.
        hit = next((f for f in tracks if f["name"] == name), None) or \
            next((f for f in d.get("files", []) if f["name"] == name and f.get("format") in AUDIO), None)
        if not hit:
            raise ValueError("That file is not in this archive.org item.")
    elif len(tracks) == 1:
        hit = tracks[0]
    elif not tracks:
        raise ValueError("This archive.org item has no audio.")
    else:
        raise ValueError(f"This archive.org item has {len(tracks)} tracks: search for the one you want, or open its own link.")
    return m, hit


def _describe(identifier: str, m: dict, f: dict) -> dict:
    date = str(_first(m.get("date")) or "")
    year = re.match(r"(\d{4})", date)
    return {
        "id": _item_id(identifier, f["name"]),
        "url": _track_url(identifier, f["name"]),
        "title": f.get("title") or os.path.splitext(f["name"])[0],
        "author": f.get("creator") or f.get("artist") or _first(m.get("creator")) or "",
        "artists": _all(f.get("creator") or f.get("artist") or m.get("creator")),
        "track": int(re.sub(r"\D.*", "", str(f.get("track") or "")) or 0) or None,
        "duration": _seconds(f.get("length")),
        "thumbnail": f"https://archive.org/services/img/{urllib.parse.quote(identifier)}",
        "album": f.get("album") or _first(m.get("title")) or "",
        "year": year.group(1) if year else "",
    }


def _words(s: str) -> set:
    return set(re.findall(r"\w+", s.lower()))


class Source:
    api = 1
    id = "archive"
    name = "Internet Archive"
    hint = "archive.org link or search terms"
    home = "https://archive.org/details/audio"
    music_only = True  # search() takes music_only=False: Ametone shows its Music Only tick

    def item_id(self, url: str) -> Optional[str]:
        got = _parse(url)
        if not got:
            return None
        identifier, name = got
        if name:
            return _item_id(identifier, name)
        _, f = _pick(identifier, None)
        return _item_id(identifier, f["name"])

    def info(self, url: str) -> dict:
        identifier, name = _parse(url)
        m, f = _pick(identifier, name)
        d = _describe(identifier, m, f)
        return {"title": d["title"], "author": d["author"], "duration": d["duration"], "thumbnail": d["thumbnail"],
                "upload_date": f"{d['year']}0101" if d["year"] else None, "view_count": None,
                "artist_ref": None, "artist": d["author"], "album": d["album"], "artists": d["artists"],
                "track": d["track"]}

    def fetch(self, url: str, dest_dir: str, item_id: str, progress: Callable[[float], None]) -> str:
        identifier, name = _parse(url)
        _, f = _pick(identifier, name)
        ext = os.path.splitext(f["name"])[1].lower()
        if ext not in EXTS:  # the name comes from the item's uploader: only a known audio extension is used
            ext = ".mp3"
        path = os.path.join(dest_dir, item_id + ext)
        src = f"https://archive.org/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(f['name'])}"
        req = urllib.request.Request(src, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r, open(path + ".part", "wb") as out:
            total = int(r.headers.get("Content-Length") or f.get("size") or 0)
            got = 0
            while chunk := r.read(256 * 1024):
                out.write(chunk)
                got += len(chunk)
                if got > MAX_BYTES:
                    out.close()
                    os.remove(path + ".part")
                    raise ValueError("This archive.org file is larger than 4 GB.")
                if total:
                    progress(min(99.0, got * 100 / total))
        os.replace(path + ".part", path)
        progress(100)
        return path

    def items(self, url: str) -> Optional[list]:
        """The tracks of an item's link, as search results to pick from (Ametone's optional `items`); None for a link
        that is not archive.org's, or that names one track or an item with only one."""
        got = _parse(url)
        if not got or got[1]:
            return None
        identifier = got[0]
        d = _meta(identifier)
        m = d["metadata"]
        if not _is_open(m):
            raise NotOpen("This archive.org item has no open licence (Creative Commons or public domain), so Ametone does not import it.")
        tracks = _tracks(d)
        if len(tracks) < 2:
            return None
        return [_describe(identifier, m, f) for f in tracks]

    def cover(self, url: str) -> Optional[bytes]:
        """The item's picture (archive.org's own image service; any image format)."""
        identifier, _ = _parse(url)
        req = urllib.request.Request(f"https://archive.org/services/img/{urllib.parse.quote(identifier)}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read(20 * 1024 * 1024 + 1)
        return data if 0 < len(data) <= 20 * 1024 * 1024 else None

    def search(self, query: str, limit: int = 30, music_only: bool = True) -> list:
        """`music_only` False: all of archive.org's openly licensed audio, audiobooks, radio and lectures too."""
        q = f"({_escape(query)}) AND mediatype:audio AND {OPEN}" + (f" AND {MUSIC}" if music_only else "")
        params = urllib.parse.urlencode({"q": q, "fl[]": "identifier", "rows": 8, "output": "json", "sort[]": "downloads desc"})
        docs = _get(f"https://archive.org/advancedsearch.php?{params}")["response"]["docs"]
        want = _words(query)

        def tracks_of(doc):
            try:
                d = _meta(doc["identifier"])
            except Exception:
                return []
            if not _is_open(d["metadata"]):
                return []
            return [_describe(doc["identifier"], d["metadata"], f) for f in _tracks(d)]

        with ThreadPoolExecutor(max_workers=6) as pool:
            items = list(pool.map(tracks_of, docs))
        # Tracks whose own title matches the words first, then the rest of each matching item, in search order.
        ranked = []
        for rank, tracks in enumerate(items):
            for i, t in enumerate(tracks):
                score = len(want & _words(t["title"]))
                ranked.append((-score, rank, i, t))
        ranked.sort(key=lambda x: x[:3])
        return [t for *_, t in ranked[:limit]]

    def friendly_error(self, exc: Exception) -> Optional[str]:
        if isinstance(exc, (NotOpen, ValueError)) and str(exc).startswith(("This archive.org", "That file", "archive.org has", "Use the link")):
            return str(exc)
        msg = str(exc).lower()
        if "timed out" in msg or "urlopen" in msg or "name or service" in msg:
            return "Couldn't reach archive.org. Check the server's internet connection."
        return None
