// ClipForge Worker — free front door for server Auto clip + instant moments.
//
// Endpoints:
//   POST /api/clip {url, clip_length, count}
//     -> validates YouTube link, triggers GitHub Actions auto-clip.yml
//   GET /api/job/:id
//     -> checks GitHub Release (job-<id>) and workflow run (display_title)
//   GET /api/moments?url=...&clip_length=30&count=6
//     -> fast edge extraction of YouTube heatmap / captions / chapters (1-2s)

const OWNER = "aawahid4321-maker";
const REPO = "clipforge-worker";
const WORKFLOW_FILE = "auto-clip.yml";
const ALLOWED_ORIGIN = "https://aawahid4321-maker.github.io";
const GH_API = "https://api.github.com";

function corsHeaders() {
  return {
    "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Max-Age": "86400",
  };
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...corsHeaders() },
  });
}

function extractYouTubeId(raw) {
  if (!raw) return "";
  const s = String(raw).trim();
  const m = s.match(/(?:youtube\.com\/(?:watch\?[^#]*v=|shorts\/|live\/|embed\/|v\/)|youtu\.be\/)([A-Za-z0-9_-]{11})/);
  if (m) return m[1];
  try {
    const u = new URL(s);
    const host = u.hostname.replace(/^www\./, "");
    if (host === "youtube.com" || host.endsWith(".youtube.com")) {
      const v = u.searchParams.get("v");
      if (v && /^[A-Za-z0-9_-]{11}$/.test(v)) return v;
    }
  } catch {}
  return "";
}

function isYouTubeUrl(raw) {
  try {
    const u = new URL(raw);
    const host = u.hostname.replace(/^www\./, "");
    if (host === "youtu.be") return /^\/[A-Za-z0-9_-]{6,}$/.test(u.pathname);
    if (host === "youtube.com" || host.endsWith(".youtube.com")) {
      return (
        u.pathname === "/watch" ||
        u.pathname.startsWith("/live/") ||
        u.pathname.startsWith("/shorts/") ||
        u.pathname.startsWith("/embed/")
      );
    }
    return false;
  } catch {
    return false;
  }
}

function gh(path, token, opts = {}) {
  return fetch(GH_API + path, {
    ...opts,
    headers: {
      Authorization: "Bearer " + token,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "clipforge-worker",
      ...(opts.headers || {}),
    },
  });
}

async function getRelease(jobId, token) {
  const res = await gh(`/repos/${OWNER}/${REPO}/releases/tags/job-${jobId}`, token);
  if (!res.ok) return null;
  return res.json();
}

async function parseReleaseResult(rel, jobId, runUrl = "") {
  const assets = rel.assets || [];
  const errAsset = assets.find((a) => a.name === "error.txt");
  if (errAsset) {
    let errText = "Job failed.";
    try {
      const t = await fetch(errAsset.browser_download_url);
      errText = (await t.text()).trim() || errText;
    } catch {}
    return { status: "failed", job_id: jobId, run_url: runUrl, error: errText.slice(0, 500) };
  }
  const clips = assets
    .filter((a) => /\.mp4$/i.test(a.name))
    .map((a) => ({ name: a.name, url: a.browser_download_url, size: a.size }));
  let moments = [];
  const momAsset = assets.find((a) => a.name === "moments.json");
  if (momAsset) {
    try {
      const t = await fetch(momAsset.browser_download_url);
      moments = (await t.json()).moments || [];
    } catch {}
  }
  if (!clips.length) {
    return { status: "failed", job_id: jobId, run_url: runUrl, error: "Job finished but no clips were published." };
  }
  return { status: "done", job_id: jobId, run_url: runUrl, clips, moments };
}

function extractBalancedJson(html, marker) {
  const idx = html.indexOf(marker);
  if (idx === -1) return null;
  const start = html.indexOf("{", idx + marker.length);
  if (start === -1) return null;
  let depth = 0;
  let inStr = false;
  let esc = false;
  for (let i = start; i < html.length && i < start + 1500000; i++) {
    const ch = html[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === "\\") esc = true;
      else if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') inStr = true;
    else if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) {
        try {
          return JSON.parse(html.slice(start, i + 1));
        } catch {
          return null;
        }
      }
    }
  }
  return null;
}

function findHeatMarkers(obj, out = []) {
  if (!obj || typeof obj !== "object") return out;
  if (Array.isArray(obj)) {
    for (const item of obj) findHeatMarkers(item, out);
    return out;
  }
  if (obj.heatMarkerRenderer && typeof obj.heatMarkerRenderer.timeRangeStartMillis === "number") {
    const hm = obj.heatMarkerRenderer;
    out.push({
      startSec: hm.timeRangeStartMillis / 1000,
      durSec: (hm.markerDurationMillis || 10000) / 1000,
      score: typeof hm.heatMarkerIntensityScoreNormalized === "number" ? hm.heatMarkerIntensityScoreNormalized : 0.5,
    });
    return out;
  }
  for (const k of Object.keys(obj)) findHeatMarkers(obj[k], out);
  return out;
}

function pickNonOverlapping(cands, clipLen, count, totalDur) {
  const sorted = [...cands].sort((a, b) => b.score - a.score);
  const chosen = [];
  for (const c of sorted) {
    if (chosen.length >= count) break;
    const center = c.center;
    const s = Math.max(0, Math.min(Math.max(0, totalDur - clipLen), Math.round(center - clipLen / 2)));
    const e = totalDur > 0 ? Math.min(totalDur, s + clipLen) : s + clipLen;
    if (chosen.some((x) => !(e <= x.s || s >= x.e))) continue;
    chosen.push({ s, e, score: Math.max(0.1, Math.min(1, c.score)), label: c.label || "Peak moment" });
  }
  chosen.sort((a, b) => a.s - b.s);
  return chosen;
}

async function analyzeYouTubeFast(videoId, clipLen, count) {
  const res = await fetch(`https://www.youtube.com/watch?v=${videoId}&hl=en&bpctr=9999999999&has_verified=1`, {
    headers: {
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9",
      Cookie: "CONSENT=YES+cb.20210328-17-p0.en+FX+417",
    },
  });
  if (!res.ok) return { ok: false, error: `YouTube page returned ${res.status}` };
  const html = await res.text();
  const player = extractBalancedJson(html, "ytInitialPlayerResponse =") || extractBalancedJson(html, "var ytInitialPlayerResponse =");
  const initial = extractBalancedJson(html, "ytInitialData =") || extractBalancedJson(html, "var ytInitialData =");

  const vd = player?.videoDetails || {};
  const title = vd.title || "";
  const duration = parseInt(vd.lengthSeconds || "0", 10) || 0;
  const isLive = Boolean(vd.isLive || (vd.isLiveContent && duration === 0));

  const heat = findHeatMarkers(initial);
  if (heat.length >= 3) {
    const cands = heat.map((h) => ({
      center: h.startSec + h.durSec / 2,
      score: h.score,
      label: h.score >= 0.85 ? "Most replayed peak" : "High replay spike",
    }));
    const moments = pickNonOverlapping(cands, clipLen, count, duration || Math.ceil(heat[heat.length - 1].startSec + 60));
    if (moments.length) {
      return { ok: true, id: videoId, title, duration, is_live: isLive, source: "heatmap", moments };
    }
  }

  const tracks = player?.captions?.playerCaptionsTracklistRenderer?.captionTracks || [];
  if (tracks.length && !isLive) {
    const track = tracks.find((t) => /^en/i.test(t.languageCode)) || tracks[0];
    if (track?.baseUrl) {
      try {
        const capRes = await fetch(track.baseUrl + "&fmt=json3");
        if (capRes.ok) {
          const capJson = await capRes.json();
          const events = (capJson.events || []).filter((ev) => Array.isArray(ev.segs) && typeof ev.tStartMs === "number");
          if (events.length) {
            const bucketSec = Math.max(15, Math.min(30, Math.floor(clipLen / 2)));
            const buckets = new Map();
            const hypeRe = /(!|\?|bro|what|crazy|insane|omg|no way|wtf|let's go|clutch|lol|haha|bhai|yaar|kya)/i;
            for (const ev of events) {
              const txt = ev.segs.map((s) => s.utf8 || "").join("").trim();
              if (!txt) continue;
              const b = Math.floor(ev.tStartMs / 1000 / bucketSec);
              const prev = buckets.get(b) || { words: 0, hype: 0 };
              prev.words += txt.split(/\s+/).length;
              if (hypeRe.test(txt)) prev.hype += 1;
              buckets.set(b, prev);
            }
            const cands = [];
            let maxPts = 1;
            for (const v of buckets.values()) maxPts = Math.max(maxPts, v.words + v.hype * 8);
            for (const [b, v] of buckets.entries()) {
              const pts = v.words + v.hype * 8;
              cands.push({
                center: b * bucketSec + bucketSec / 2,
                score: Math.min(0.98, 0.45 + (pts / maxPts) * 0.53),
                label: v.hype > 0 ? "High-energy moment" : "Active speech peak",
              });
            }
            const moments = pickNonOverlapping(cands, clipLen, count, duration);
            if (moments.length) {
              return { ok: true, id: videoId, title, duration, is_live: isLive, source: "captions", moments };
            }
          }
        }
      } catch {}
    }
  }

  const effectiveDur = duration > 0 ? duration : 300;
  const spaced = [];
  const n = Math.min(count, Math.max(1, Math.floor(effectiveDur / Math.max(15, clipLen))));
  for (let i = 0; i < n; i++) {
    const center = Math.round(((i + 0.5) / n) * effectiveDur);
    const s = Math.max(0, Math.min(Math.max(0, effectiveDur - clipLen), center - Math.floor(clipLen / 2)));
    spaced.push({ s, e: Math.min(effectiveDur, s + clipLen), score: 0.75, label: isLive ? "Live segment" : "Highlight window" });
  }
  return { ok: true, id: videoId, title, duration, is_live: isLive, source: "spaced", moments: spaced };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    if (request.method === "GET" && url.pathname === "/") {
      return json({ ok: true, service: "clipforge-worker" });
    }

    if (request.method === "GET" && url.pathname === "/api/moments") {
      const rawUrl = url.searchParams.get("url") || "";
      const id = extractYouTubeId(rawUrl);
      if (!id) return json({ error: "Invalid YouTube URL" }, 400);
      let clipLength = parseInt(url.searchParams.get("clip_length") || "30", 10);
      if (!isFinite(clipLength)) clipLength = 30;
      clipLength = Math.max(5, Math.min(600, clipLength));
      let count = parseInt(url.searchParams.get("count") || "6", 10);
      if (!isFinite(count)) count = 6;
      count = Math.max(1, Math.min(10, count));
      const data = await analyzeYouTubeFast(id, clipLength, count);
      return json(data, data.ok ? 200 : 502);
    }

    if (request.method === "POST" && url.pathname === "/api/clip") {
      let body;
      try {
        body = await request.json();
      } catch {
        return json({ error: "Invalid JSON body" }, 400);
      }
      const rawUrl = String(body.url || "").trim();
      if (!isYouTubeUrl(rawUrl)) {
        return json({ error: "Not a YouTube watch / live / shorts link" }, 400);
      }
      let clipLength = parseInt(body.clip_length, 10);
      if (!isFinite(clipLength)) clipLength = 30;
      clipLength = Math.max(5, Math.min(600, clipLength));
      let count = parseInt(body.count, 10);
      if (!isFinite(count)) count = 3;
      count = Math.max(1, Math.min(5, count));

      const pat = env.CLIPFORGE_GITHUB_PAT;
      if (!pat) {
        return json({ error: "Server token not set up yet (CLIPFORGE_GITHUB_PAT)" }, 500);
      }

      const jobId =
        "cf-" + Date.now().toString(36) + "-" + Math.random().toString(16).slice(2, 8);
      const res = await gh(`/repos/${OWNER}/${REPO}/dispatches`, pat, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          event_type: "auto-clip",
          client_payload: {
            job_id: jobId,
            url: rawUrl,
            clip_length: clipLength,
            count,
          },
        }),
      });
      if (res.status !== 204) {
        const text = await res.text().catch(() => "");
        return json(
          { error: "GitHub dispatch failed (" + res.status + "): " + text.slice(0, 200) },
          502
        );
      }
      return json({ job_id: jobId });
    }

    const m = url.pathname.match(/^\/api\/job\/([A-Za-z0-9-]+)$/);
    if (request.method === "GET" && m) {
      const jobId = m[1];
      if (!/^cf-[a-z0-9-]+$/.test(jobId)) {
        return json({ error: "Bad job id" }, 400);
      }
      const pat = env.CLIPFORGE_GITHUB_PAT;
      if (!pat) {
        return json({ error: "Server token not set up yet (CLIPFORGE_GITHUB_PAT)" }, 500);
      }

      const relFirst = await getRelease(jobId, pat);
      if (relFirst) {
        return json(await parseReleaseResult(relFirst, jobId));
      }

      const runsRes = await gh(
        `/repos/${OWNER}/${REPO}/actions/workflows/${WORKFLOW_FILE}/runs?per_page=25`,
        pat
      );
      if (!runsRes.ok) {
        return json({ error: "GitHub API error (" + runsRes.status + ")" }, 502);
      }
      const runs = await runsRes.json();
      const run = (runs.workflow_runs || []).find((r) =>
        (r.display_title || r.displayTitle || r.name || "").includes(jobId)
      );
      if (!run) return json({ status: "queued", job_id: jobId });
      if (run.status === "queued" || run.status === "waiting" || run.status === "pending") {
        return json({ status: "queued", job_id: jobId, run_url: run.html_url });
      }
      if (run.status === "in_progress") {
        return json({ status: "running", job_id: jobId, run_url: run.html_url });
      }

      const rel = await getRelease(jobId, pat);
      if (!rel) {
        return json({
          status: "failed",
          job_id: jobId,
          run_url: run.html_url,
          error: "Job finished but no release was published for it.",
        });
      }
      return json(await parseReleaseResult(rel, jobId, run.html_url));
    }

    return json({ error: "Not found" }, 404);
  },
};
