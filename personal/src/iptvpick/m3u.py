import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

EXTINF_RE = re.compile(r"^#EXTINF:(-?\d+)\s*(.*?),(.*)$")
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
QUALITY_RE = re.compile(r"\((\d{3,4})[pi]\)")
TAGS_RE = re.compile(r"\[([^\]]+)\]")


@dataclass
class Stream:
    url: str
    tvg_id: str
    channel: str
    feed: str
    title: str
    name: str
    height: int | None
    geo_blocked: bool
    not_24_7: bool
    vlcopt: dict[str, str] = field(default_factory=dict)
    kodiprop: list[str] = field(default_factory=list)
    source: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def parse_title(title: str) -> tuple[str, int | None, bool, bool]:
    height = None
    m = QUALITY_RE.search(title)
    if m:
        height = int(m.group(1))
    tags: list[str] = []
    for t in TAGS_RE.findall(title):
        tags += [x.strip().lower() for x in t.split(";")]
    name = TAGS_RE.sub("", QUALITY_RE.sub("", title)).strip()
    name = re.sub(r"\s{2,}", " ", name)
    return name, height, "geo-blocked" in tags, "not 24/7" in tags


def parse_file(path: Path) -> list[Stream]:
    out: list[Stream] = []
    pending: dict | None = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#EXTM3U"):
            continue
        if line.startswith("#EXTINF"):
            m = EXTINF_RE.match(line)
            if not m:
                pending = None
                continue
            attrs = dict(ATTR_RE.findall(m.group(2)))
            pending = {"attrs": attrs, "title": m.group(3).strip(), "vlcopt": {}, "kodiprop": []}
        elif line.startswith("#EXTVLCOPT:") and pending is not None:
            k, _, v = line[len("#EXTVLCOPT:"):].partition("=")
            pending["vlcopt"][k.strip()] = v.strip()
        elif line.startswith("#KODIPROP:") and pending is not None:
            pending["kodiprop"].append(line[len("#KODIPROP:"):])
        elif line.startswith("#"):
            continue
        elif pending is not None:
            tvg_id = pending["attrs"].get("tvg-id", "")
            channel, _, feed = tvg_id.partition("@")
            name, height, geo, not247 = parse_title(pending["title"])
            out.append(
                Stream(
                    url=line,
                    tvg_id=tvg_id,
                    channel=channel,
                    feed=feed,
                    title=pending["title"],
                    name=name,
                    height=height,
                    geo_blocked=geo,
                    not_24_7=not247,
                    vlcopt=pending["vlcopt"],
                    kodiprop=pending["kodiprop"],
                    source=path.name,
                )
            )
            pending = None
    return out


def parse_dir(streams_dir: Path) -> list[Stream]:
    out: list[Stream] = []
    for p in sorted(streams_dir.glob("*.m3u")):
        out += parse_file(p)
    return out
