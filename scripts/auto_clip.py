#!/usr/bin/env python3
"""ClipForge server auto-clip driver (runs inside GitHub Actions).

Downloads a YouTube video (VOD or live stream), finds the loudest
moments from the audio, and cuts vertical 1080x1920 MP4 clips.

Only the standard library + yt-dlp + ffmpeg are used. No API keys,
no paid services. On failure it writes clips/error.txt with a plain
message and exits non-zero, so the workflow can report the error
back through the release instead of failing silently.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
import struct
import subprocess
import sys

# YouTube blocks plain yt-dlp requests from datacenter IPs
# ("Sign in to confirm you're not a bot"). Keep the highest-signal
# player clients so fallback fails fast instead of stalling for 50s.
YT_CLIENT_COMBOS = [
    ["youtube:player_client=web_safari"],
    ["youtube:player_client=mweb"],
    ["youtube:player_client=tv"],
    ["youtube:player_client=android_vr"],
    ["youtube:player_client=ios"],
    ["youtube:player_client=web"],
]
_WORKING_COMBO = None
BASE_YTDLP_ARGS = [
    "--no-playlist",
    "--no-warnings",
    "--socket-timeout", "10",
    "--retries", "1",
    "--fragment-retries", "2",
]


def _extractor_args(combo):
    out = []
    for item in combo:
        out += ["--extractor-args", item]
    return out


def _combo_label(combo):
    return " + ".join(combo)


def _combos_to_try():
    # Try the cached working combo first, then every combo in order.
    if _WORKING_COMBO is not None:
        return [_WORKING_COMBO] + [c for c in YT_CLIENT_COMBOS if c != _WORKING_COMBO]
    return list(YT_CLIENT_COMBOS)


def ytdlp_check_output(args, cookies):
    """Run yt-dlp (output-capturing call) trying each player-client
    combo until one succeeds. Returns stdout text. Raises
    CalledProcessError if every combo fails. Caches the working
    combo for later calls."""
    global _WORKING_COMBO
    last_err = None
    for combo in _combos_to_try():
        cmd = ["yt-dlp"] + BASE_YTDLP_ARGS + _extractor_args(combo) + cookies + args
        log("$ " + " ".join(cmd))
        try:
            out = subprocess.check_output(cmd, text=True)
        except subprocess.CalledProcessError as e:
            last_err = e
            log("player client failed: " + _combo_label(combo))
            continue
        _WORKING_COMBO = combo
        log("player client OK: " + _combo_label(combo))
        return out
    raise last_err


def ytdlp_run(args, cookies):
    """Same as ytdlp_check_output but for download calls that need no
    captured output. Raises CalledProcessError if every combo fails."""
    global _WORKING_COMBO
    last_err = None
    for combo in _combos_to_try():
        cmd = ["yt-dlp"] + BASE_YTDLP_ARGS + _extractor_args(combo) + cookies + args
        log("$ " + " ".join(cmd))
        try:
            subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as e:
            last_err = e
            log("player client failed: " + _combo_label(combo))
            continue
        _WORKING_COMBO = combo
        log("player client OK: " + _combo_label(combo))
        return
    raise last_err


def cookies_args(path):
    if path and os.path.isfile(path):
        log("Using YouTube cookies file: " + path)
        return ["--cookies", path]
    return []


YOUTUBE_RE = re.compile(r"^https?://(www\.|m\.)?(youtube\.com|youtu\.be)/")


def log(msg):
    print("[auto-clip] " + msg, flush=True)


def run(cmd):
    log("$ " + " ".join(cmd))
    subprocess.run(cmd, check=True)


def fail(outdir, msg):
    """Write a plain-language error file and exit non-zero."""
    log("ERROR: " + msg)
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, "error.txt"), "w", encoding="utf-8") as f:
        f.write(msg + "\n")
    sys.exit(1)


def per_second_energy(audio_path):
    """Stream the audio as 8 kHz mono floats and return per-second RMS."""
    cmd = ["ffmpeg", "-v", "error", "-i", audio_path, "-vn",
           "-af", "aresample=8000,pan=mono|c0=0.5*c0+0.5*c1",
           "-f", "f32le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    sq = []
    n = []
    idx = 0
    buf = b""
    while True:
        chunk = proc.stdout.read(1 << 16)
        if not chunk:
            break
        data = buf + chunk
        nf = len(data) // 4
        vals = struct.unpack("<%df" % nf, data[:nf * 4])
        buf = data[nf * 4:]
        for v in vals:
            s = idx // 8000
            while len(sq) <= s:
                sq.append(0.0)
                n.append(0)
            sq[s] += v * v
            n[s] += 1
            idx += 1
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg could not decode the audio")
    return [math.sqrt(sq[i] / n[i]) if n[i] else 0.0 for i in range(len(sq))]


def smooth3(x):
    out = []
    for i in range(len(x)):
        a = x[i - 1] if i > 0 else x[i]
        b = x[i]
        c = x[i + 1] if i + 1 < len(x) else x[i]
        out.append((a + b + c) / 3.0)
    return out


def pick_windows(energy, clip_len, count):
    """Pick the loudest non-overlapping windows."""
    dur = len(energy)
    if dur <= 0:
        return []
    if dur <= clip_len:
        return [(0, dur)]
    e = smooth3(energy)
    gmax = max(e) or 1.0
    pref = [0.0]
    for v in e:
        pref.append(pref[-1] + v)

    def local_mean(t, half=90):
        a = max(0, t - half)
        b = min(dur, t + half + 1)
        return (pref[b] - pref[a]) / (b - a)

    def window_for(t):
        s = t - clip_len // 2
        s = max(0, min(dur - clip_len, s))
        return (s, s + clip_len)

    chosen = []

    def overlaps(w):
        return any(not (w[1] <= c[0] or w[0] >= c[1]) for c in chosen)

    for mult, frac in ((1.35, 0.18), (1.20, 0.10), (0.0, 0.0)):
        cands = []
        for t in range(dur):
            thr = max(local_mean(t) * mult, gmax * frac) if mult else 0.0
            if e[t] >= thr:
                cands.append((e[t], t))
        cands.sort(reverse=True)
        for _, t in cands:
            if len(chosen) >= count:
                break
            w = window_for(t)
            if not overlaps(w):
                chosen.append(w)
        if len(chosen) >= count:
            break
    if len(chosen) < count:
        for k in range(count * 4):
            if len(chosen) >= count:
                break
            centre = int((k + 0.5) * dur / (count * 4))
            s = max(0, min(dur - clip_len, centre - clip_len // 2))
            w = (s, s + clip_len)
            if not overlaps(w):
                chosen.append(w)
    chosen.sort()
    return chosen[:count]


def extract_stream_urls(info):
    """Return (vurl, aurl) from yt-dlp -j metadata if available."""
    req = info.get("requested_formats") or []
    if len(req) >= 2 and req[0].get("url") and req[1].get("url"):
        return req[0]["url"], req[1]["url"]
    if len(req) == 1 and req[0].get("url"):
        return req[0]["url"], req[0]["url"]
    if info.get("url"):
        return info["url"], info["url"]
    return None, None


def cut_from_urls(vurl, aurl, start, length, out):
    """Cut one vertical clip from direct stream URLs (VOD path)."""
    pre = max(0, start - 3)
    outseek = start - pre
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-ss", str(pre), "-i", vurl]
    if aurl and aurl != vurl:
        cmd += ["-ss", str(pre), "-i", aurl]
    if outseek > 0:
        cmd += ["-ss", str(outseek)]
    cmd += ["-t", str(length),
            "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
            "-c:v", "libx264", "-preset", "superfast", "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]
    run(cmd)


def cut_from_file(path, start, length, out):
    """Cut one vertical clip from a local file (live-stream path)."""
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-ss", str(start), "-i", path,
           "-t", str(length),
           "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
           "-c:v", "libx264", "-preset", "superfast", "-crf", "18",
           "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k",
           "-movflags", "+faststart", out]
    run(cmd)


def capture_live_edge(url, ck, seconds=120):
    """Fallback for live streams without DVR: grab a short live-edge capture."""
    urls = ytdlp_check_output(
        ["-g", "-f", "b[height<=720]/bv*[height<=720]+ba/b", url], ck
    ).strip().splitlines()
    vurl = urls[0]
    aurl = urls[1] if len(urls) > 1 else urls[0]
    cmd = ["ffmpeg", "-y", "-v", "error", "-rw_timeout", "15000000", "-t", str(seconds), "-i", vurl]
    if aurl != vurl:
        cmd += ["-rw_timeout", "15000000", "-t", str(seconds), "-i", aurl]
    cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-shortest", "live.mp4"]
    run(cmd)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--job-id", required=True)
    ap.add_argument("--clip-length", type=int, default=30)
    ap.add_argument("--count", type=int, default=3)
    ap.add_argument("--out", default="clips")
    ap.add_argument("--cookies", default="cookies.txt")
    args = ap.parse_args()

    clip_len = max(5, min(600, args.clip_length))
    count = max(1, min(5, args.count))
    outdir = args.out
    os.makedirs(outdir, exist_ok=True)

    if not YOUTUBE_RE.match(args.url):
        fail(outdir, "Not a YouTube link: " + args.url[:120])

    ck = cookies_args(args.cookies)

    try:
        info = json.loads(ytdlp_check_output(
            ["-j", "--skip-download",
             "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
             args.url], ck))
    except subprocess.CalledProcessError:
        fail(outdir, "Could not read this YouTube link (yt-dlp failed — the video "
                     "may be private, removed, or YouTube is blocking downloads "
                     "right now). Try again later, or use the video file instead.")
    title = info.get("title", "") or ""
    is_live = bool(info.get("is_live"))
    live_note = ""
    local_video = None
    audio_path = None

    if is_live:
        # Cap live-stream downloads to 10 minutes (instead of 2 hours)
        # with concurrent fragments so live links finish quickly.
        log("Live stream detected — capturing up to 10 minutes for fast clipping")
        try:
            ytdlp_run(["--live-from-start",
                       "--download-sections", "*00:00:00-00:10:00",
                       "--concurrent-fragments", "8",
                       "-f", "bv*[height<=720]+ba/b[height<=720]/b",
                       "--merge-output-format", "mp4",
                       "-o", "live.mp4", args.url], ck)
            live_note = "Live stream: first 10 minutes from stream start were used."
        except subprocess.CalledProcessError:
            log("DVR live-from-start failed — falling back to 2-minute live-edge capture")
            if os.path.exists("live.mp4"):
                os.remove("live.mp4")
            try:
                capture_live_edge(args.url, ck, seconds=120)
                live_note = "Live stream: 2-minute live capture was used."
            except Exception:
                fail(outdir, "Could not download the live stream (YouTube may be "
                             "blocking downloads right now). Try again later, or "
                             "use the video file instead.")
        local_video = "live.mp4"
        audio_path = "live.mp4"
    else:
        log("Downloading audio only for analysis")
        try:
            ytdlp_run(["-f", "ba[abr<=48]/ba",
                       "--concurrent-fragments", "4",
                       "-o", "audio.%(ext)s", args.url], ck)
        except subprocess.CalledProcessError:
            fail(outdir, "Could not download this video's audio (yt-dlp failed — "
                         "YouTube may be blocking downloads right now). Try "
                         "again later, or use the video file instead.")
        audio_path = next((f for f in os.listdir(".")
                           if f.startswith("audio.")), None)
        if not audio_path:
            fail(outdir, "Audio download produced no file.")

    try:
        energy = per_second_energy(audio_path)
    except RuntimeError:
        fail(outdir, "No audio found in this video.")
    if not energy:
        fail(outdir, "No audio found in this video.")
    dur = len(energy)
    log("Audio analysed: %d seconds" % dur)

    windows = pick_windows(energy, clip_len, count)
    if not windows:
        fail(outdir, "No moments found in this video.")
    log("Windows: %s" % (windows,))

    gmax = max(energy) or 1.0
    moments = []
    clips_meta = []
    if is_live:
        with ThreadPoolExecutor(max_workers=min(3, len(windows))) as pool:
            futs = [
                pool.submit(cut_from_file, local_video, s, clip_len,
                            os.path.join(outdir, "clip-%d.mp4" % i))
                for i, (s, e) in enumerate(windows, 1)
            ]
            for f in futs:
                f.result()
    else:
        vurl, aurl = extract_stream_urls(info)
        if not vurl:
            try:
                urls = ytdlp_check_output(
                    ["-g", "-f", "bv*[height<=1080]+ba/b[height<=1080]",
                     args.url], ck).strip().splitlines()
            except subprocess.CalledProcessError:
                fail(outdir, "Could not get the video stream links (yt-dlp failed — "
                             "YouTube may be blocking downloads right now). Try "
                             "again later, or use the video file instead.")
            vurl = urls[0]
            aurl = urls[1] if len(urls) > 1 else urls[0]
        with ThreadPoolExecutor(max_workers=min(3, len(windows))) as pool:
            futs = [
                pool.submit(cut_from_urls, vurl, aurl, s, clip_len,
                            os.path.join(outdir, "clip-%d.mp4" % i))
                for i, (s, e) in enumerate(windows, 1)
            ]
            for f in futs:
                f.result()

    for i, (s, e) in enumerate(windows, 1):
        mid = min(dur - 1, s + clip_len // 2)
        moments.append({"start": s, "end": e,
                        "energy": round(energy[mid] / gmax, 3)})
        clips_meta.append({"file": "clip-%d.mp4" % i, "start": s, "end": e})

    job = {"job_id": args.job_id, "status": "done", "url": args.url,
           "title": title, "duration": dur, "is_live": is_live,
           "live_note": live_note, "clip_length": clip_len,
           "moments": moments, "clips": clips_meta}
    with open(os.path.join(outdir, "job.json"), "w", encoding="utf-8") as f:
        json.dump(job, f, indent=2)
    with open(os.path.join(outdir, "moments.json"), "w", encoding="utf-8") as f:
        json.dump({"moments": moments}, f, indent=2)
    log("Done: %d clips" % len(windows))


if __name__ == "__main__":
    main()
