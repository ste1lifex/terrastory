#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a neutral NPC / narration voice pool from Arknights: Endfield (CN).

Why: every unnamed NPC and every narration line currently borrows Perlica's
(`_npc`) timbre. Endfield's cast is almost disjoint from Arknights', so their
Chinese voices are ideal neutral material for NPC dubbing.

Source: Endfield has no public per-line voice CDN (the audio lives inside the
Unity/Wwise client bundles), but the community posts complete Chinese voice
compilations on Bilibili. Those are public, need no login, and are recorded
straight from the in-game voice player (clean, no BGM). This script:

  1. finds each operator's CN voice-compilation video (Bilibili web API),
  2. downloads the audio-only DASH stream (yt-dlp, ~70 kbps AAC),
  3. decodes to 24 kHz mono and segments it by silence,
  4. scores the segments for duration / steadiness / cleanliness,
  5. writes `data/voices/end_<id>.wav` (24 kHz mono PCM16, peak 0.7) and
     records everything in `data/voices/end_voices.json`.

Re-runnable: existing wavs are skipped, downloads are cached.

Usage:
    python pipeline/fetch_endfield_voices.py            # full pool
    python pipeline/fetch_endfield_voices.py --limit 3  # try a few
    python pipeline/fetch_endfield_voices.py --force    # rebuild outputs
    python pipeline/fetch_endfield_voices.py --list     # only resolve videos
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOICE_DIR = os.path.join(ROOT, "data", "voices")
CACHE_DIR = os.path.join(VOICE_DIR, ".cache", "endfield")
PICK_CACHE = os.path.join(VOICE_DIR, ".cache", "endfield_pick.json")
OUT_JSON = os.path.join(VOICE_DIR, "end_voices.json")

TARGET_SR = 24000
TARGET_PEAK = 0.7
DUR_MIN, DUR_MAX = 2.0, 8.0      # hard window from the brief
DUR_BEST = (2.6, 6.0)            # prefer these
MERGE_GAP = 0.45                 # silence separating two voice lines (s)
MAX_BILI_AUDIO_BR = "30280"      # best audio-only DASH stream without login
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
REF = "https://www.bilibili.com/"
MIN_INTERVAL = 1.5               # global polite delay between requests (s)
LAST_REQ = [0.0]

# Full Endfield CN roster (from EndfieldData TableCfg/CharacterTable.json +
# I18nTextTable_CN, patch 1.7).  Perlica (`end_perlica`) is deliberately absent:
# she already IS the project's `_npc` voice.
ROSTER = [
    # 「管理员」(Endministrator)：玩家角色，男女两套中文配音，用来配无名 NPC。
    # 两个形态的内名是 chr_0003_endminf / chr_0002_endminm（官方 CharacterTable）。
    ("end_admin_f", "女管理员"),
    ("end_admin_m", "男管理员"),
    ("end_chenqianyu", "陈千语"),
    ("end_wulfgard", "狼卫"),
    ("end_arclight", "弧光"),
    ("end_ember", "余烬"),
    ("end_xaihi", "赛希"),
    ("end_avywenna", "艾维文娜"),
    ("end_gilberta", "洁尔佩塔"),
    ("end_snowshine", "昼雪"),
    ("end_lifeng", "黎风"),
    ("end_laevatain", "莱万汀"),
    ("end_yvonne", "伊冯"),
    ("end_dapan", "大潘"),
    ("end_catcher", "卡契尔"),
    ("end_estella", "埃特拉"),
    ("end_fluorite", "萤石"),
    ("end_antal", "安塔尔"),
    ("end_alesh", "阿列什"),
    ("end_ardelia", "艾尔黛拉"),
    ("end_lastrite", "别礼"),
    ("end_pogranichnik", "骏卫"),
    ("end_tangtang", "汤汤"),
    ("end_rossi", "洛茜"),
    ("end_zhuangfangyi", "庄方宜"),
    ("end_typhoeus", "提弗洛斯"),
    ("end_purrchena", "噗切娜"),
    ("end_liino", "梨诺"),
    ("end_si", "祀"),
    ("end_minghe", "明河"),
    ("end_kay", "小刻"),
]
SERIES_AUTHORS = {"景三夕", "方舟上的鸽子", "氘氚新能源", "泰拉旅社"}
# Verified CN compilations (Bilibili search is flaky / rate-limited, so known
# good videos are pinned; verified 2026-11 by title + duration).
SEED_BV = {
    # 男管理员(cv杨超然)主线角色语音纯享「春晓时」—— 无 BGM，切得出干净单句
    "男管理员": "BV1RYdLB3Ems",
    # 管理员（女）EndminF 干员语音（中）CV：木雅瑞林
    "女管理员": "BV1pNfNBhE33",
    "陈千语": "BV1q5ftBXEDH",
    "狼卫": "BV1p5AmzFESG",
    "弧光": "BV1TDQ1BqE2A",
    "余烬": "BV1zeAyzUEo1",
    "赛希": "BV1poQRBWEt7",
    "艾维文娜": "BV1XiPYzrEmg",
    "洁尔佩塔": "BV1gTw1zAE7M",
    "昼雪": "BV1r9PJzQEd3",
    "黎风": "BV1SVPjzpEtF",
    "莱万汀": "BV1ihPczRE11",
    "伊冯": "BV1g2fmBYEM1",
    "大潘": "BV1G6XMBkExU",
    "卡契尔": "BV1W4Q6BmEqx",
    "埃特拉": "BV1YcPvz5EJh",
    "萤石": "BV1gnPCzYEks",
    "安塔尔": "BV1nPwyzjED9",
    "艾尔黛拉": "BV1gTP5zSERM",
    "别礼": "BV1oVwcznEhS",
    "骏卫": "BV1kmQUBKEuj",
    "汤汤": "BV1DQ1JzMEKT",
    "洛茜": "BV14NXSBmEaJ",
    "庄方宜": "BV1eYdVBYEuq",
    "噗切娜": "BV1zTaT6YEGg",
    "梨诺": "BV19Tum6LEvB",
    "祀": "BV1Pz4J6aEK3",
    "明河": "BV1Pz4h6wEiP",
    "小刻": "BV1Upy6zREqa",
}


def log(msg: str) -> None:
    print(msg, flush=True)


def throttle() -> None:
    wait = MIN_INTERVAL - (time.time() - LAST_REQ[0])
    if wait > 0:
        time.sleep(wait)
    LAST_REQ[0] = time.time()


def find_ffmpeg() -> str | None:
    env = os.environ.get("FFMPEG")
    if env and os.path.isfile(env):
        return env
    for cand in (r"F:\commuting\audiobook_tool\bin\ffmpeg.exe",
                 "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(cand):
            return cand
    import shutil
    return shutil.which("ffmpeg")


FFMPEG: str | None = None


# ---------------------------------------------------------------------------
# Bilibili discovery
# ---------------------------------------------------------------------------

def api_json(url: str) -> dict:
    throttle()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REF})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _dur_seconds(text: str) -> int:
    parts = [int(p) for p in re.findall(r"\d+", text or "")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return 0


def search_videos(keyword: str) -> list[dict]:
    q = urllib.parse.quote(keyword)
    url = ("https://api.bilibili.com/x/web-interface/search/type"
           f"?search_type=video&keyword={q}&page=1")
    try:
        return ((api_json(url).get("data") or {}).get("result") or [])
    except Exception:
        return []


def score_video(row: dict, name: str) -> tuple[int, int, str, str, str] | None:
    title = re.sub("<[^>]+>", "", row.get("title") or "")
    if "语音" not in title or name not in title:
        return None
    # Endfield only: plain "明日方舟" videos are Arknights operator lines.
    if "终末地" not in title:
        return None
    if any(k in title for k in ("日文语音", "日语语音", "英文语音", "韩文语音",
                                "日配", "英配", "（日）", "（英）", "（韩）")):
        return None
    secs = _dur_seconds(row.get("duration") or "")
    if not (240 <= secs <= 2400):
        return None
    score = 0
    if "中文语音" in title or "干员语音（中）" in title or "(中)" in title:
        score += 3
    elif "中" in title:
        score += 1
    if row.get("author") in SERIES_AUTHORS:
        score += 3
    if "干员资料" in title or "全语音集" in title or "语音记录" in title:
        score += 1
    if "无背景音" in title or "纯净" in title:
        score += 2
    return score, secs, row.get("bvid") or "", row.get("author") or "", title


def bv_info(bvid: str) -> dict | None:
    try:
        d = api_json(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}")
    except Exception:
        return None
    if d.get("code") != 0 or not d.get("data"):
        return None
    v = d["data"]
    return {"bvid": bvid, "secs": int(v.get("duration") or 0),
            "author": (v.get("owner") or {}).get("name") or "",
            "title": v.get("title") or "",
            "url": f"https://www.bilibili.com/video/{bvid}"}


def resolve_video(end_id: str, name: str, picks: dict) -> dict | None:
    cached = picks.get(name)
    if cached:
        score, secs, bvid, author, title = cached[0]
        bad = ("日文语音", "日语语音", "英文语音", "韩文语音", "（日）", "（英）", "（韩）")
        if not any(k in title for k in bad):
            return {"bvid": bvid, "secs": secs, "author": author,
                    "title": title, "url": f"https://www.bilibili.com/video/{bvid}"}
    seed = SEED_BV.get(name)
    if seed:
        info = bv_info(seed)
        if info:
            picks[name] = [[7, info["secs"], seed, info["author"], info["title"]]]
            return info
    best = None
    for kw in (f"终末地 {name} 中文语音集", f"终末地 {name} 语音集",
               f"{name} 干员语音 终末地", f"终末地 {name} 语音"):
        rows = search_videos(kw)
        cands = [c for c in (score_video(r, name) for r in rows) if c]
        if cands:
            cands.sort(key=lambda c: (-c[0], abs(c[1] - 800)))
            best = cands[0]
            break
    if not best:
        return None
    score, secs, bvid, author, title = best
    picks[name] = [list(best)]
    return {"bvid": bvid, "secs": secs, "author": author,
            "title": title, "url": f"https://www.bilibili.com/video/{bvid}"}


def download_audio(end_id: str, url: str) -> str | None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    dst = os.path.join(CACHE_DIR, f"{end_id}.m4a")
    if os.path.isfile(dst) and os.path.getsize(dst) > 100_000:
        return dst
    tmp = os.path.join(CACHE_DIR, f"{end_id}.part.%(ext)s")
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress",
           "-f", MAX_BILI_AUDIO_BR, "-o", tmp, url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900,
                              encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        log(f"  [dl] {end_id}: {type(exc).__name__}: {exc}")
        return None
    if proc.returncode != 0:
        log(f"  [dl] {end_id}: yt-dlp rc={proc.returncode} "
            f"{(proc.stderr or '')[-160:]}")
        return None
    for f in os.listdir(CACHE_DIR):
        if f.startswith(f"{end_id}.part."):
            os.replace(os.path.join(CACHE_DIR, f), dst)
            return dst
    return None


# ---------------------------------------------------------------------------
# Audio: decode / segment / score
# ---------------------------------------------------------------------------

def decode_audio(path: str) -> tuple[np.ndarray, int]:
    if not FFMPEG:
        raise RuntimeError("ffmpeg not found")
    proc = subprocess.run(
        [FFMPEG, "-v", "error", "-nostdin", "-i", path, "-f", "wav",
         "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(TARGET_SR), "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg decode failed: {(proc.stderr or b'')[-120:]!r}")
    with wave.open(io.BytesIO(proc.stdout), "rb") as wf:
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return x, sr


def frame_db(x: np.ndarray, sr: int, win: float = 0.02) -> tuple[np.ndarray, int]:
    n = max(1, int(sr * win))
    m = len(x) // n
    rms = np.sqrt((x[: m * n].reshape(m, n) ** 2).mean(1) + 1e-12)
    return 20 * np.log10(rms), n


def segment(x: np.ndarray, sr: int) -> list[tuple[float, float]]:
    db, hop = frame_db(x, sr)
    floor = float(np.percentile(db, 5))
    thr = max(floor + 8.0, -52.0)
    voiced = db > thr
    segs: list[list[float]] = []
    i, n = 0, len(voiced)
    frame_t = hop / sr
    while i < n:
        if voiced[i]:
            j = i
            while j < n and voiced[j]:
                j += 1
            segs.append([i * frame_t, j * frame_t])
            i = j
        else:
            i += 1
    merged: list[list[float]] = []
    for a, b in segs:
        # Voice lines inside these compilations are separated by ~0.4-0.5 s of
        # silence; a shorter merge gap chops single lines into halves.
        if merged and a - merged[-1][1] < MERGE_GAP:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged if b - a > DUR_MIN * 0.8]


def f0_track(x: np.ndarray, sr: int, win: float = 0.04) -> np.ndarray:
    """Cheap autocorrelation F0 per window; returns Hz values (0 = unvoiced)."""
    n = int(sr * win)
    vals = []
    for s in range(0, max(1, len(x) - n), n // 2):
        seg = x[s:s + n]
        if len(seg) < n:
            break
        seg = seg - seg.mean()
        if np.abs(seg).mean() < 2e-3:
            continue
        c = np.correlate(seg, seg, "full")[n - 1:]
        lo, hi = int(sr / 400), int(sr / 70)
        if hi >= len(c):
            continue
        k = lo + int(np.argmax(c[lo:hi]))
        if k > 0 and c[k] > 0.25 * c[0]:
            vals.append(sr / k)
    return np.array(vals, dtype=np.float32)


@dataclass
class Take:
    start: float
    dur: float
    f0: float
    f0_std: float
    rms_db: float
    silence_ratio: float
    score: float
    audio: np.ndarray = field(repr=False, default_factory=lambda: np.zeros(0))


def evaluate(x: np.ndarray, sr: int, a: float, b: float) -> Take | None:
    dur = b - a
    if not (DUR_MIN <= dur <= DUR_MAX):
        return None
    seg = x[int(a * sr):int(b * sr)]
    if len(seg) < int(DUR_MIN * sr):
        return None
    peak = float(np.abs(seg).max())
    if peak < 0.02 or peak > 0.999:          # silent or clipped
        return None
    db, hop = frame_db(seg, sr)
    thr = max(float(np.percentile(db, 5)) + 8.0, -52.0)
    silence_ratio = float((db <= thr).mean())
    rms_db = float(20 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-12))
    f0 = f0_track(seg, sr)
    if len(f0) < 4:
        return None
    med = float(np.median(f0))
    if not (65.0 <= med <= 360.0):
        return None
    f0_std = float(np.std(f0))
    # score: duration near 4 s, steady pitch, little internal silence, healthy level
    dur_pen = 0.0 if DUR_BEST[0] <= dur <= DUR_BEST[1] else \
        min(abs(dur - DUR_BEST[0]), abs(dur - DUR_BEST[1])) * 1.6
    score = (6.0 - dur_pen - 2.2 * silence_ratio
             - min(f0_std / max(med, 1.0), 1.5) * 1.2
             + min(max(rms_db + 30, 0) / 10.0, 1.2))
    return Take(a, dur, med, f0_std, rms_db, silence_ratio, score, seg)


def pick_takes(x: np.ndarray, sr: int, limit: int = 8) -> list[Take]:
    segs = segment(x, sr)
    # Skip intro/outro of the compilation (title cards, "like & subscribe" bits).
    head, tail = 20.0, 15.0
    takes = []
    for a, b in segs:
        if a < head or b > len(x) / sr - tail:
            continue
        t = evaluate(x, sr, a, b)
        if t:
            takes.append(t)
    takes.sort(key=lambda t: -t.score)
    return takes[:limit]


# --- transcripts ----------------------------------------------------------
# The dubbing pipeline (VoiceBank) needs a matching <id>.txt next to every
# reference wav, so each chosen clip is transcribed on the GPU.  A local
# whisper large-v3 checkpoint is already cached in ~/.cache/whisper.
_ASR = {"model": None, "failed": False, "kind": "", "cpu": False}


def _CUDA_OK() -> bool:
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        return False
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:  # noqa: BLE001
        return False


FASTER_WHISPER_DIR = os.path.join(VOICE_DIR, ".cache", "asr", "faster-whisper-large-v3")


def _asr_model():
    if _ASR["model"] is not None or _ASR["failed"]:
        return _ASR["model"]
    # Preferred: faster-whisper + a CTranslate2 large-v3 checkpoint (fast on GPU).
    # --asr-cpu（或没有 CUDA）时走 CPU int8：抓一两个参考音色时别占显卡。
    use_cpu = bool(_ASR.get("cpu")) or not _CUDA_OK()
    try:
        if os.path.isfile(os.path.join(FASTER_WHISPER_DIR, "model.bin")):
            from faster_whisper import WhisperModel
            _ASR["model"] = WhisperModel(
                FASTER_WHISPER_DIR,
                device="cpu" if use_cpu else "cuda",
                compute_type="int8" if use_cpu else "float16")
            _ASR["kind"] = "faster-whisper"
            return _ASR["model"]
    except Exception as exc:  # noqa: BLE001
        log(f"  [asr] faster-whisper unavailable: {type(exc).__name__}: {exc}")
    # Fallback: openai-whisper with whatever checkpoint is cached locally.
    for name in ("large-v3", "medium", "small"):
        try:
            import whisper
            import torch
            device = "cpu" if use_cpu else ("cuda" if torch.cuda.is_available() else "cpu")
            _ASR["model"] = whisper.load_model(name, device=device)
            _ASR["kind"] = f"whisper-{name}"
            return _ASR["model"]
        except Exception:
            continue
    _ASR["failed"] = True
    log("  [asr] no whisper checkpoint available")
    return None


def transcribe(x: np.ndarray, sr: int) -> tuple[str, float, float, float]:
    """Return (text, avg_logprob, speech_start, speech_end) in seconds."""
    model = _asr_model()
    if model is None or len(x) == 0:
        return "", -9.0, 0.0, 0.0
    from math import gcd
    from scipy.signal import resample_poly
    g = gcd(sr, 16000)
    y = resample_poly(x.astype(np.float64), 16000 // g, sr // g).astype(np.float32)
    try:
        if _ASR["kind"] == "faster-whisper":
            segs, _info = model.transcribe(
                y, language="zh", task="transcribe", beam_size=5,
                temperature=0.0, condition_on_previous_text=False,
                vad_filter=False)
            segs = list(segs)
            if not segs:
                return "", -9.0, 0.0, 0.0
            text = "".join(s.text for s in segs).strip()
            lp = float(np.mean([s.avg_logprob for s in segs]))
            return text, lp, float(segs[0].start), float(segs[-1].end)
        res = model.transcribe(y, language="zh", task="transcribe", fp16=True,
                               beam_size=5, temperature=0.0,
                               condition_on_previous_text=False,
                               no_speech_threshold=0.6, logprob_threshold=-1.0)
    except Exception:
        return "", -9.0, 0.0, 0.0
    segs = res.get("segments") or []
    if not segs:
        return "", -9.0, 0.0, 0.0
    text = "".join(s.get("text") or "" for s in segs).strip()
    lp = float(np.mean([s.get("avg_logprob", -9.0) for s in segs]))
    return text, lp, float(segs[0].get("start", 0.0)), float(segs[-1].get("end", 0.0))


def plausible(text: str, dur: float) -> bool:
    t = re.sub(r"[\s，。！？、；：“”‘’\"'·~…—,.!?;:()（）]", "", text)
    if not (4 <= len(t) <= 60):
        return False
    rate = len(t) / max(dur, 0.1)
    if not (1.2 <= rate <= 7.5):
        return False
    if re.search(r"(.)\1{3,}", t):          # stutter / hallucination
        return False
    if any(k in text for k in ("[", "（", "(", "字幕", "订阅")):
        return False
    return True


PUNCT_MAP = str.maketrans({",": "，", "?": "？", "!": "！", ";": "；",
                           ":": "：", "(": "（", ")": "）"})


def tidy(text: str) -> str:
    """Half-width ASR punctuation -> full-width, collapse spaces, close sentence."""
    t = re.sub(r"\s+", "", (text or "").translate(PUNCT_MAP)).strip()
    if t and t[-1] not in "。！？…":
        t += "。"
    return t


def _strip_punct(text: str) -> str:
    return re.sub(r"[\s，。！？、；：“”‘’\"'·~…—,.!?;:()（）]", "", text or "")


# --- official voice text (exact transcripts from the game data) -----------
CHARTABLE_URL = ("https://raw.githubusercontent.com/rmxlinux/EndfieldData/"
                 "main/TableCfg/CharacterTable.json")
I18N_CN_URL = ("https://raw.githubusercontent.com/rmxlinux/EndfieldData/"
               "main/TableCfg/I18nTextTable_CN.json")
OFFICIAL_CACHE = os.path.join(CACHE_DIR, "official_texts.json")


def _download_cached(url: str, path: str) -> bool:
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return True
    try:
        throttle()
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=180) as resp:
            body = resp.read()
        with open(path, "wb") as fh:
            fh.write(body)
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"  [official] download failed: {type(exc).__name__}: {exc}")
        return False


# 官方台词按 charId 兜底映射：管理员男女两形态在 CharacterTable 里同名「管理员」。
CHAR_ID_ALIASES = {
    "chr_0003_endminf": "end_admin_f",
    "chr_0002_endminm": "end_admin_m",
}


def load_official_texts() -> dict[str, list[dict]]:
    """end_id -> [{t: voice title, x: exact CN text}] from the game tables."""
    if os.path.isfile(OFFICIAL_CACHE):
        try:
            return json.load(open(OFFICIAL_CACHE, encoding="utf-8"))
        except Exception:
            pass
    ct_path = os.path.join(CACHE_DIR, "CharacterTable.json")
    i18n_path = os.path.join(CACHE_DIR, "I18nTextTable_CN.json")
    if not (_download_cached(CHARTABLE_URL, ct_path)
            and _download_cached(I18N_CN_URL, i18n_path)):
        return {}
    ct = json.load(open(ct_path, encoding="utf-8"))
    i18n = json.load(open(i18n_path, encoding="utf-8"))

    def txt(node) -> str:
        if not isinstance(node, dict):
            return ""
        t = node.get("text") or ""
        if t:
            return t.strip()
        key = node.get("id")
        if key is None:
            return ""
        v = i18n.get(str(key)) or i18n.get(key)
        if isinstance(v, dict):
            return (v.get("text") or "").strip()
        return v.strip() if isinstance(v, str) else ""

    name_to_id = {name: end_id for end_id, name in ROSTER}
    # 两个管理员都叫「管理员」，只能按 charId 区分
    cid_to_id = {cid: end_id for cid, end_id in CHAR_ID_ALIASES.items()}
    out: dict[str, list[dict]] = {}
    for cid, e in ct.items():
        name = txt(e.get("name"))
        end_id = cid_to_id.get(cid) or name_to_id.get(name)
        if not end_id:
            continue
        lines = []
        for pv in e.get("profileVoice") or []:
            body = txt(pv.get("voiceDesc"))
            if body:
                lines.append({"t": txt(pv.get("voiceTitle")), "x": body})
        if lines:
            out[end_id] = lines
    json.dump(out, open(OFFICIAL_CACHE, "w", encoding="utf-8"),
              ensure_ascii=False)
    log(f"  [official] {len(out)} operators, "
        f"{sum(len(v) for v in out.values())} voice lines")
    return out


def polish_texts(result: dict, only: set[str] | None = None) -> None:
    """Replace ASR text with the exact official line when they clearly match.

    `only` 限定只重写这些 id 的 <id>.txt —— 补抓两个角色时不能顺手改写别的
    参考音色的 prompt 文本（音频没变，文本变了会让 prompt 对不上音频）。
    """
    corpus = load_official_texts()
    if not corpus:
        for end_id, rec in result.items():
            if only is not None and end_id not in only:
                continue
            if rec.get("text"):
                rec["text"] = tidy(rec["text"])
        return
    from difflib import SequenceMatcher
    replaced = 0
    for end_id, rec in result.items():
        if only is not None and end_id not in only:
            continue
        asr = rec.get("text") or ""
        if not asr:
            continue
        dur = float(rec.get("dur") or 0)
        a = _strip_punct(asr)
        best = None
        for line in corpus.get(end_id) or []:
            b = _strip_punct(line["x"])
            if len(b) < 4:
                continue
            # the clip must be long enough to actually contain that line
            if not (0.10 <= dur / len(b) <= 0.60):
                continue
            r = SequenceMatcher(None, a, b).ratio()
            if r >= 0.5 and (best is None or r > best[0]):
                best = (r, line)
        if best:
            # Only trust the official wording when the ASR actually covers the
            # whole line: these compilations sometimes clip the head of a line,
            # and pasting the full official text over a partial clip would make
            # the prompt text say more than the audio does.
            b = _strip_punct(best[1]["x"])
            blocks = SequenceMatcher(None, a, b).get_matching_blocks()
            coverage = sum(bl.size for bl in blocks) / max(1, len(b))
            if coverage >= 0.85:
                rec["asrText"] = tidy(asr)
                rec["text"] = tidy(best[1]["x"])
                rec["officialTitle"] = best[1]["t"]
                rec["match"] = round(best[0], 3)
                replaced += 1
            else:
                rec.pop("match", None)
                rec.pop("officialTitle", None)
                rec.pop("asrText", None)
                rec["text"] = tidy(asr)
                rec["coverage"] = round(coverage, 2)
        else:
            rec.pop("match", None)
            rec.pop("officialTitle", None)
            rec.pop("asrText", None)
            rec["text"] = tidy(asr)
        rec["chars"] = len(rec["text"])
        with open(os.path.join(VOICE_DIR, f"{end_id}.txt"), "w",
                  encoding="utf-8", newline="") as fh:
            fh.write(rec["text"])
    log(f"  [official] exact text for {replaced}/{len(result)} clips")


def choose_take(x: np.ndarray, sr: int, use_asr: bool = True) -> tuple[Take, str] | None:
    takes = [t for t in pick_takes(x, sr) if t.silence_ratio <= 0.45]
    if not takes:
        return None
    if not use_asr:
        return takes[0], ""
    best = None
    for t in takes:
        text, lp, t0, t1 = transcribe(t.audio, TARGET_SR)
        if lp < -1.1 or not plausible(text, t.dur):
            continue
        # Trim to the spoken extent reported by ASR so the transcript and the
        # audio describe exactly the same span (no clipped first phoneme).
        a0 = max(0.0, t0 - 0.05)
        a1 = min(t.dur, t1 + 0.15)
        seg = t.audio[int(a0 * TARGET_SR):int(a1 * TARGET_SR)]
        dur = len(seg) / TARGET_SR
        if not (DUR_MIN <= dur <= DUR_MAX):
            continue
        trimmed = Take(start=t.start + a0, dur=dur, f0=t.f0, f0_std=t.f0_std,
                       rms_db=t.rms_db, silence_ratio=t.silence_ratio,
                       score=t.score, audio=seg)
        score = t.score + (lp + 1.0) * 2.0
        if best is None or score > best[0]:
            best = (score, trimmed, text)
    if best is None:
        return None
    return best[1], tidy(best[2])


def write_wav(path: str, x: np.ndarray) -> None:
    import soundfile as sf
    y = np.asarray(x, dtype=np.float32)
    peak = float(np.abs(y).max())
    if peak > 1e-3:
        y = y * (TARGET_PEAK / peak)
    tmp = path + ".tmp"
    sf.write(tmp, np.clip(y, -1, 1), TARGET_SR, subtype="PCM_16", format="WAV")
    os.replace(tmp, path)


def gender_of(f0: float) -> str:
    if f0 < 150:
        return "male"
    if f0 > 165:
        return "female"
    return "neutral"


# Characters that appear in story data but have no voice lines of their own.
# `char_007_closre` is Closure's story art id (her playable operator voice is
# char_4228_closur); `char_016_medic` is the generic "医疗干员/Medic" NPC, which
# Arknights never voiced, so it borrows a neutral Endfield female timbre.
ALIAS_SOURCES = [
    ("char_007_closre", "char_4228_closur"),
    ("char_016_medic", "end_liino"),
]


def make_aliases(force: bool = False) -> int:
    done = 0
    for target, source in ALIAS_SOURCES:
        sw = os.path.join(VOICE_DIR, f"{source}.wav")
        st = os.path.join(VOICE_DIR, f"{source}.txt")
        tw = os.path.join(VOICE_DIR, f"{target}.wav")
        tt = os.path.join(VOICE_DIR, f"{target}.txt")
        if not (os.path.isfile(sw) and os.path.isfile(st)):
            log(f"[alias] {target}: source {source} missing, skipped")
            continue
        if os.path.isfile(tw) and os.path.isfile(tt) and not force:
            log(f"[alias] {target}: exists ({os.path.getsize(tw)} B), skipped")
            done += 1
            continue
        shutil.copyfile(sw, tw)
        shutil.copyfile(st, tt)
        log(f"[alias] {target} <- {source} ({os.path.getsize(tw)} B)")
        done += 1
    return done


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    global FFMPEG
    ap = argparse.ArgumentParser(description="Endfield CN voice pool for NPC/narration")
    ap.add_argument("--limit", type=int, default=0, help="only first N operators")
    ap.add_argument("--force", action="store_true", help="rebuild existing wavs")
    ap.add_argument("--list", action="store_true", help="resolve videos only")
    ap.add_argument("--no-asr", action="store_true",
                    help="pick clips without transcripts (run --transcribe-only later)")
    ap.add_argument("--transcribe-only", action="store_true",
                    help="only (re)write <id>.txt for existing end_*.wav")
    ap.add_argument("--aliases", action="store_true",
                    help="only create the two story-id alias voices")
    ap.add_argument("--only", default="",
                    help="逗号分隔 end_id，只处理这几个（补抓单个角色用）")
    ap.add_argument("--asr-cpu", action="store_true",
                    help="ASR 走 CPU（不占显卡）")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    os.makedirs(CACHE_DIR, exist_ok=True)
    if args.aliases:
        make_aliases(force=args.force)
        return 0
    FFMPEG = find_ffmpeg()
    if not FFMPEG:
        log("[fatal] ffmpeg not found")
        return 2

    picks: dict = {}
    if os.path.isfile(PICK_CACHE):
        try:
            picks = json.load(open(PICK_CACHE, encoding="utf-8"))
        except Exception:
            picks = {}
    roster = ROSTER[: args.limit] if args.limit > 0 else ROSTER
    if args.only:
        want = {x.strip() for x in args.only.split(",") if x.strip()}
        roster = [(i, n) for i, n in roster if i in want]
        missing = want - {i for i, _n in roster}
        if missing:
            log(f"[only] 不在 ROSTER 里: {sorted(missing)}")
    if args.asr_cpu:
        _ASR["cpu"] = True

    result: dict[str, dict] = {}
    if os.path.isfile(OUT_JSON):
        try:
            result = json.load(open(OUT_JSON, encoding="utf-8"))
        except Exception:
            result = {}

    total = len(roster)
    ok = fail = skip = 0

    if args.transcribe_only:
        import soundfile as sf
        for i, (end_id, name) in enumerate(roster, 1):
            wav_path = os.path.join(VOICE_DIR, f"{end_id}.wav")
            if not os.path.isfile(wav_path):
                continue
            x, sr = sf.read(wav_path, dtype="float32")
            if x.ndim > 1:
                x = x.mean(1)
            text, lp, _t0, _t1 = transcribe(x.astype(np.float32), sr)
            if not plausible(text, len(x) / sr):
                log(f"[{i:>2}/{total}] {end_id:<18} ASR rejected (lp={lp:.2f})")
                continue
            with open(os.path.join(VOICE_DIR, f"{end_id}.txt"), "w",
                      encoding="utf-8", newline="") as fh:
                fh.write(text)
            rec = result.setdefault(end_id, {"name": name,
                                             "sourceUrl": "", "dur": round(len(x) / sr, 2),
                                             "file": f"{end_id}.wav"})
            rec.update({"text": text, "chars": len(text), "asrLogprob": round(lp, 3)})
            log(f"[{i:>2}/{total}] {end_id:<18} ({len(x)/sr:.2f}s lp={lp:.2f}) {text}")
        polish_texts(result, only={i for i, _n in roster})
        json.dump(result, open(OUT_JSON, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        log(f"transcribed {sum(1 for v in result.values() if v.get('text'))} clips")
        return 0
    for i, (end_id, name) in enumerate(roster, 1):
        wav_path = os.path.join(VOICE_DIR, f"{end_id}.wav")
        if os.path.isfile(wav_path) and not args.force and end_id in result:
            skip += 1
            log(f"[{i:>2}/{total}] {end_id:<18} skip (exists, {result[end_id]['dur']}s)")
            continue
        log(f"[{i:>2}/{total}] {end_id:<18} {name}: resolving video...")
        video = resolve_video(end_id, name, picks)
        if not video:
            fail += 1
            log(f"           no usable CN voice compilation video")
            continue
        log(f"           {video['bvid']} {video['secs']}s {video['author']} | "
            f"{video['title'][:46]}")
        if args.list:
            continue
        m4a = download_audio(end_id, video["url"])
        if not m4a:
            fail += 1
            continue
        try:
            x, sr = decode_audio(m4a)
        except Exception as exc:  # noqa: BLE001
            fail += 1
            log(f"           decode failed: {exc}")
            continue
        chosen = choose_take(x, sr, use_asr=not args.no_asr)
        if not chosen:
            fail += 1
            log(f"           no clean {DUR_MIN}-{DUR_MAX}s segment"
                f"{'' if args.no_asr else ' with a usable transcript'}"
                f" ({len(x)/sr:.0f}s audio)")
            continue
        take, text = chosen
        write_wav(wav_path, take.audio)
        if text:
            with open(os.path.join(VOICE_DIR, f"{end_id}.txt"), "w",
                      encoding="utf-8", newline="") as fh:
                fh.write(text)
        result[end_id] = {
            "name": name,
            "sourceUrl": video["url"],
            "dur": round(take.dur, 2),
            "file": f"{end_id}.wav",
            "text": text,
            "chars": len(text),
            "gender": gender_of(take.f0),
            "f0": round(take.f0, 1),
            "start": round(take.start, 2),
            "silence": round(take.silence_ratio, 3),
            "bvid": video["bvid"],
            "videoTitle": video["title"],
            "videoAuthor": video["author"],
            "fetchedAt": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        }
        ok += 1
        log(f"           -> {take.dur:.2f}s @{take.start:.1f}s f0={take.f0:.0f}Hz "
            f"({gender_of(take.f0)}) :: {text}")

    # keep the pick cache for reproducible re-runs
    json.dump(picks, open(PICK_CACHE, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

    if not args.list:
        polish_texts(result, only={i for i, _n in roster})
        json.dump(result, open(OUT_JSON, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        log("")
        log("=" * 62)
        log(f"new {ok}  skipped {skip}  failed {fail}  total on disk {len(result)}")
        if result:
            male = sum(1 for v in result.values() if v["gender"] == "male")
            female = sum(1 for v in result.values() if v["gender"] == "female")
            durs = [v["dur"] for v in result.values()]
            log(f"male {male}  female {female}  "
                f"dur {min(durs):.2f}-{max(durs):.2f}s avg {sum(durs)/len(durs):.2f}s")
        log(f"manifest: {os.path.relpath(OUT_JSON, ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
