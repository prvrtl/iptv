import argparse
import asyncio
import csv
import json
import subprocess
import sys
import time
import tomllib
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from . import build as buildmod
from . import db as dbmod
from . import m3u
from .checker import check_all, stream_key
from .probe import ffprobe

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
STREAMS_DIR = REPO / "streams"
DB_DIR = ROOT / "sources" / "database"
CACHE = ROOT / "cache"
OUT = ROOT / "out"
STATUS_ORDER = {"ok": 0, "geo": 1, "timeout": 2, "dead": 3, "audio-only": 4}


def load_json(p: Path, default):
    return json.loads(p.read_text()) if p.exists() else default


def save_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(p)


def config() -> dict:
    return tomllib.loads((ROOT / "channels.toml").read_text())


def skey(s: dict) -> str:
    return stream_key(s["url"], s["vlcopt"].get("http-user-agent"), s["vlcopt"].get("http-referrer"))


def cmd_build(args) -> None:
    if not DB_DIR.exists():
        subprocess.run(["git", "clone", "--depth", "1", "https://github.com/iptv-org/database.git", str(DB_DIR)], check=True)
    elif args.update:
        subprocess.run(["git", "-C", str(DB_DIR), "pull", "--ff-only"], check=True)
    streams = m3u.parse_dir(STREAMS_DIR)
    db = dbmod.load(DB_DIR / "data")
    data, notes = buildmod.build(config(), db, streams)
    data["built_at"] = time.time()
    save_json(CACHE / "candidates.json", data)
    total = 0
    for g in data["groups"]:
        n = sum(len(c["streams"]) for c in g["channels"])
        total += n
        with_streams = sum(1 for c in g["channels"] if c["streams"])
        print(f"{g['title']:<18} {with_streams:>3}/{len(g['channels']):<3} channels, {n:>4} candidate streams")
    print(f"total: {total} candidate streams from {len(streams)} parsed")
    (CACHE / "build_notes.txt").write_text("\n".join(notes) + "\n")
    missing = [n for n in notes if "no candidate streams" in n]
    if missing:
        print("\nNo candidates:")
        for n in missing:
            print("  " + n)
    print(f"\nall notes: {CACHE / 'build_notes.txt'}")


def rank(s: dict, r: dict, p: dict | None = None) -> tuple:
    h = (p or {}).get("height") or r.get("height") or s.get("height") or 0
    return (h, r.get("bandwidth") or 0)


async def choose(channels: list[dict], results: dict, probes: dict, *, fresh: bool, ttl: float,
                 offline: bool = False) -> dict:
    sem = asyncio.Semaphore(8)
    finals: dict[str, dict] = {}
    now = time.time()

    async def probe(url: str, s: dict) -> dict:
        c = probes.get(url)
        if offline:
            return c or {"ok": False, "error": "not probed"}
        if c and not fresh and now - c.get("probed_at", 0) < ttl * 3600:
            return c
        async with sem:
            p = await ffprobe(url, s["vlcopt"].get("http-user-agent"), s["vlcopt"].get("http-referrer"))
        p["probed_at"] = time.time()
        probes[url] = p
        return p

    async def one(ch: dict):
        ok = [(s, results[skey(s)]) for s in ch["streams"] if results.get(skey(s), {}).get("status") == "ok"]
        ok.sort(key=lambda x: rank(*x), reverse=True)
        best = None
        tried = ok[:3]
        ps = await asyncio.gather(*(probe(r.get("variant_url") or s["url"], s) for s, r in tried))
        for (s, r), p in zip(tried, ps):
            if ch["min_height"]:
                h = p.get("height") if p.get("ok") else r.get("height")
                if not h or h < ch["min_height"]:
                    continue
            cand = (1 if p.get("ok") else 0, rank(s, r, p if p.get("ok") else None), s, r, p)
            if best is None or cand[:2] > best[:2]:
                best = cand
        if best:
            _, _, s, r, p = best
            finals[ch["key"]] = {"url": s["url"], "key": skey(s), "probe": p}

    await asyncio.gather(*(one(ch) for ch in channels))
    return finals


def cmd_check(args) -> None:
    cfg = config()["settings"]
    cands = load_json(CACHE / "candidates.json", None)
    if cands is None:
        sys.exit("run `iptv build` first")
    label = args.label
    rpath, ppath, fpath = CACHE / f"results.{label}.json", CACHE / f"probes.{label}.json", CACHE / f"final.{label}.json"
    results, probes = load_json(rpath, {}), load_json(ppath, {})
    channels = [c for g in cands["groups"] for c in g["channels"]]

    if label != "de" and not args.all:
        de_final = load_json(CACHE / "final.de.json", {})
        channels = [c for c in channels if c["key"] not in de_final]
        print(f"label {label}: checking {len(channels)} channels that do not work from DE (use --all for every channel)")

    seen, todo = set(), []
    for c in channels:
        for s in c["streams"]:
            if skey(s) not in seen:
                seen.add(skey(s))
                todo.append(s)

    t0 = time.time()

    def progress(done, total, s, r):
        if done % 25 == 0 or done == total:
            print(f"  {done}/{total} checked ({time.time() - t0:.0f}s)", flush=True)
        if done % 100 == 0:
            save_json(rpath, results)

    print(f"{len(todo)} streams, cache {rpath.name}")
    if not args.cached_only:
        asyncio.run(check_all(todo, results, concurrency=cfg["concurrency"], per_host=cfg["per_host"],
                              timeout=cfg["timeout"], ttl_hours=cfg["cache_ttl_hours"], fresh=args.fresh, progress=progress))
    save_json(rpath, results)
    counts = Counter(results.get(skey(s), {}).get("status", "unchecked") for s in todo)
    print("stream status:", dict(counts))

    print("ffprobe on the best candidates")
    finals = asyncio.run(choose(channels, results, probes, fresh=args.fresh, ttl=cfg["cache_ttl_hours"],
                               offline=args.cached_only))
    save_json(ppath, probes)
    save_json(fpath, finals)
    print(f"working channels ({label}): {len(finals)}/{len(channels)}")


def esc(v: str) -> str:
    return (v or "").replace('"', "'")


def entry_lines(ch: dict, s: dict, group: str, name: str) -> list[str]:
    lines = [f'#EXTINF:-1 tvg-id="{esc(s["tvg_id"])}" tvg-name="{esc(name)}" tvg-logo="{esc(ch["logo"])}" '
             f'group-title="{esc(group)}",{name}']
    lines += [f"#EXTVLCOPT:{k}={v}" for k, v in s["vlcopt"].items()]
    lines += [f"#KODIPROP:{p}" for p in s["kodiprop"]]
    lines.append(s["url"])
    return lines


def region(s: dict, ch: dict) -> str:
    r = s["source"].split(".")[0].split("_")[0]
    return r if len(r) == 2 else (ch.get("country") or "").lower()


def cmd_export(args) -> None:
    cands = load_json(CACHE / "candidates.json", None)
    if cands is None:
        sys.exit("run `iptv build` and `iptv check` first")
    labels = ["de"] + sorted(p.name.split(".")[1] for p in CACHE.glob("results.*.json") if p.name.split(".")[1] != "de")
    if "us" not in labels:
        labels.append("us")
    res = {lb: load_json(CACHE / f"results.{lb}.json", {}) for lb in labels}
    fin = {lb: load_json(CACHE / f"final.{lb}.json", {}) for lb in labels}
    lists = {lb: ["#EXTM3U"] for lb in labels}
    rows, summary = [], []

    for g in cands["groups"]:
        live, vpn, missing = [], [], []
        for ch in g["channels"]:
            by_key = {skey(s): s for s in ch["streams"]}
            de_status = sorted((res["de"].get(k, {}).get("status", "unchecked") for k in by_key),
                               key=lambda x: STATUS_ORDER.get(x, 9))
            status = de_status[0] if de_status else "no-candidates"
            label = next((lb for lb in labels if ch["key"] in fin[lb]), "")
            f = fin[label][ch["key"]] if label else None
            s = by_key.get(f["key"]) if f else None
            r = res[label].get(f["key"], {}) if f else {}
            p = f["probe"] if f else {}
            name, note = ch["name"], ""
            if s and label == "de":
                lists["de"] += entry_lines(ch, s, g["title"], name)
                status = "ok"
                live.append(name)
            elif s:
                lists[label] += entry_lines(ch, s, g["title"], f"{name} [{label.upper()}]")
                status = f"ok-{label}"
                vpn.append(f"{name} [{label.upper()}]")
            else:
                geo = [x for k, x in by_key.items() if res["de"].get(k, {}).get("status") == "geo"]
                blocked = [x for x in geo if res.get(region(x, ch), {}).get(skey(x), {}).get("status") == "geo"]
                geo = [x for x in geo if x not in blocked]
                regions = sorted({region(x, ch) for x in geo})
                if blocked and not geo:
                    note = "403 from DE and from " + ",".join(sorted({region(x, ch).upper() for x in blocked}))
                us_geo = [x for x in geo if region(x, ch) == "us" and skey(x) not in res["us"]
                          and (x.get("height") or 0) >= ch["min_height"]]
                if us_geo:
                    s = max(us_geo, key=lambda x: x.get("height") or 0)
                    r = res["de"].get(skey(s), {})
                    lists["us"] += entry_lines(ch, s, g["title"], f"{name} [US]")
                    status, label, note = "geo-de, us-untested", "us?", "403/451 from DE"
                    vpn.append(f"{name} [US, не перевірено]")
                else:
                    if blocked and not geo:
                        status = "blocked"
                    elif geo:
                        note = "403/451 from DE; likely region: " + ",".join(regions)
                    elif ch["min_height"] and any(res["de"].get(k, {}).get("status") == "ok" for k in by_key):
                        status, note = "below-min", "works but below 2160p"
                    missing.append(name + (f" (geo {','.join(regions)})" if geo else f" (403 і з {','.join(sorted({region(x, ch).upper() for x in blocked}))})" if blocked else ""))
            height = (p.get("height") if p.get("ok") else None) or r.get("height")
            width = (p.get("width") if p.get("ok") else None) or r.get("width")
            rows.append({
                "channel": name, "group": g["title"], "status": status, "via": label,
                "resolution": f"{width}x{height}" if width and height else (f"{height}p" if height else ""),
                "bitrate_kbps": round(r["bandwidth"] / 1000) if r.get("bandwidth") else "",
                "codec": p.get("codec", "") if p.get("ok") else "",
                "hdr": "yes" if p.get("hdr") else "",
                "host": urlsplit(s["url"]).hostname if s else "",
                "streams_checked": len(by_key),
                "tvg_id": s["tvg_id"] if s else ch["key"],
                "url": s["url"] if s else "",
                "note": note or ("ffprobe failed: " + p.get("error", "")[:80] if f and not p.get("ok") else ""),
            })
        summary.append((g["title"], live, vpn, missing))

    OUT.mkdir(exist_ok=True)
    written = []
    for lb, lines in lists.items():
        path = OUT / ("playlist.m3u" if lb == "de" else f"playlist_{lb}_vpn.m3u")
        if len(lines) == 1 and lb not in ("de", "us"):
            path.unlink(missing_ok=True)
            continue
        path.write_text("\n".join(lines) + "\n")
        written.append(path.name)
    with (OUT / "report.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    for title, live, vpn, missing in summary:
        print(f"\n{title}: {len(live)} live, {len(vpn)} via VPN, {len(missing)} missing")
        if vpn:
            print("  VPN: " + ", ".join(vpn))
        if missing:
            print("  missing: " + ", ".join(missing))
    print(f"\nwrote {', '.join(written)}, report.csv in {OUT}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="iptv")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="collect candidate streams")
    b.add_argument("--update", action="store_true", help="git pull the database first")
    c = sub.add_parser("check", help="test candidate streams")
    c.add_argument("--label", default="de", help="network location label (de, us)")
    c.add_argument("--fresh", action="store_true", help="ignore the cache")
    c.add_argument("--all", action="store_true", help="with a non-de label: check every channel")
    c.add_argument("--cached-only", action="store_true", help="no network: pick from cached results")
    sub.add_parser("export", help="write playlists and report")
    args = ap.parse_args()
    {"build": cmd_build, "check": cmd_check, "export": cmd_export}[args.cmd](args)


if __name__ == "__main__":
    main()
