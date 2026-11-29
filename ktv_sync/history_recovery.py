"""Read-only recovery from confirmed commands and continuous playback samples.

Old playback logs contain monotonic clocks, not wall clocks. Their evidence can
recover a song but never an exact calendar time. No queue/cache-only record is
considered proof that the phone played a song.
"""

import json
import logging
from pathlib import Path

from .matching import ranked_candidates
from .playback_history import _duration, _epoch, _metadata, _number, _song_id, _text


LOG = logging.getLogger(__name__)
_MAX_LINE = 65536


def _record(metadata, played_at=None):
    return {"confirmed": True, "title": metadata["title"], "artist": metadata["artist"],
            "album": metadata["album"], "durationMs": metadata["durationMs"],
            "songId": metadata["songId"], "firstPlayedAtMs": played_at, "lastPlayedAtMs": played_at}


def _merge(records, metadata, played_at=None):
    identifier = metadata["id"]
    if identifier not in records:
        records[identifier] = _record(metadata, played_at)
        return
    record = records[identifier]
    for key in ("album", "durationMs", "songId"):
        if record[key] is None and metadata[key] is not None:
            record[key] = metadata[key]
    if played_at is not None:
        first, last = record["firstPlayedAtMs"], record["lastPlayedAtMs"]
        record["firstPlayedAtMs"] = min(first, played_at) if first is not None else played_at
        record["lastPlayedAtMs"] = max(last, played_at) if last is not None else played_at


def _playing_sample(value):
    if (not isinstance(value, dict) or value.get("state") != "PLAYING"
            or value.get("active") is not True or value.get("syncStatus") != "estimated"):
        return None
    metadata = _metadata(value)
    timestamp, position = _number(value.get("serverTimeMs")), _number(value.get("estimatedPositionMs"))
    if metadata is None or timestamp is None or timestamp < 0 or position is None or position < 0:
        return None
    return {"metadata": metadata, "time": timestamp, "position": position, "sample": value}


def _enrich(metadata, sample, tracks):
    track_key = sample.get("trackKey")
    if not isinstance(track_key, str):
        return
    track = tracks.get(track_key)
    lyrics = track.get("lyrics") if isinstance(track, dict) else None
    candidate = lyrics.get("candidate") if isinstance(lyrics, dict) else None
    if (not isinstance(candidate, dict) or candidate.get("provider") != "netease"
            or not _song_id(candidate.get("id")) or not ranked_candidates([candidate], sample)):
        return
    metadata["songId"] = _song_id(candidate["id"])
    metadata["album"] = metadata["album"] or _text(candidate.get("album"), 300) or None
    metadata["durationMs"] = metadata["durationMs"] or _duration(candidate.get("durationMs"))


def collect_recovery(directory, config):
    """Return whitelisted, aggregated import_records inputs; never write files.

    Successful commands precede log evidence, so known IDs and metadata from a
    confirmed command win. Each song appears once, preserving the earliest and
    latest known successful confirmation time. Missing/invalid times stay None.
    Files stream oldest rotation first; errors break sample continuity and do
    not prevent processing remaining files or command records.
    """
    config = config if isinstance(config, dict) else {}
    records = {}
    commands = config.get("songControlHistory", [])
    if isinstance(commands, list):
        for command in commands:
            if not isinstance(command, dict) or command.get("status") != "succeeded":
                continue
            song = command.get("song")
            metadata = _metadata(song)
            if metadata is None:
                continue
            if song.get("provider", "netease") == "netease":
                metadata["songId"] = _song_id(song.get("id"))
            _merge(records, metadata, _epoch(command.get("updatedAtMs")))
    tracks = config.get("tracks", {})
    tracks = tracks if isinstance(tracks, dict) else {}
    previous = None
    for filename in ("playback.jsonl.2", "playback.jsonl.1", "playback.jsonl"):
        path = Path(directory) / filename
        try:
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                while True:
                    line = stream.readline(_MAX_LINE + 1)
                    if not line:
                        break
                    if len(line) > _MAX_LINE:
                        previous = None
                        while line and not line.endswith("\n"):
                            line = stream.readline(_MAX_LINE + 1)
                        continue
                    try:
                        current = _playing_sample(json.loads(line))
                    except (ValueError, TypeError, RecursionError, OverflowError):
                        current = None
                    if current and previous:
                        metadata = current["metadata"]
                        if (metadata["id"] == previous["metadata"]["id"]
                                and 0 < current["time"] - previous["time"] <= 3000
                                and 0 < current["position"] - previous["position"] <= 5000):
                            _enrich(metadata, current["sample"], tracks)
                            _merge(records, metadata)
                    previous = current
        except FileNotFoundError:
            previous = None
        except OSError:
            previous = None
            # Do not log raw lines, config, actor data, or exception paths.
            LOG.warning("Unable to read playback recovery file %s; continuing", filename)
    return list(records.values())
