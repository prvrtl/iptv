import re
from dataclasses import dataclass, field

from .db import Database
from .m3u import Stream

FOURK_RE = re.compile(r"(2160p|\b4K\b|\bUHD\b)", re.I)


def norm(s: str) -> str:
    return re.sub(r"[^0-9a-zа-яіїєґ+]", "", s.lower())


@dataclass
class Entry:
    key: str
    name: str
    group: str
    ids: list[str] = field(default_factory=list)
    prefix: str = ""
    names: list[str] = field(default_factory=list)
    langs: list[str] = field(default_factory=list)
    feeds: list[str] = field(default_factory=list)
    exclude_feeds: list[str] = field(default_factory=list)
    min_height: int = 0
    scanned: bool = False


def _entry(raw, group: dict) -> Entry:
    if isinstance(raw, str):
        raw = {"id": raw}
    ids = raw.get("id", [])
    ids = [ids] if isinstance(ids, str) else list(ids)
    key = ids[0] if ids else (raw.get("prefix") or norm(raw.get("name", "") or raw["names"][0]))
    return Entry(
        key=key,
        name=raw.get("name", ""),
        group=group["title"],
        ids=ids,
        prefix=raw.get("prefix", ""),
        names=list(raw.get("names", [])),
        langs=list(raw.get("langs", [])),
        feeds=list(raw.get("feeds", [])),
        exclude_feeds=list(raw.get("exclude_feeds", [])),
        min_height=int(raw.get("min_height", group.get("min_height", 0))),
    )


def _matches(e: Entry, s: Stream) -> bool:
    if s.channel:
        if not (s.channel in e.ids or (e.prefix and s.channel.startswith(e.prefix))):
            return False
    else:
        if not e.names or norm(s.name) not in {norm(n) for n in e.names}:
            return False
    if e.feeds and s.feed not in e.feeds:
        return False
    if s.feed and s.feed in e.exclude_feeds:
        return False
    return True


def channel_problem(db: Database, settings: dict, s: Stream, strict: bool) -> str | None:
    if not s.channel:
        return None
    if s.channel in db.blocklist:
        return "blocklist"
    ch = db.channels.get(s.channel)
    if ch is None:
        return None
    if ch.is_nsfw:
        return "nsfw"
    if ch.closed:
        return "closed"
    if ch.country in settings["exclude_countries"]:
        return f"country {ch.country}"
    langs = db.feed_languages(s.channel, s.feed)
    if langs and set(langs) == {"rus"}:
        return "russian-only feed"
    if strict and set(ch.categories) & set(settings["exclude_categories"]):
        return "category " + ",".join(sorted(set(ch.categories) & set(settings["exclude_categories"])))
    return None


def is_4k_candidate(db: Database, s: Stream) -> bool:
    if s.height and s.height >= 2160:
        return True
    if FOURK_RE.search(s.title) or FOURK_RE.search(s.feed):
        return True
    f = db.feeds.get((s.channel, s.feed))
    return bool(f and f.format.startswith("2160"))


def build(config: dict, db: Database, streams: list[Stream]) -> tuple[dict, list[str]]:
    settings = config["settings"]
    notes: list[str] = []
    groups_out = []
    used: set[tuple[str, str]] = set()
    keys: set[str] = set()

    for g in config["group"]:
        entries = [_entry(r, g) for r in g.get("channels", [])]
        if g.get("scan"):
            listed = {i for e in entries for i in e.ids} | {norm(n) for e in entries for n in e.names}
            scan_langs = set(g.get("scan_langs", []))
            found: dict[str, Entry] = {}
            for s in streams:
                if not is_4k_candidate(db, s):
                    continue
                if s.channel in listed or (not s.channel and norm(s.name) in listed):
                    continue
                why = channel_problem(db, settings, s, strict=True)
                if not why and s.channel in g.get("scan_exclude", []):
                    why = "scan_exclude"
                if not why and not s.channel and not s.name.isascii():
                    why = "untagged, non-latin name"
                langs = set(db.feed_languages(s.channel, s.feed)) if s.channel else set()
                if not why and scan_langs and langs and not (langs & scan_langs):
                    why = "language " + ",".join(sorted(langs))
                if why:
                    notes.append(f"4K scan skipped: {s.title} [{s.tvg_id or 'no id'}]: {why}")
                    continue
                key = s.tvg_id or norm(s.name)
                if key not in found:
                    found[key] = Entry(
                        key=key, name=s.name, group=g["title"],
                        ids=[s.channel] if s.channel else [],
                        names=[] if s.channel else [s.name],
                        feeds=[s.feed] if s.channel else [],
                        min_height=int(g.get("min_height", 0)), scanned=True,
                    )
            entries += found.values()

        chans = []
        for e in entries:
            if e.key in keys:
                e.key = f"{e.key}@{'+'.join(e.feeds)}" if e.feeds else f"{e.key}#{g['title']}"
            keys.add(e.key)
            cands, dropped = [], []
            for s in streams:
                if not _matches(e, s):
                    continue
                why = channel_problem(db, settings, s, strict=e.scanned)
                if not why and e.langs and s.channel:
                    langs = db.feed_languages(s.channel, s.feed)
                    if langs and not set(langs) & set(e.langs):
                        why = "language " + ",".join(langs)
                if not why and e.min_height and not is_4k_candidate(db, s):
                    why = "not 4K"
                if why:
                    dropped.append(f"{s.tvg_id or s.name}: {why}")
                    continue
                if (g["title"], s.url) in used:
                    continue
                used.add((g["title"], s.url))
                cands.append(s)
            ch = db.channels.get(e.ids[0]) if e.ids else None
            name = e.name or (ch.name if ch else e.key)
            logo = ""
            for s in cands:
                logo = db.logo(s.channel, s.feed) if s.channel else ""
                if logo:
                    break
            if not logo and e.ids:
                logo = db.logo(e.ids[0], "")
            chans.append({
                "key": e.key,
                "name": name,
                "country": ch.country if ch else "",
                "min_height": e.min_height,
                "scanned": e.scanned,
                "logo": logo,
                "streams": [s.to_dict() for s in cands],
                "dropped": dropped,
            })
            if not cands:
                notes.append(f"{g['title']} / {name}: no candidate streams" + (f" ({'; '.join(sorted(set(dropped))[:4])})" if dropped else ""))
        groups_out.append({"title": g["title"], "channels": chans})
    return {"groups": groups_out}, notes
