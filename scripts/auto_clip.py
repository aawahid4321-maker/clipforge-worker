#!/usr/bin/env python3
"""ClipForge server auto-clip driver (runs inside GitHub Actions).

Downloads a YouTube video (VOD or live stream), finds the best
moments (via Most Replayed heatmap, captions, or audio loudness),
and cuts vertical 1080x1920 MP4 clips in parallel.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys

YT_CLIENT_COMBOS = [
    ["youtube:player_client=web_safari"],
    ["youtube:player_client=web_creator"],
    ["youtube:player_client=tv_embedded"],
    ["youtube:player_client=mweb"],
    ["youtube:player_client=tv"],
    ["youtube:player_client=android_vr"],
    ["youtube:player_client=visionos"],
    ["youtube:player_client=android"],
    ["youtube:player_client=ios"],
    ["youtube:player_client=web", "youtube:player_skip=webpage,configs"],
    ["youtube:player_client=web_safari", "youtube:player_skip=webpage,configs"],
    ["youtube:player_client=web"],
    ["youtube:player_client=android,ios,tv_embedded,web"],
]
_WORKING_COMBO = None
BASE_YTDLP_ARGS = [
    "--no-playlist",
    "--no-warnings",
    "--socket-timeout", "10",
    "--retries", "1",
    "--fragment-retries", "2",
]
if shutil.which("node"):
    BASE_YTDLP_ARGS += ["--js-runtimes", "node"]


def _extractor_args(combo):
    out = []
    for item in combo:
        out += ["--extractor-args", item]
    return out


def _combo_label(combo):
    return " + ".join(combo)


def _combos_to_try(has_cookies=False):
    combos = ([[]] + list(YT_CLIENT_COMBOS)) if has_cookies else list(YT_CLIENT_COMBOS)
    if _WORKING_COMBO is not None:
        return [_WORKING_COMBO] + [c for c in combos if c != _WORKING_COMBO]
    return combos


def ytdlp_check_output(args, cookies):
    global _WORKING_COMBO
    last_err = None
    last_stderr = ""
    for combo in _combos_to_try(bool(cookies)):
        cmd = ["yt-dlp"] + BASE_YTDLP_ARGS + _extractor_args(combo) + cookies + args
        log("$ " + " ".join(cmd))
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode == 0:
            _WORKING_COMBO = combo
            log("player client OK: " + (_combo_label(combo) or "default"))
            return res.stdout
        last_err = subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
        last_stderr = (res.stderr or "").strip().splitlines()[-1] if (res.stderr or "").strip() else ""
        log("player client failed: " + (_combo_label(combo) or "default") + (" — " + last_stderr if last_stderr else ""))
    if last_err is not None:
        raise last_err
    raise RuntimeError("yt-dlp failed")


def ytdlp_run(args, cookies):
    global _WORKING_COMBO
    last_err = None
    for combo in _combos_to_try(bool(cookies)):
        cmd = ["yt-dlp"] + BASE_YTDLP_ARGS + _extractor_args(combo) + cookies + args
        log("$ " + " ".join(cmd))
        res = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
        if res.returncode == 0:
            _WORKING_COMBO = combo
            log("player client OK: " + (_combo_label(combo) or "default"))
            return
        last_err = subprocess.CalledProcessError(res.returncode, cmd, None, res.stderr)
        last_line = (res.stderr or "").strip().splitlines()[-1] if (res.stderr or "").strip() else ""
        log("player client failed: " + (_combo_label(combo) or "default") + (" — " + last_line if last_line else ""))
    if last_err is not None:
        raise last_err
    raise RuntimeError("yt-dlp failed")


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
    log("ERROR: " + msg)
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, "error.txt"), "w", encoding="utf-8") as f:
        f.write(msg + "\n")
    sys.exit(1)


def per_second_energy(audio_path):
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


def pick_non_overlapping(cands, clip_len, count, dur):
    if dur <= 0:
        return []
    if dur <= clip_len:
        return [(0, dur, 0.8)]
    chosen = []
    for score, center in sorted(cands, reverse=True):
        if len(chosen) >= count:
            break
        s = max(0, min(dur - clip_len, int(center - clip_len // 2)))
        e = s + clip_len
        if any(not (e <= c[0] or s >= c[1]) for c in chosen):
            continue
        chosen.append((s, e, round(max(0.1, min(1.0, score)), 3)))
    if len(chosen) < count:
        for k in range(count * 4):
            if len(chosen) >= count:
                break
            centre = int((k + 0.5) * dur / (count * 4))
            s = max(0, min(dur - clip_len, centre - clip_len // 2))
            e = s + clip_len
            if not any(not (e <= c[0] or s >= c[1]) for c in chosen):
                chosen.append((s, e, 0.5))
    chosen.sort()
    return chosen[:count]


def pick_windows(energy, clip_len, count):
    dur = len(energy)
    if dur <= 0:
        return []
    if dur <= clip_len:
        return [(0, dur, 0.8)]
    e = smooth3(energy)
    gmax = max(e) or 1.0
    pref = [0.0]
    for v in e:
        pref.append(pref[-1] + v)

    def local_mean(t, half=90):
        a = max(0, t - half)
        b = min(dur, t + half + 1)
        return (pref[b] - pref[a]) / (b - a)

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
            s = max(0, min(dur - clip_len, t - clip_len // 2))
            w = (s, s + clip_len, round(min(1.0, e[t] / gmax), 3))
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
            w = (s, s + clip_len, 0.5)
            if not overlaps(w):
                chosen.append(w)
    chosen.sort()
    return chosen[:count]


def pick_from_heatmap(info, clip_len, count):
    hm = info.get("heatmap") or []
    if len(hm) < 3:
        return None
    dur = int(info.get("duration") or 0)
    if dur <= 0:
        dur = int(max((h.get("end_time") or 0) for h in hm))
    cands = []
    for h in hm:
        s = float(h.get("start_time") or 0)
        e = float(h.get("end_time") or s + 10)
        val = float(h.get("value") or 0.5)
        cands.append((val, (s + e) / 2.0))
    return pick_non_overlapping(cands, clip_len, count, dur), dur


def pick_from_subtitles(url, ck, clip_len, count, dur):
    """Fast ~1s transcript scan for 6h-12h VODs without heatmap."""
    try:
        ytdlp_run([
            "--skip-download", "--write-auto-subs", "--write-subs",
            "--sub-langs", "en.*,hi.*,ur.*,all", "--sub-format", "json3",
            "-o", "subs", url
        ], ck)
    except Exception:
        return None
    sub_file = next((f for f in os.listdir(".") if f.startswith("subs.") and f.endswith(".json3")), None)
    if not sub_file:
        return None
    try:
        with open(sub_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    events = [ev for ev in (data.get("events") or []) if ev.get("segs") and isinstance(ev.get("tStartMs"), (int, float))]
    if not events:
        return None
    bucket_sec = max(15, min(30, clip_len // 2))
    buckets = {}
    hype_re = re.compile(r"(!|\?|bro|what|crazy|insane|omg|no way|wtf|let's go|clutch|lol|haha|bhai|yaar|kya)", re.I)
    for ev in events:
        txt = "".join((s.get("utf8") or "") for s in ev["segs"]).strip()
        if not txt:
            continue
        b = int(ev["tStartMs"] / 1000.0 / bucket_sec)
        w, h = buckets.get(b, (0, 0))
        w += len(txt.split())
        if hype_re.search(txt):
            h += 1
        buckets[b] = (w, h)
    if not buckets:
        return None
    max_pts = max(w + h * 8 for w, h in buckets.values()) or 1
    cands = [((w + h * 8) / max_pts, b * bucket_sec + bucket_sec / 2.0) for b, (w, h) in buckets.items()]
    if dur <= 0:
        dur = int(max(b * bucket_sec + bucket_sec for b in buckets.keys()))
    return pick_non_overlapping(cands, clip_len, count, dur)


def extract_stream_urls(info):
    req = info.get("requested_formats") or []
    if len(req) >= 2 and req[0].get("url") and req[1].get("url"):
        return req[0]["url"], req[1]["url"]
    if len(req) == 1 and req[0].get("url"):
        return req[0]["url"], req[0]["url"]
    if info.get("url"):
        return info["url"], info["url"]
    return None, None


def cut_from_urls(vurl, aurl, start, length, out):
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
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-ss", str(start), "-i", path,
           "-t", str(length),
           "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
           "-c:v", "libx264", "-preset", "superfast", "-crf", "18",
           "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k",
           "-movflags", "+faststart", out]
    run(cmd)


def capture_live_edge(url, ck, seconds=90):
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


def format_ytdlp_err(exc, fallback):
    stderr = (getattr(exc, "stderr", "") or "").strip()
    if stderr:
        lines = [l.strip() for l in stderr.splitlines() if l.strip()]
        if lines:
            return fallback + " (" + lines[-1][:180] + ")"
    return fallback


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
    except subprocess.CalledProcessError as e:
        fail(outdir, format_ytdlp_err(
            e,
            "Could not read this YouTube link (YouTube may be blocking datacenter IPs right now — set YT_COOKIES or try again)"
        ))

    title = info.get("title", "") or ""
    is_live = bool(info.get("is_live"))
    dur = int(info.get("duration") or 0)
    live_note = ""
    windows = None

    if is_live:
        log("Live stream detected — capturing up to 3 minutes for fast clipping")
        try:
            ytdlp_run(["--live-from-start",
                       "--download-sections", "*00:00:00-00:03:00",
                       "--concurrent-fragments", "8",
                       "-f", "bv*[height<=720]+ba/b[height<=720]/b",
                       "--merge-output-format", "mp4",
                       "-o", "live.mp4", args.url], ck)
            live_note = "Live stream: first 3 minutes from stream start were used."
        except subprocess.CalledProcessError:
            log("DVR live-from-start failed — falling back to 90s live-edge capture")
            if os.path.exists("live.mp4"):
                os.remove("live.mp4")
            try:
                capture_live_edge(args.url, ck, seconds=90)
                live_note = "Live stream: 90-second live capture was used."
            except Exception as e:
                fail(outdir, format_ytdlp_err(e, "Could not download the live stream right now."))
        try:
            energy = per_second_energy("live.mp4")
        except RuntimeError:
            fail(outdir, "No audio found in this live stream.")
        if not energy:
            fail(outdir, "No audio found in this live stream.")
        dur = len(energy)
        windows = pick_windows(energy, clip_len, count)
        if not windows:
            fail(outdir, "No moments found in this live stream.")
        with ThreadPoolExecutor(max_workers=min(3, len(windows))) as pool:
            futs = [
                pool.submit(cut_from_file, "live.mp4", s, clip_len,
                            os.path.join(outdir, "clip-%d.mp4" % i))
                for i, (s, e, _) in enumerate(windows, 1)
            ]
            for f in futs:
                f.result()
    else:
        hm_res = pick_from_heatmap(info, clip_len, count)
        if hm_res and hm_res[0]:
            windows, dur = hm_res
            log("Using YouTube Most Replayed heatmap (%d moments, 0s audio download)" % len(windows))

        if not windows and dur > 1200:
            log("Long video (%ds) — scanning captions first" % dur)
            windows = pick_from_subtitles(args.url, ck, clip_len, count, dur)
            if windows:
                log("Using caption excitement peaks (%d moments)" % len(windows))

        if not windows:
            dl_args = ["-f", "ba[abr<=48]/ba", "--concurrent-fragments", "4", "-o", "audio.%(ext)s"]
            if dur > 1200:
                log("Long video without heatmap/captions — capping audio scan to first 15 minutes")
                dl_args += ["--download-sections", "*00:00:00-00:15:00"]
            else:
                log("Downloading audio only for analysis")
            dl_args.append(args.url)
            try:
                ytdlp_run(dl_args, ck)
            except subprocess.CalledProcessError as e:
                fail(outdir, format_ytdlp_err(e, "Could not download this video's audio."))
            audio_path = next((f for f in os.listdir(".") if f.startswith("audio.")), None)
            if not audio_path:
                fail(outdir, "Audio download produced no file.")
            try:
                energy = per_second_energy(audio_path)
            except RuntimeError:
                fail(outdir, "No audio found in this video.")
            if not energy:
                fail(outdir, "No audio found in this video.")
            dur = len(energy)
            windows = pick_windows(energy, clip_len, count)

        if not windows:
            fail(outdir, "No moments found in this video.")
        log("Windows: %s" % (windows,))

        vurl, aurl = extract_stream_urls(info)
        if not vurl:
            try:
                urls = ytdlp_check_output(
                    ["-g", "-f", "bv*[height<=1080]+ba/b[height<=1080]",
                     args.url], ck).strip().splitlines()
            except subprocess.CalledProcessError as e:
                fail(outdir, format_ytdlp_err(e, "Could not get the video stream links."))
            vurl = urls[0]
            aurl = urls[1] if len(urls) > 1 else urls[0]

        with ThreadPoolExecutor(max_workers=min(3, len(windows))) as pool:
            futs = [
                pool.submit(cut_from_urls, vurl, aurl, s, clip_len,
                            os.path.join(outdir, "clip-%d.mp4" % i))
                for i, (s, e, _) in enumerate(windows, 1)
            ]
            for f in futs:
                f.result()

    moments = []
    clips_meta = []
    for i, (s, e, score) in enumerate(windows, 1):
        moments.append({"start": s, "end": e, "energy": score})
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
