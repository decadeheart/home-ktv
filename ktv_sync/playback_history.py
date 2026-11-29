"""Private, durable catalog of songs actually observed playing on the phone.

ADB timestamps are monotonic, so live observations use an independent wall
clock. Backfills must supply confirmed records and explicit epoch times (or
None); queue entries and failed commands are not playback evidence.
"""

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata

from .matching import _artist_set, _title, ranked_candidates


_EARLIEST = 946684800000  # 2000-01-01; rejects accidental monotonic timestamps.
_LATEST = 4102444800000  # 2100-01-01.
_ID = re.compile(r"^[0-9a-f]{64}$")
_SONG_ID = re.compile(r"^[0-9]{1,16}$")


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


def _text(value, maximum):
    if not isinstance(value, str):
        return ""
    value = "".join(" " if ch.isspace() else ch for ch in value
                    if ch.isspace() or not unicodedata.category(ch).startswith("C"))
    return " ".join(value.split())[:maximum].strip()


def _normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _duration(value):
    number = _number(value)
    return number if number is not None and 0 < number <= 86400000 else None


def _epoch(value):
    number = _number(value)
    return number if number is not None and _EARLIEST <= number <= _LATEST else None


def _song_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value)
    return str(int(text)) if _SONG_ID.fullmatch(text) and 0 < int(text) <= 9007199254740991 else None


def _metadata(value):
    if not isinstance(value, dict):
        return None
    title, artist = _text(value.get("title"), 200), _text(value.get("artist"), 300)
    if not title or not artist:
        return None
    base, versions, _ = _title(title)
    identity = json.dumps([base, sorted(versions), sorted(_artist_set(artist))], ensure_ascii=False)
    return {"id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
            "title": title, "artist": artist, "album": _text(value.get("album"), 300) or None,
            "durationMs": _duration(value.get("durationMs")), "songId": None}


def _item(row):
    return {"id": row["id"], "title": row["title"], "artist": row["artist"],
            "album": row["album"], "durationMs": row["duration_ms"], "songId": row["song_id"],
            "firstPlayedAtMs": row["first_ms"], "lastPlayedAtMs": row["last_ms"]}


class PlaybackHistory:
    """Synchronous SQLite operations; callers may catch sqlite3.Error.

    A song has one row, with its most recent observed playback round. Pausing,
    resuming, repeated samples and restarting this service do not create rounds.
    Only a track change or a witnessed end-to-start loop creates another round.
    """

    def __init__(self, directory, clock=None):
        self.clock = clock or (lambda: time.time() * 1000)
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.database_path = directory / "playback-history.sqlite3"
        descriptor = os.open(str(self.database_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        self._db = sqlite3.connect(str(self.database_path), timeout=0.1)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=DELETE")
        with self._db:
            self._db.execute("""CREATE TABLE IF NOT EXISTS songs (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL,
                album TEXT, duration_ms REAL, song_id TEXT, first_ms REAL, last_ms REAL,
                search_text TEXT NOT NULL)""")
            self._db.execute("CREATE INDEX IF NOT EXISTS songs_order ON songs(COALESCE(last_ms,-1) DESC, id DESC)")
            self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self._db.execute("INSERT OR IGNORE INTO meta VALUES ('revision', '0')")
        row = self._db.execute("SELECT value FROM meta WHERE key='active_song'").fetchone()
        self._active = row[0] if row else None
        self._last_sample_ms = None
        self._previous = None

    def _revision(self):
        return int(self._db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])

    def _bump(self):
        self._db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")

    def _merge(self, metadata, first=None, last=None, replace_metadata=True):
        """Merge known metadata and observation times; never erase known values."""
        row = self._db.execute("SELECT * FROM songs WHERE id=?", (metadata["id"],)).fetchone()
        if row:
            first = min(value for value in (row["first_ms"], first) if value is not None) \
                if row["first_ms"] is not None or first is not None else None
            last = max(value for value in (row["last_ms"], last) if value is not None) \
                if row["last_ms"] is not None or last is not None else None
        title, artist = metadata["title"], metadata["artist"]
        album = metadata["album"] or (row["album"] if row else None)
        duration = metadata["durationMs"] or (row["duration_ms"] if row else None)
        song_id = metadata["songId"] or (row["song_id"] if row else None)
        if row and not replace_metadata:
            # Repeated backfills may contain multiple spellings/versions of
            # metadata for one song. Fill gaps without oscillating existing data.
            title, artist = row["title"], row["artist"]
            album = row["album"] or album
            duration = row["duration_ms"] or duration
            song_id = row["song_id"] or song_id
        values = (title, artist, album, duration, song_id, first, last,
                  _normalized(title + "\n" + artist))
        columns = ("title", "artist", "album", "duration_ms", "song_id", "first_ms", "last_ms", "search_text")
        if row and tuple(row[key] for key in columns) == values:
            return False
        self._db.execute("""INSERT INTO songs VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title, artist=excluded.artist,
            album=excluded.album, duration_ms=excluded.duration_ms, song_id=excluded.song_id,
            first_ms=excluded.first_ms, last_ms=excluded.last_ms, search_text=excluded.search_text""",
                         (metadata["id"],) + values)
        return True

    def observe(self, sample, candidate=None):
        if not isinstance(sample, dict):
            return False
        sample_ms = _number(sample.get("serverTimeMs"))
        if sample_ms is None or sample_ms < 0 or (self._last_sample_ms is not None
                                                and sample_ms <= self._last_sample_ms):
            return False
        metadata = _metadata(sample)
        if sample.get("active") is not True or sample.get("state") != "PLAYING" or metadata is None:
            self._last_sample_ms, self._previous = sample_ms, None
            return False
        if (isinstance(candidate, dict) and candidate.get("provider") == "netease"
                and _song_id(candidate.get("id")) and ranked_candidates([candidate], sample)):
            metadata["songId"] = _song_id(candidate["id"])
            metadata["album"] = metadata["album"] or _text(candidate.get("album"), 300) or None
            metadata["durationMs"] = metadata["durationMs"] or _duration(candidate.get("durationMs"))
        position = _number(sample.get("estimatedPositionMs"))
        previous = self._previous
        loop = False
        if previous and previous["id"] == metadata["id"] and metadata["durationMs"]:
            duration = metadata["durationMs"]
            loop = (0 < sample_ms - previous["time"] <= 3000
                    and previous["position"] is not None and position is not None
                    and duration - 1500 <= previous["position"] <= duration + 3000
                    and 0 <= position <= min(5000, duration / 4)
                    and previous["anchor"] is not None
                    and _number(sample.get("rawUpdatedMs")) is not None
                    and sample["rawUpdatedMs"] > previous["anchor"])
        new_round = metadata["id"] != self._active or loop
        wall_time = _epoch(self.clock()) if new_round else None
        if new_round and wall_time is None:
            raise ValueError("playback history clock must return UTC epoch milliseconds")
        # In-memory markers advance only after a successful transaction. A disk
        # failure can be retried without swallowing the current observation.
        with self._db:
            changed = self._merge(metadata, wall_time, wall_time)
            if metadata["id"] != self._active:
                self._db.execute("INSERT OR REPLACE INTO meta VALUES ('active_song', ?)", (metadata["id"],))
            if changed:
                self._bump()
        self._active = metadata["id"]
        self._last_sample_ms = sample_ms
        self._previous = {"id": metadata["id"], "time": sample_ms, "position": position,
                          "anchor": _number(sample.get("rawUpdatedMs"))}
        return changed

    def import_records(self, records):
        """Merge confirmed evidence without touching the current phone round.

        Each dict requires confirmed=True, title and artist. Optional fields:
        album, durationMs, songId, playedAtMs or firstPlayedAtMs/lastPlayedAtMs.
        Missing times remain unknown; present invalid/non-epoch times reject the
        record. This API is for trusted server-side backfills, not browser input.
        """
        changed = False
        with self._db:
            for record in records:
                if not isinstance(record, dict) or record.get("confirmed") is not True:
                    continue
                metadata = _metadata(record)
                if metadata is None or record.get("status") in ("queued", "sent", "failed", "removed"):
                    continue
                times = [record.get(key) for key in ("playedAtMs", "firstPlayedAtMs", "lastPlayedAtMs")]
                if any(value is not None and _epoch(value) is None for value in times):
                    continue
                known = [_epoch(value) for value in times if value is not None]
                metadata["songId"] = _song_id(record.get("songId"))
                changed = self._merge(metadata, min(known) if known else None,
                                      max(known) if known else None, replace_metadata=False) or changed
            if changed:
                self._bump()
        return changed

    def summary(self):
        return {"revision": self._revision(), "total": self._db.execute("SELECT COUNT(*) FROM songs").fetchone()[0]}

    def random_song(self, exclude=None):
        """Suggest one distinct historical song without changing playback or history.

        An immediate reroll skips its previous result when another song exists.
        Selection spans the full archive, including songs without a known ID.
        """
        if exclude is not None and (not isinstance(exclude, str) or not _ID.fullmatch(exclude)):
            raise ValueError("invalid previous playback history song")
        total = self._db.execute("SELECT COUNT(*) FROM songs").fetchone()[0]
        if not total:
            return {"item": None, "total": 0, "revision": self._revision()}
        where, params = "", []
        if total > 1 and exclude is not None:
            where, params = " WHERE id != ?", [exclude]
        count = self._db.execute("SELECT COUNT(*) FROM songs" + where, params).fetchone()[0]
        offset = secrets.randbelow(count)
        row = self._db.execute("SELECT * FROM songs" + where
                               + " ORDER BY COALESCE(last_ms,-1) DESC, id DESC LIMIT 1 OFFSET ?",
                               params + [offset]).fetchone()
        return {"item": _item(row), "total": total, "revision": self._revision()}

    def page(self, limit=40, before=None, query=""):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer from 1 to 100")
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("query must be at most 200 characters")
        query = _normalized(_text(query, 200))
        fingerprint = hashlib.sha256(query.encode("utf-8")).hexdigest()
        where, params = "instr(search_text, ?) > 0", [query]
        total = self._db.execute("SELECT COUNT(*) FROM songs WHERE " + where, params).fetchone()[0]
        if before is not None:
            try:
                if not isinstance(before, str) or not 1 <= len(before) <= 512:
                    raise ValueError()
                raw = base64.b64decode(before + "=" * (-len(before) % 4), altchars=b"-_", validate=True)
                cursor = json.loads(raw)
                if (not isinstance(cursor, dict) or set(cursor) != {"v", "at", "id", "q"}
                        or type(cursor["v"]) is not int or cursor["v"] != 1
                        or not isinstance(cursor["id"], str) or not _ID.fullmatch(cursor["id"])
                        or cursor["q"] != fingerprint
                        or (cursor["at"] is not None and _epoch(cursor["at"]) is None)):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
                raise ValueError("invalid playback history cursor") from None
            at = cursor["at"] if cursor["at"] is not None else -1
            where += " AND (COALESCE(last_ms,-1) < ? OR (COALESCE(last_ms,-1) = ? AND id < ?))"
            params.extend((at, at, cursor["id"]))
        rows = self._db.execute("SELECT * FROM songs WHERE " + where
                                + " ORDER BY COALESCE(last_ms,-1) DESC, id DESC LIMIT ?", params + [limit + 1]).fetchall()
        items = [_item(row) for row in rows[:limit]]
        cursor = None
        if len(rows) > limit:
            last = items[-1]
            raw = json.dumps({"v": 1, "at": last["lastPlayedAtMs"], "id": last["id"], "q": fingerprint},
                             separators=(",", ":")).encode("utf-8")
            cursor = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return {"items": items, "nextCursor": cursor, "total": total, "revision": self._revision()}

    def close(self):
        self._db.close()
