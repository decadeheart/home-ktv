"""Rank only plausible recordings; metadata ambiguity need not stop playback."""

import math
import re
import unicodedata


_GROUP = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
_ARTISTS = re.compile(r"\s*(?:[/、&,;×]|\b(?:feat(?:uring)?|ft)\.?\s+)\s*|\s+x\s+")
_VERSIONS = (
    ("live", r"\blive\b|现场(?:版)?|現場(?:版)?"),
    ("remix", r"\bremix(?:ed)?\b|混音(?:版)?"),
    ("mix", r"\bmix\b"),
    ("radio", r"\bradio\b|电台版|電台版"),
    ("edit", r"\bedit\b|剪辑版|剪輯版"),
    ("instrumental", r"\binstrumental\b|纯音乐(?:版)?|純音樂(?:版)?|无人声(?:版)?|無人聲(?:版)?"),
    ("karaoke", r"\bkaraoke\b|伴奏(?:版)?"),
    ("acappella", r"\ba\s*cappella\b|清唱(?:版)?|人声版|人聲版"),
    ("cover", r"\bcover\b|翻唱(?:版)?"),
    ("acoustic", r"\bacoustic\b|不插电(?:版)?|不插電(?:版)?"),
    ("piano", r"\bpiano\b|钢琴(?:版)?|鋼琴(?:版)?"),
    ("violin", r"\bviolin\b|小提琴(?:版)?"),
    ("guitar", r"\bguitar\b|吉他(?:版)?"),
    ("remaster", r"\bremaster(?:ed)?\b|重制版|重製版"),
    ("extended", r"\bextended\b|加长版|加長版"),
    ("demo", r"\bdemo\b|试听版|試聽版"),
    ("sped_up", r"\b(?:sped|speed)\s+up\b|加速版"),
    ("slowed", r"\bslowed\b|慢速版"),
    ("nightcore", r"\bnightcore\b"),
)


def _key(value):
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold().strip()
    text = text.replace("【", "[").replace("】", "]").replace("’", "'")
    text = " ".join(text.split())
    return re.sub(r"\s*([()\[\]])\s*", r"\1", text)


def _version(fragment):
    """A named mix stays distinct; translations/ordinary subtitles return None."""
    fragment = _key(fragment)
    remainder, kinds = fragment, []
    for kind, pattern in _VERSIONS:
        if kind == "live" and re.search(r"\blive\b", fragment):
            # 'Live Your Life' can be a translated song title, not a concert.
            if not (fragment == "live" or fragment.endswith(" live")
                    or re.search(r"\blive\s+(?:at|in|from|version|ver\.?|\d)", fragment)
                    or re.search(r"\d.*\blive\b", fragment)):
                pattern = r"现场(?:版)?|現場(?:版)?"
        if re.search(pattern, remainder):
            kinds.append(kind)
            remainder = re.sub(pattern, " ", remainder)
    generic_version = re.search(r"\b(?:version|ver)\.?\b|版", remainder)
    if not kinds and not generic_version:
        return None
    if not kinds:
        kinds.append("version")
    if "radio" in kinds and "edit" in kinds:
        kinds.remove("edit")  # Radio / Radio Edit are equivalent labels.
    remainder = re.sub(r"\b(?:version|ver)\.?\b|版本|版", "", remainder)
    # Keep producer names, years, languages and other real mix qualifiers.
    qualifier = re.sub(r"[\s\W_]+", "", remainder, flags=re.UNICODE)
    return (tuple(sorted(kinds)), qualifier)


def _title(value):
    normalized = _key(value)
    versions = set()

    def group(match):
        version = _version(match[1] if match[1] is not None else match[2])
        if version:
            versions.add(version)
        return " "

    base = _GROUP.sub(group, normalized)
    # Accept the common unbracketed 'Song - Live' notation, without treating
    # a song actually named 'Let Me Live' as an alternate recording.
    parts = re.split(r"\s+[-–—]\s+", base)
    if len(parts) > 1 and _version(parts[-1]):
        versions.add(_version(parts[-1]))
        base = " - ".join(parts[:-1])
    return _key(base) or normalized, frozenset(versions), normalized


def _artist_set(value):
    text = _key(value)
    return frozenset(re.sub(r"\s+", "", part) for part in _ARTISTS.split(text) if part.strip())


def _duration(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (OverflowError, ValueError):
        return None


def ranked_candidates(candidates, track):
    """Return original candidate dicts, best first, with no unrelated fallback.

    A candidate needs matching base title/declared alias, the same complete
    artist set and compatible explicit version labels. Ordinary parenthetical
    translations/descriptions are ignored. If both durations are valid, reject
    differences above max(8 s, 10% of track duration), capped at 30 s. Rank by
    duration difference, album match, exact displayed title, then input order.
    Without a phone duration, album/title/input order still select a best match.
    """
    title, versions, exact = _title(track.get("title"))
    artists = _artist_set(track.get("artist"))
    if not title or not artists:
        return []
    duration = _duration(track.get("durationMs"))
    album = _key(track.get("album"))
    ranked = []
    for order, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            continue
        provider, identifier = candidate.get("provider"), candidate.get("id")
        if (not isinstance(provider, str) or not provider.strip()
                or isinstance(identifier, bool) or not isinstance(identifier, (str, int))
                or not str(identifier).strip()):
            continue
        if _artist_set(candidate.get("artist")) != artists:
            continue
        base, candidate_versions, candidate_exact = _title(candidate.get("title"))
        if not base:
            continue
        names, exact_names = {base}, {candidate_exact}
        all_versions = set(candidate_versions)
        aliases = candidate.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        if not isinstance(aliases, (list, tuple)):
            aliases = []
        for alias in aliases:
            if not isinstance(alias, str) or not alias.strip():
                continue
            alias_base, alias_versions, alias_exact = _title(alias)
            standalone_version = _version(alias) if not alias_versions else None
            if standalone_version:
                all_versions.add(standalone_version)
            else:
                names.add(alias_base)
            all_versions.update(alias_versions)
            exact_names.update((alias_exact, _key(candidate_exact + "(" + alias + ")")))
        if title not in names or versions != frozenset(all_versions):
            continue
        candidate_duration = _duration(candidate.get("durationMs"))
        difference = 0
        if duration is not None:
            difference = abs(duration - candidate_duration) if candidate_duration is not None else math.inf
            tolerance = max(8000, min(30000, duration * 0.10))
            if candidate_duration is not None and difference > tolerance:
                continue
        score = (difference, -int(bool(album) and album == _key(candidate.get("album"))),
                 -int(exact in exact_names), order)
        ranked.append((score, (provider.strip(), str(identifier).strip()), candidate))
    result, seen = [], set()
    for _, identity, candidate in sorted(ranked, key=lambda row: row[0]):
        if identity not in seen:
            seen.add(identity)
            result.append(candidate)
    return result
