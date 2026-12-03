import csv
from dataclasses import dataclass, field
from pathlib import Path


def _split(v: str) -> list[str]:
    return [x.strip() for x in (v or "").split(";") if x.strip()]


@dataclass
class Channel:
    id: str
    name: str
    alt_names: list[str]
    network: str
    country: str
    categories: list[str]
    is_nsfw: bool
    closed: str
    replaced_by: str


@dataclass
class Feed:
    channel: str
    id: str
    name: str
    is_main: bool
    languages: list[str]
    format: str


@dataclass
class Database:
    channels: dict[str, Channel] = field(default_factory=dict)
    feeds: dict[tuple[str, str], Feed] = field(default_factory=dict)
    logos: dict[tuple[str, str], str] = field(default_factory=dict)
    blocklist: set[str] = field(default_factory=set)

    def logo(self, channel: str, feed: str) -> str:
        return self.logos.get((channel, feed)) or self.logos.get((channel, ""), "")

    def feed_languages(self, channel: str, feed: str) -> list[str]:
        f = self.feeds.get((channel, feed))
        if f:
            return f.languages
        mains = [f for (c, _), f in self.feeds.items() if c == channel and f.is_main]
        return mains[0].languages if mains else []


def _rows(path: Path):
    with path.open(encoding="utf-8", newline="") as fh:
        yield from csv.DictReader(fh)


def load(data_dir: Path) -> Database:
    db = Database()
    for r in _rows(data_dir / "channels.csv"):
        db.channels[r["id"]] = Channel(
            id=r["id"],
            name=r["name"],
            alt_names=_split(r["alt_names"]),
            network=r.get("network", ""),
            country=r["country"],
            categories=_split(r["categories"]),
            is_nsfw=r["is_nsfw"].upper() == "TRUE",
            closed=r.get("closed", ""),
            replaced_by=r.get("replaced_by", ""),
        )
    for r in _rows(data_dir / "feeds.csv"):
        db.feeds[(r["channel"], r["id"])] = Feed(
            channel=r["channel"],
            id=r["id"],
            name=r["name"],
            is_main=r["is_main"].upper() == "TRUE",
            languages=_split(r["languages"]),
            format=r.get("format", ""),
        )
    best: dict[tuple[str, str], tuple] = {}
    for r in _rows(data_dir / "logos.csv"):
        key = (r["channel"], r.get("feed", "") or "")
        try:
            width = int(r.get("width") or 0)
        except ValueError:
            width = 0
        score = (r.get("in_use", "").upper() == "TRUE", r.get("format", "").upper() in ("PNG", "SVG"), width)
        if key not in best or score > best[key][0]:
            best[key] = (score, r["url"])
    db.logos = {k: v[1] for k, v in best.items()}
    for r in _rows(data_dir / "blocklist.csv"):
        db.blocklist.add(r["channel"])
    return db
