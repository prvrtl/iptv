import asyncio
import hashlib
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)
RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
BW_RE = re.compile(r"(?<![-A-Z])BANDWIDTH=(\d+)")
MPD_REP_RE = re.compile(r"<Representation\b[^>]*>", re.I)
GEO_CODES = {403, 451}
PLAYLIST_LIMIT = 2_000_000
SEGMENT_LIMIT = 128_000


def stream_key(url: str, ua: str | None, ref: str | None) -> str:
    return hashlib.sha1(f"{url}\n{ua or ''}\n{ref or ''}".encode()).hexdigest()[:16]


class Fail(Exception):
    def __init__(self, status: str, reason: str, http: int | None = None):
        super().__init__(reason)
        self.status, self.reason, self.http = status, reason, http


async def _get(client: httpx.AsyncClient, url: str, headers: dict, limit: int) -> tuple[httpx.Response, bytes]:
    try:
        async with client.stream("GET", url, headers=headers) as r:
            if r.status_code in GEO_CODES:
                raise Fail("geo", f"HTTP {r.status_code}", r.status_code)
            if r.status_code >= 400:
                raise Fail("dead", f"HTTP {r.status_code}", r.status_code)
            ctype = r.headers.get("content-type", "").lower()
            if ctype.startswith(("audio/", "video/")) and "mpegurl" not in ctype:
                limit = min(limit, SEGMENT_LIMIT)
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) >= limit:
                    break
            return r, bytes(buf)
    except httpx.TimeoutException as e:
        raise Fail("timeout", type(e).__name__) from e
    except httpx.HTTPError as e:
        raise Fail("dead", f"{type(e).__name__}: {str(e)[:80]}") from e


def _text(body: bytes) -> str:
    return body.decode("utf-8", errors="replace").lstrip("﻿ \r\n\t")


def parse_master(text: str, base: str) -> list[dict]:
    lines = [l.strip() for l in text.splitlines()]
    out = []
    for i, l in enumerate(lines):
        if not l.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
        if not uri:
            continue
        res, bw = RES_RE.search(l), BW_RE.search(l)
        out.append({
            "width": int(res.group(1)) if res else None,
            "height": int(res.group(2)) if res else None,
            "bandwidth": int(bw.group(1)) if bw else None,
            "url": urljoin(base, uri),
        })
    return out


def _segments(text: str, base: str) -> list[str]:
    return [urljoin(base, l.strip()) for l in text.splitlines() if l.strip() and not l.startswith("#")]


async def _check_media(client, url: str, text: str | None, headers: dict) -> str:
    if text is None:
        r, body = await _get(client, url, headers, PLAYLIST_LIMIT)
        url, text = str(r.url), _text(body)
    if not text.startswith("#EXTM3U"):
        raise Fail("dead", "media playlist is not #EXTM3U")
    if "#EXT-X-STREAM-INF" in text:
        variants = parse_master(text, url)
        if not variants:
            raise Fail("dead", "nested master without variants")
        return await _check_media(client, variants[0]["url"], None, headers)
    segs = _segments(text, url)
    if "#EXTINF" not in text or not segs:
        raise Fail("dead", "media playlist has no segments")
    seg = segs[-3] if len(segs) >= 3 else segs[-1]
    _, data = await _get(client, seg, headers, SEGMENT_LIMIT)
    if not data:
        raise Fail("dead", "empty segment")
    return url


async def probe_http(client: httpx.AsyncClient, url: str, ua: str | None, ref: str | None) -> dict:
    headers = {"User-Agent": ua or DEFAULT_UA}
    if ref:
        headers["Referer"] = ref
    res: dict = {"status": "dead", "reason": "", "http": None, "kind": "", "height": None, "width": None,
                 "bandwidth": None, "max_height": None, "variant_url": url, "variants": 0}
    try:
        r, body = await _get(client, url, headers, PLAYLIST_LIMIT)
        res["http"] = r.status_code
        base = str(r.url)
        text = _text(body)
        ctype = r.headers.get("content-type", "")
        if text.startswith("#EXTM3U"):
            res["kind"] = "hls"
            variants = parse_master(text, base)
            res["variants"] = len(variants)
            if variants:
                heights = [v["height"] for v in variants if v["height"]]
                res["max_height"] = max(heights) if heights else None
                variants.sort(key=lambda v: (v["height"] or 0, v["bandwidth"] or 0), reverse=True)
                last: Fail | None = None
                for v in variants[:3]:
                    try:
                        res["variant_url"] = await _check_media(client, v["url"], None, headers)
                        res.update(height=v["height"], width=v["width"], bandwidth=v["bandwidth"],
                                   status="ok", reason="")
                        return res
                    except Fail as e:
                        last = e
                raise last or Fail("dead", "no working variant")
            res["variant_url"] = await _check_media(client, base, text, headers)
            res.update(status="ok", reason="media playlist (no master)")
            return res
        if "<MPD" in text[:4000]:
            res["kind"] = "dash"
            best = (0, 0, 0)
            for tag in MPD_REP_RE.findall(text):
                h = re.search(r'\bheight="(\d+)"', tag)
                w = re.search(r'\bwidth="(\d+)"', tag)
                b = re.search(r'\bbandwidth="(\d+)"', tag)
                if h:
                    best = max(best, (int(h.group(1)), int(b.group(1)) if b else 0, int(w.group(1)) if w else 0))
            if best[0]:
                res.update(height=best[0], max_height=best[0], bandwidth=best[1] or None, width=best[2] or None)
            res.update(status="ok", reason="dash manifest (segments not tested)")
            return res
        if ctype.startswith("audio/") or (body[:3] == b"ID3" and "mpegurl" not in ctype):
            raise Fail("audio-only", f"audio stream ({ctype or 'mp3'})")
        if body[:1] == b"\x47" or ctype.startswith(("video/", "application/octet-stream")):
            res.update(kind="ts", status="ok", reason=f"direct {ctype or 'binary'}")
            return res
        raise Fail("dead", f"not a playlist ({ctype or 'unknown type'})")
    except Fail as e:
        res.update(status=e.status, reason=e.reason)
        if e.http:
            res["http"] = e.http
        return res


async def check_all(streams: list[dict], cache: dict, *, concurrency: int, per_host: int,
                    timeout: float, ttl_hours: float, fresh: bool, progress=None) -> dict:
    now = time.time()
    todo = []
    for s in streams:
        k = stream_key(s["url"], s["vlcopt"].get("http-user-agent"), s["vlcopt"].get("http-referrer"))
        c = cache.get(k)
        if not fresh and c and now - c.get("checked_at", 0) < ttl_hours * 3600:
            continue
        todo.append((k, s))
    sem = asyncio.Semaphore(concurrency)
    host_sems: dict[str, asyncio.Semaphore] = {}
    done = 0
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(timeout), limits=limits) as client:
        async def one(k: str, s: dict):
            nonlocal done
            host = urlsplit(s["url"]).hostname or ""
            hs = host_sems.setdefault(host, asyncio.Semaphore(per_host))
            async with sem, hs:
                try:
                    r = await asyncio.wait_for(
                        probe_http(client, s["url"], s["vlcopt"].get("http-user-agent"), s["vlcopt"].get("http-referrer")),
                        timeout * 4,
                    )
                except asyncio.TimeoutError:
                    r = {"status": "timeout", "reason": "overall timeout"}
                except Exception as e:
                    r = {"status": "dead", "reason": f"{type(e).__name__}: {e}"[:120]}
            r["checked_at"] = time.time()
            r["url"] = s["url"]
            cache[k] = r
            done += 1
            if progress:
                progress(done, len(todo), s, r)
        await asyncio.gather(*(one(k, s) for k, s in todo))
    return cache
