#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a TTS reference voice library for the offline TerraStory player.

For every operator (charId) present in the CN charword table, download up to
three candidate voice lines, decode them, convert to 24 kHz mono PCM16, pick
the take whose duration is closest to 5 s (preferring the 3.5-8 s window) and
write:

    data/voices/<charId>.wav   # 24 kHz mono PCM16, peak normalized to 0.7
    data/voices/<charId>.txt   # exact transcript, UTF-8, single line
    data/voices/manifest.json  # summary

Existing targets are skipped by default, so the script is safely re-runnable.

Usage:
    python pipeline/fetch_voices.py                 # full run
    python pipeline/fetch_voices.py --limit 10      # first 10 operators
    python pipeline/fetch_voices.py --workers 8     # concurrency (default 8)
    python pipeline/fetch_voices.py --force         # rebuild existing files
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pipeline.build_name_map import load_excel_table, table_sources  # noqa: E402

VOICE_DIR = os.path.join(ROOT, "data", "voices")
CACHE_DIR = os.path.join(VOICE_DIR, ".cache")

# 中文语音包。注意：ArknightsAssets2 的 voice 分支文件名也是 cn_XXX，
# 但内容是日配（whisper 实测语种=ja），拿它当参考会让克隆出「外国人中文」。
# Aceship/Arknight-voices 的 voice_cn/ 才是真中文（语种=zh）。
# PRTS CDN 的 voice_cn/ 是**完整的中配语音包**（445 个干员，含新异格）。
# 注意区分：same CDN 的 audio/voice/ 是日配（文件名也是 cn_XXX，内容是日语）。
AUDIO_BASE = "https://torappu.prts.wiki/assets/audio/voice_cn"

TARGET_SR = 24000
TARGET_PEAK = 0.7
PEAK_EPS = 0.001
DUR_MIN = 3.5
DUR_MAX = 8.0
DUR_IDEAL = 5.0
MAX_CANDIDATES = 3
# PRTS 的 voice_cn 里有大量 57 字节的「空 MP3 占位」（只有 ID3 头没有音频），
# 所以必须多试几条：按优先级排好后逐条尝试，凑够 MAX_CANDIDATES 条可用就停。
MAX_TRIES = 16
# 小于这个字节数的一律当作占位/损坏（正常语音 15-300 KB）
MIN_AUDIO_BYTES = 5000
# PRTS 在突发请求下会返回 57 字节的空 MP3（ID3 头 + 无音频）当限流占位，
# 等几秒再请求就正常了 —— 所以按"可重试"处理，不能当文件不存在。
STUB_RETRY = 4
STUB_DELAY = (1.5, 4.0, 8.0, 15.0)
# 全局最小请求间隔（秒），压住突发，避免触发 CDN 限流
MIN_INTERVAL = 0.12
TEXT_MIN, TEXT_MAX = 12, 45
# Median speech rate measured on this corpus (s per text char); used only to
# rank candidate lines by likely duration, never to hard-filter them.
RATE_S_PER_CHAR = 0.279
# Predicted duration band treated as "plausibly 3.5-8 s already".
PRED_LO, PRED_HI = 3.2, 8.6
LEN_DIVERSITY = 5          # keep the 3 picks spread out in text length

TITLE_PRIORITY = [
    "任命助理",
    "交谈1",
    "交谈2",
    "交谈3",
    "信赖提升后交谈1",
    "闲置",
    "编入队伍",
    "作战中1",
]
TITLE_RANK = {t: i for i, t in enumerate(TITLE_PRIORITY)}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) terrastory-voice-builder/1.0"

_THROTTLE_LOCK = threading.Lock()
_LAST_REQ = [0.0]


def _throttle() -> None:
    """全局最小间隔，防止突发触发 CDN 限流。"""
    with _THROTTLE_LOCK:
        now = time.time()
        wait = MIN_INTERVAL - (now - _LAST_REQ[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_REQ[0] = time.time()
RETRIES = 3
TIMEOUT = 40.0
# Delay between retries (seconds); index = attempt number.
RETRY_DELAY = (0.0, 1.0, 2.5)

_PRINT_LOCK = threading.Lock()


def log(msg: str) -> None:
    with _PRINT_LOCK:
        print(msg, flush=True)


# --------------------------------------------------------------------------
# Audio helpers
# --------------------------------------------------------------------------

def find_ffmpeg() -> str | None:
    """Locate ffmpeg without hardcoding a single path that may not exist."""
    env = os.environ.get("FFMPEG")
    if env and os.path.isfile(env):
        return env
    candidates = [
        r"F:\commuting\audiobook_tool\bin\ffmpeg.exe",
        os.path.join(ROOT, "bin", "ffmpeg.exe"),
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    found = shutil.which("ffmpeg")
    return found or None


FFMPEG = None  # resolved in main()


def _read_audio_soundfile(data: bytes) -> tuple[np.ndarray, int] | None:
    try:
        import soundfile as sf
        with sf.SoundFile(io.BytesIO(data)) as f:
            sr = int(f.samplerate)
            x = f.read(dtype="float32", always_2d=True)
        if x.size == 0:
            return None
        return x.mean(axis=1), sr
    except Exception:
        return None


def _read_audio_ffmpeg(data: bytes) -> tuple[np.ndarray, int] | None:
    """Decode arbitrary audio bytes to float32 mono via ffmpeg -> WAV pipe."""
    if not FFMPEG:
        return None
    src = None
    try:
        fd, src = tempfile.mkstemp(suffix=".mp3", dir=CACHE_DIR)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        proc = subprocess.run(
            [FFMPEG, "-v", "error", "-nostdin", "-i", src,
             "-f", "wav", "-acodec", "pcm_s16le", "-ac", "1", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        out = io.BytesIO(proc.stdout)
        import wave
        with wave.open(out, "rb") as wf:
            sr = wf.getframerate()
            nch = wf.getnchannels()
            width = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
        if width != 2 or not raw:
            return None
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if nch > 1:
            x = x.reshape(-1, nch).mean(axis=1)
        return x, int(sr)
    except Exception:
        return None
    finally:
        if src and os.path.exists(src):
            try:
                os.remove(src)
            except OSError:
                pass


def decode_audio(data: bytes) -> tuple[np.ndarray, int]:
    """Decode mp3/ogg/wav bytes -> (mono float32 samples, samplerate)."""
    got = _read_audio_soundfile(data)
    if got is None:
        got = _read_audio_ffmpeg(data)
    if got is None:
        raise RuntimeError("decode failed (soundfile + ffmpeg both unavailable)")
    return got


def _resample(x: np.ndarray, sr: int, target: int) -> np.ndarray:
    if sr == target or x.size == 0:
        return x.astype(np.float32, copy=False)
    try:
        from math import gcd
        from scipy.signal import resample_poly
        g = gcd(int(target), int(sr))
        y = resample_poly(x.astype(np.float64), target // g, sr // g)
        return np.asarray(y, dtype=np.float32)
    except Exception:
        # Linear-interpolation fallback: good enough for reference audio.
        n_out = int(round(x.size * target / sr))
        if n_out <= 0:
            return np.zeros(0, dtype=np.float32)
        idx = np.linspace(0.0, x.size - 1, n_out, dtype=np.float64)
        return np.interp(idx, np.arange(x.size, dtype=np.float64),
                         x.astype(np.float64)).astype(np.float32)


def to_24k_mono(x: np.ndarray, sr: int) -> np.ndarray:
    y = _resample(np.asarray(x, dtype=np.float32), sr, TARGET_SR)
    if y.size == 0:
        return y
    peak = float(np.max(np.abs(y)))
    if peak > PEAK_EPS:
        y = y * (TARGET_PEAK / peak)
    return y.astype(np.float32, copy=False)


def write_wav(path: str, x: np.ndarray) -> None:
    import soundfile as sf
    tmp = path + ".tmp"
    sf.write(tmp, np.clip(x, -1.0, 1.0), TARGET_SR,
             subtype="PCM_16", format="WAV")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Network helpers
# --------------------------------------------------------------------------

def http_get(url: str) -> bytes:
    """GET with up to RETRIES attempts.

    raw.githubusercontent.com occasionally answers 404/429 while throttling, so
    even a 404 is retried; a genuinely missing file just costs the retries.
    """
    last: Exception | None = None
    for attempt in range(RETRIES):
        delay = RETRY_DELAY[min(attempt, len(RETRY_DELAY) - 1)]
        if delay:
            time.sleep(delay)
        try:
            _throttle()
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read()
            if not body:
                raise RuntimeError("empty body")
            return body
        except urllib.error.HTTPError as exc:
            last = RuntimeError(f"http-{exc.code}")
        except Exception as exc:  # noqa: BLE001 - network errors are expected
            last = exc
    raise RuntimeError(f"download failed after {RETRIES} tries: {last}")


# --------------------------------------------------------------------------
# Table loading / candidate selection
# --------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"[%{}$<>\[\]]|待补充|占位|TODO", re.I)


def clean_text(raw: str) -> str:
    t = (raw or "").replace("\u200b", "").strip()
    t = re.sub(r"[\r\n\t]+", "", t)
    return t


def _char_words(data) -> dict:
    words = data.get("charWords") if isinstance(data, dict) else None
    if not isinstance(words, dict) or not words:
        raise ValueError("语音表为空")
    # charId 也用于本地音色文件名。除干员外，国服表还包含 ac_s_closur。
    for row in words.values():
        if (not isinstance(row, dict)
                or not isinstance(row.get("charId"), str)
                or not re.fullmatch(r"(?:char|ac)_[a-zA-Z0-9_]{1,96}", row["charId"])
                or not all(isinstance(row.get(k), str)
                           for k in ("voiceTitle", "voiceText", "voiceAsset"))):
            raise ValueError("语音表格式错误")
    if not any(row["voiceTitle"] in TITLE_RANK and row["voiceText"].strip()
               and row["voiceAsset"].replace("\\", "/").startswith(row["charId"] + "/")
               for row in words.values()):
        raise ValueError("语音表中没有可用的中文干员台词")
    return words


def load_table() -> dict[str, Any]:
    return load_excel_table(Path(CACHE_DIR) / "charword_table.json",
                            table_sources("charword_table.json"), _char_words,
                            Path(ROOT) / "cw.json")


@dataclass
class Candidate:
    voice_id: str
    title: str
    text: str
    asset: str          # e.g. char_102_texas/CN_001
    url: str
    rank: int
    text_len: int
    src_rel: str = ""   # e.g. char_102_texas/cn_001.mp3 (for the manifest)


@dataclass
class CharResult:
    char_id: str
    status: str                       # written | exists | failed | no-candidate
    title: str = ""
    src: str = ""
    dur: float = 0.0
    chars: int = 0
    reason: str = ""


def build_candidates(entries: list[dict]) -> list[Candidate]:
    pool: list[dict] = []
    seen: set[str] = set()
    for w in entries:
        title = (w.get("voiceTitle") or "").strip()
        if title not in TITLE_RANK:
            continue
        text = clean_text(w.get("voiceText") or "")
        if not (TEXT_MIN <= len(text) <= TEXT_MAX):
            continue
        if _PLACEHOLDER.search(text):
            continue
        asset = (w.get("voiceAsset") or "").strip()
        if not asset:
            continue
        # charword_table also carries alternate voice packs (dialect / variant
        # flavour) under a different directory, e.g. char_X_CN_TOPOLECT/CN_001.
        # Those audio files are not the character's standard CN voice (and are
        # usually missing from the sound_beta_2 tree), so only keep the
        # character's own directory; this also de-duplicates repeated voiceIds.
        char_id = str(w.get("charId") or "")
        if asset.replace("\\", "/").split("/")[0] != char_id:
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_]+[/\\][a-zA-Z0-9_-]+", asset):
            continue
        voice_id = str(w.get("voiceId") or "")
        key = voice_id or asset
        if key in seen:
            continue
        seen.add(key)
        pool.append({"w": w, "title": title, "text": text, "asset": asset})
    if not pool:
        return []

    # A line's text length predicts its duration only roughly (this corpus runs
    # 0.21-0.39 s/char), so a 45-char line is almost never a 3.5-8 s reference.
    # Walk the title priority order, but promote lines that plausibly already
    # land in the duration window, and keep the picks spread in length so the
    # three downloads hedge the unknown speaking rate of each operator.
    def predicted(text: str) -> float:
        return len(text) * RATE_S_PER_CHAR

    for p in pool:
        pred = predicted(p["text"])
        p["plausible"] = PRED_LO <= pred <= PRED_HI
        p["distance"] = abs(pred - DUR_IDEAL)
        p["rank"] = TITLE_RANK[p["title"]]

    ordered = sorted(pool, key=lambda p: (not p["plausible"], p["rank"],
                                          p["distance"], p["asset"]))
    picks: list[dict] = []
    for p in ordered:
        if len(picks) >= MAX_CANDIDATES:
            break
        if len(picks) < MAX_CANDIDATES and p["plausible"] and all(
                abs(len(p["text"]) - len(q["text"])) >= LEN_DIVERSITY
                for q in picks):
            picks.append(p)
    # Fill any remaining slots in plain title-priority order.
    for p in ordered:
        if len(picks) >= MAX_CANDIDATES:
            break
        if p not in picks:
            picks.append(p)
    picks.sort(key=lambda p: p["rank"])

    out: list[Candidate] = []
    for p in picks:
        w = p["w"]
        vasset = p["asset"]
        directory, _, filename = vasset.replace("\\", "/").partition("/")
        if not directory:
            directory, filename = (w.get("charId") or ""), vasset
        # PRTS 路径：<charId>/cn_010.mp3（小写）
        src_rel = f"{directory}/{filename.lower()}.mp3"
        url = f"{AUDIO_BASE}/{src_rel}"
        out.append(Candidate(
            voice_id=str(w.get("voiceId") or ""),
            title=p["title"],
            text=p["text"],
            asset=vasset,
            url=url,
            rank=TITLE_RANK[p["title"]],
            text_len=len(p["text"]),
            src_rel=src_rel,
        ))
    return out[:MAX_TRIES]


# --------------------------------------------------------------------------
# Per-operator work
# --------------------------------------------------------------------------

def pick_take(takes: list[tuple[Candidate, np.ndarray]]) -> tuple[Candidate, np.ndarray]:
    """Prefer the take closest to 5 s inside [3.5, 8]; else closest overall."""
    def dur_of(item: tuple[Candidate, np.ndarray]) -> float:
        return len(item[1]) / TARGET_SR

    in_range = [t for t in takes if DUR_MIN <= dur_of(t) <= DUR_MAX]
    pool = in_range or takes
    return min(pool, key=lambda t: abs(dur_of(t) - DUR_IDEAL))


def process_char(char_id: str, entries: list[dict], force: bool) -> CharResult:
    wav_path = os.path.join(VOICE_DIR, f"{char_id}.wav")
    txt_path = os.path.join(VOICE_DIR, f"{char_id}.txt")

    if not force and os.path.isfile(wav_path) and os.path.isfile(txt_path):
        dur = 0.0
        chars = 0
        try:
            import soundfile as sf
            info = sf.info(wav_path)
            dur = round(info.frames / float(info.samplerate), 2)
        except Exception:
            pass
        try:
            with open(txt_path, "r", encoding="utf-8") as fh:
                chars = len(fh.read().strip())
        except Exception:
            pass
        return CharResult(char_id, "exists", dur=dur, chars=chars)

    cands = build_candidates(entries)
    if not cands:
        return CharResult(char_id, "no-candidate", reason="no usable line")

    takes: list[tuple[Candidate, np.ndarray]] = []
    errors: list[str] = []
    for cand in cands:
        if len(takes) >= MAX_CANDIDATES:
            break
        try:
            raw = b""
            for attempt in range(STUB_RETRY):
                raw = http_get(cand.url)
                if len(raw) >= MIN_AUDIO_BYTES:
                    break
                # 57 字节空 MP3 = CDN 限流占位，等一下再试
                time.sleep(STUB_DELAY[min(attempt, len(STUB_DELAY) - 1)])
            if len(raw) < MIN_AUDIO_BYTES:
                errors.append(f"{cand.voice_id}:stub({len(raw)}B)")
                continue
            samples, sr = decode_audio(raw)
            y = to_24k_mono(samples, sr)
            if y.size < TARGET_SR * 0.3:          # <0.3 s: junk / broken file
                raise RuntimeError(f"too short ({y.size / TARGET_SR:.2f}s)")
            takes.append((cand, y))
        except Exception as exc:  # noqa: BLE001 - one bad take must not kill the char
            errors.append(f"{cand.voice_id}:{exc}")

    if not takes:
        return CharResult(char_id, "failed", reason="; ".join(errors) or "no take")

    cand, audio = pick_take(takes)
    write_wav(wav_path, audio)
    tmp_txt = txt_path + ".tmp"
    with open(tmp_txt, "w", encoding="utf-8", newline="") as fh:
        fh.write(cand.text)
    os.replace(tmp_txt, txt_path)

    return CharResult(
        char_id, "written",
        title=cand.title,
        src=cand.src_rel,
        dur=round(len(audio) / TARGET_SR, 2),
        chars=len(cand.text),
    )


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    global FFMPEG, TEXT_MIN, TEXT_MAX
    ap = argparse.ArgumentParser(
        description="Build the TerraStory TTS reference voice library.")
    ap.add_argument("--limit", type=int, default=0,
                    help="process at most N operators (0 = all)")
    ap.add_argument("--workers", type=int, default=8,
                    help="download workers (default 8)")
    ap.add_argument("--force", action="store_true",
                    help="rebuild files even when the target already exists")
    ap.add_argument("--text-min", type=int, default=0,
                    help="override TEXT_MIN (relaxed pass for hard-to-fill operators)")
    ap.add_argument("--text-max", type=int, default=0,
                    help="override TEXT_MAX")
    ap.add_argument("--only", default="",
                    help="逗号分隔的 charId，只处理这些干员（补漏用）")
    args = ap.parse_args(argv)

    try:  # Chinese output on a cp936 console must not crash the run
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if args.text_min:
        TEXT_MIN = args.text_min
    if args.text_max:
        TEXT_MAX = args.text_max
    log(f"[cfg] text range {TEXT_MIN}-{TEXT_MAX}")

    os.makedirs(VOICE_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    FFMPEG = find_ffmpeg()

    try:
        import soundfile  # noqa: F401
        sf_ok = True
    except Exception:
        sf_ok = False
    if not sf_ok and not FFMPEG:
        log("[fatal] neither soundfile nor ffmpeg is available")
        return 2

    char_words = load_table()
    grouped: dict[str, list[dict]] = {}
    for w in char_words.values():
        cid = w.get("charId")
        if cid:
            grouped.setdefault(cid, []).append(w)

    char_ids = sorted(grouped)
    if args.limit and args.limit > 0:
        char_ids = char_ids[: args.limit]

    total = len(char_ids)
    log(f"[init] operators={total} (table={len(char_words)} lines) "
        f"workers={args.workers} ffmpeg={FFMPEG or 'not-found'} "
        f"soundfile={'ok' if sf_ok else 'missing'}")

    only = {x.strip() for x in (args.only or "").split(",") if x.strip()}
    if only:
        char_ids = [c for c in char_ids if c in only]
        log(f"[only] 只处理 {len(char_ids)} 个：{sorted(char_ids)}")

    results: list[CharResult] = []
    t0 = time.time()
    done = 0
    counts = {"written": 0, "exists": 0, "failed": 0, "no-candidate": 0}

    with cf.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(process_char, cid, grouped[cid], args.force): cid
            for cid in char_ids
        }
        for fut in cf.as_completed(futures):
            cid = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:  # noqa: BLE001 - never abort the batch
                res = CharResult(cid, "failed", reason=f"{type(exc).__name__}: {exc}")
            results.append(res)
            counts[res.status] = counts.get(res.status, 0) + 1
            done += 1
            if done % 25 == 0 or done == total:
                el = time.time() - t0
                rate = done / el if el > 0 else 0.0
                log(f"[{done:>4}/{total}] written={counts['written']} "
                    f"exists={counts['exists']} failed={counts['failed']} "
                    f"nocand={counts['no-candidate']} "
                    f"{el:5.1f}s ({rate:.1f}/s)")

    # ------------------------------------------------------------------
    # Manifest
    # ------------------------------------------------------------------
    old_index: dict[str, Any] = {}
    index_path = os.path.join(CACHE_DIR, "chosen.json")
    if os.path.isfile(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as fh:
                old_index = json.load(fh)
        except Exception:
            old_index = {}

    for res in results:                     # refresh the sidecar index
        if res.status == "written":
            old_index[res.char_id] = {"title": res.title, "src": res.src,
                                      "dur": res.dur, "chars": res.chars}

    # Build the manifest from what is actually on disk: a --limit run, or a run
    # that skips existing files, must never shrink or invent entries.
    voices: list[dict] = []
    for name in sorted(os.listdir(VOICE_DIR)):
        if not name.endswith(".wav"):
            continue
        char_id = name[:-4]
        if char_id.startswith("_") or char_id.startswith("end_"):
            # _npc and other reserved voices; end_* is the Endfield NPC pool
            # built by pipeline/fetch_endfield_voices.py (separate manifest).
            continue
        wav_path = os.path.join(VOICE_DIR, name)
        txt_path = os.path.join(VOICE_DIR, f"{char_id}.txt")
        if not os.path.isfile(txt_path):
            continue
        try:
            import soundfile as sf
            info = sf.info(wav_path)
            dur = round(info.frames / float(info.samplerate), 2)
        except Exception:
            continue
        if dur <= 0:
            continue
        try:
            with open(txt_path, "r", encoding="utf-8") as fh:
                chars = len(fh.read().strip())
        except Exception:
            chars = 0
        meta = old_index.get(char_id, {})
        voices.append({
            "charId": char_id,
            "title": meta.get("title", ""),
            "src": meta.get("src", ""),
            "dur": dur,
            "chars": chars,
            "file": name,
        })

    # Drop sidecar entries whose files are gone.
    disk_ids = {v["charId"] for v in voices}
    old_index = {k: v for k, v in old_index.items() if k in disk_ids}
    with open(index_path, "w", encoding="utf-8") as fh:
        json.dump(old_index, fh, ensure_ascii=False, indent=1)

    manifest = {
        "builtAt": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "count": len(voices),
        "voices": voices,
    }
    man_path = os.path.join(VOICE_DIR, "manifest.json")
    tmp_man = man_path + ".tmp"
    with open(tmp_man, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    os.replace(tmp_man, man_path)

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------
    durs = [v["dur"] for v in voices]
    in_range = sum(1 for d in durs if DUR_MIN <= d <= DUR_MAX)
    bad = [r for r in results if r.status in ("failed", "no-candidate")]

    log("")
    log("=" * 62)
    log(f"manifest      : {os.path.relpath(man_path, ROOT)}")
    log(f"voices        : {len(voices)}")
    log(f"written/exists: {counts['written']} / {counts['exists']}")
    if durs:
        log(f"duration      : min={min(durs):.2f}s max={max(durs):.2f}s "
            f"avg={sum(durs)/len(durs):.2f}s in-range={in_range} "
            f"({in_range/max(1,len(durs))*100:.1f}%)")
    log(f"failed        : {counts['failed']}")
    log(f"no-candidate  : {counts['no-candidate']}")
    log(f"elapsed       : {time.time() - t0:.1f}s")
    if bad:
        log("")
        log(f"--- failure list ({len(bad)}) ---")
        for r in sorted(bad, key=lambda r: r.char_id):
            log(f"  {r.char_id:<24} {r.status:<13} {r.reason[:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
