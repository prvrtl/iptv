import asyncio
import json
import shutil

from .checker import DEFAULT_UA

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


async def ffprobe(url: str, ua: str | None, ref: str | None, timeout: float = 40) -> dict:
    exe = shutil.which("ffprobe")
    if not exe:
        return {"ok": False, "error": "ffprobe not installed"}
    args = [exe, "-v", "error", "-rw_timeout", "15000000", "-user_agent", ua or DEFAULT_UA]
    if ref:
        args += ["-headers", f"Referer: {ref}\r\n"]
    args += ["-select_streams", "v:0", "-show_entries",
             "stream=codec_name,profile,width,height,color_transfer,color_primaries,pix_fmt,r_frame_rate",
             "-of", "json", url]
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "error": "ffprobe timeout"}
    try:
        streams = json.loads(out or b"{}").get("streams", [])
    except json.JSONDecodeError:
        streams = []
    if not streams:
        return {"ok": False, "error": (err.decode(errors="replace").strip().splitlines() or ["no video stream"])[-1][:160]}
    v = streams[0]
    return {
        "ok": True,
        "codec": v.get("codec_name"),
        "profile": v.get("profile"),
        "width": v.get("width"),
        "height": v.get("height"),
        "fps": v.get("r_frame_rate"),
        "pix_fmt": v.get("pix_fmt"),
        "color_transfer": v.get("color_transfer"),
        "hdr": v.get("color_transfer") in HDR_TRANSFERS,
    }
