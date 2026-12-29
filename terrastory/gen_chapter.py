"""按章生成配音（GLM-TTS 逐句克隆）。

这个脚本跑在 GLM 环境里（F:\\commuting\\envs\\glm），由 app 以子进程方式调起。
模型只加载一次，然后逐句合成；已存在的 wav 会跳过（可断点续跑）。

用法:
    python -m terrastory.gen_chapter --scene-id ak_obt_guide_beg_0_welcome_to_guide
    python -m terrastory.gen_chapter --scene-id <id> --limit 10 --force
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terrastory import config, library, tn, voice_quality  # noqa: E402


# ---------------------------------------------------------------- GLM 载入
def load_glm():
    """在 GLM 代码目录里载入模型（ckpt/ 是指向基础权重的 junction）。"""
    code = config.GLM_CODE
    if not (code / "ckpt").exists():
        raise RuntimeError(
            f"{code / 'ckpt'} 不存在，先跑一次 glm_say.py 让它建立 junction"
        )
    sys.path.insert(0, str(code))
    cwd = os.getcwd()
    os.chdir(code)
    try:
        import glmtts_inference as gi  # noqa: PLC0415
        from utils import seed_util  # noqa: PLC0415

        frontend, text_frontend, speech_tokenizer, llm, token2wav = gi.load_models(
            use_phoneme=False, sample_rate=config.SAMPLE_RATE
        )
        # 单块生成：整句一次出，prompt 始终用真实参考音频
        text_frontend.split_by_len = lambda text, min_text_len=30, max_text_len=60: [text]
        return gi, seed_util, frontend, text_frontend, llm, token2wav
    finally:
        os.chdir(cwd)


class VoiceBank:
    """把参考音频预编码成 prompt 特征，同一音色只算一次。"""

    def __init__(self, gi, frontend, text_frontend):
        self.gi = gi
        self.frontend = frontend
        self.text_frontend = text_frontend
        self._cache: dict[str, dict] = {}

    def get(self, voice_id: str) -> dict:
        if voice_id in self._cache:
            return self._cache[voice_id]
        wav = config.VOICES / f"{voice_id}.wav"
        txt = config.VOICES / f"{voice_id}.txt"
        if not wav.is_file():
            wav = config.VOICES / "_npc.wav"
            txt = config.VOICES / "_npc.txt"
        if not wav.is_file():
            raise FileNotFoundError(f"缺少参考音频: {wav}")
        ref_text = txt.read_text(encoding="utf-8").strip() if txt.is_file() else ""
        if not ref_text:
            raise FileNotFoundError(f"缺少参考文本: {txt}")
        import torch  # noqa: PLC0415

        prompt_text = self.text_frontend.text_normalize(ref_text)
        prompt_text_token = self.frontend._extract_text_token(prompt_text + " ")
        prompt_speech_token = self.frontend._extract_speech_token([str(wav)])
        speech_feat = self.frontend._extract_speech_feat(
            str(wav), sample_rate=config.SAMPLE_RATE
        )
        embedding = self.frontend._extract_spk_embedding(str(wav))
        toks = [prompt_speech_token.squeeze().tolist()]
        bank = {
            "wav": str(wav),
            "text": ref_text,
            "prompt_text": prompt_text,
            "prompt_text_token": prompt_text_token,
            "cache_speech_token": toks,
            "speech_feat": speech_feat,
            "embedding": embedding,
            "flow_prompt_token": torch.tensor(
                toks, dtype=torch.int32
            ).to(self.frontend.device if hasattr(self.frontend, "device") else "cuda"),
        }
        self._cache[voice_id] = bank
        return bank


def synth(gi, frontend, text_frontend, llm, token2wav, bank, text, seed, device):
    import torch  # noqa: PLC0415

    tts_speech, _, _, _ = gi.generate_long(
        frontend=frontend,
        text_frontend=text_frontend,
        llm=llm,
        flow=token2wav,
        text_info=["0", text],
        cache=dict(
            cache_text=[bank["prompt_text"]],
            cache_text_token=[bank["prompt_text_token"]],
            cache_speech_token=[list(bank["cache_speech_token"][0])],
            use_cache=True,
        ),
        embedding=bank["embedding"],
        seed=seed,
        flow_prompt_token=bank["flow_prompt_token"],
        speech_feat=bank["speech_feat"],
        device=device,
        use_phoneme=False,
    )
    return tts_speech.squeeze(0).float().cpu().numpy()


def safe_name(key: str) -> str:
    return key.replace(":", "_").replace("/", "_").replace("\\", "_")


def retained_rows(old, expected, *, force, limit):
    """只有整章重做可以清掉剧本中已不存在的行。限量试配必须保留范围外的索引。"""
    return [row for key, row in old.items() if not force or limit or key in expected]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scene-id", required=True)
    ap.add_argument("--lang", default="zh")
    ap.add_argument("--out", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--restale", action="store_true",
                    help="只重做 TN 文本已变化的句子（改完 tn.py 后用，比 --force 快得多）")
    ap.add_argument("--seed", type=int, default=1234)
    ap.add_argument("--cast-file", default="",
                    help="自定义「说话人 → 音色」映射 JSON（如 {\"旁白\":\"_npc\",\"塔妮\":\"char_4235_thumpy\"}）")
    ap.add_argument("--only-speakers", default="",
                    help="逗号分隔说话人名：只强制重生成这些人的句子，其余句子原样保留")
    ap.add_argument("--only-voices", default="",
                    help="逗号分隔 voiceId：只强制重生成当前 index 里是这些音色的句子")
    ap.add_argument("--force-targets", action="store_true",
                    help="命中句忽略已有 wav 强制重生成（--only-* 默认已开启，此开关用于显式声明）")
    ap.add_argument("--no-force-targets", action="store_true",
                    help="命中句也跳过已有 wav，只补缺失的那几句")
    args = ap.parse_args()

    cast = library.build_cast(args.scene_id, args.lang)
    if args.cast_file:
        try:
            mapping = json.loads(Path(args.cast_file).read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"[cast] 读不了 --cast-file {args.cast_file}: {e}")
        if not isinstance(mapping, dict):
            raise SystemExit("[cast] --cast-file 必须是 {说话人: charId} 对象")
        before = {it["key"]: it["voice"] for it in cast["items"]}
        cast = library.apply_cast_override(cast, mapping)
        changed = sum(1 for it in cast["items"] if before[it["key"]] != it["voice"])
        print(
            f"[cast] 自定义映射 {cast.get('overrideApplied', 0)} 组 / 影响 {changed} 句"
            f" → {json.dumps(cast.get('override') or {}, ensure_ascii=False)}",
            flush=True,
        )
    out_dir = Path(args.out) if args.out else (config.AUDIO / args.scene_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 只重配部分句子：换音色池 / 剔除撞声音色之后，没必要把整章重跑一遍。
    only_speakers = {s.strip() for s in args.only_speakers.split(",") if s.strip()}
    only_voices = {s.strip() for s in args.only_voices.split(",") if s.strip()}
    force_targets = not args.no_force_targets
    if (only_speakers or only_voices) and args.force:
        raise SystemExit(
            "[only] --force 会重跑整章，和 --only-speakers/--only-voices 冲突"
            "（去掉 --force 即可）"
        )

    items = cast["items"]
    expected = {it["key"] for it in items}
    if args.limit > 0:
        items = items[: args.limit]

    idx_path = out_dir / "index.json"
    old = {}
    if idx_path.is_file():
        try:
            old = {it["key"]: it for it in json.loads(idx_path.read_text("utf-8"))["items"]}
        except Exception:  # noqa: BLE001
            old = {}

    # 上一轮被强杀（taskkill /F）时 index 没来得及写，但 wav 已经落盘。
    # 文件名就是 safe_name(key)，所以能把它们认领回来，避免「取消一次就从头再来」。
    adopted = 0
    import soundfile as _sf  # noqa: PLC0415 - 认领/续写都要用
    if old is not None and not args.force and not args.restale:
        for it in items:
            if it["key"] in old:
                continue
            f = out_dir / f"{safe_name(it['key'])}.wav"
            if not f.is_file():
                continue
            try:
                d, _sr = _sf.read(str(f), dtype="float32")
                voice_quality.check(d, _sr)
                dur = float(len(d)) / _sr
            except Exception:  # noqa: BLE001 - 坏文件不认领，下一轮重生成
                continue
            if dur <= 0.05:
                continue
            old[it["key"]] = {
                "key": it["key"], "i": it["i"], "speaker": it["speaker"],
                "voice": it["voice"], "text": it["text"],
                "tn": tn.normalize(it["text"]), "file": f.name, "dur": round(dur, 3),
            }
            adopted += 1
        if adopted:
            print(f"[resume] 认领了 {adopted} 句上轮已生成但没写进 index 的音频", flush=True)

    stale_keys = set()
    if args.restale and old:
        for it in items:
            prev = old.get(it["key"])
            if prev and (prev.get("text") != it["text"] or prev.get("tn") != tn.normalize(it["text"])):
                stale_keys.add(it["key"])
        print(f"[restale] TN 变化需重做 {len(stale_keys)} 句", flush=True)

    targets: set[str] | None = None
    hit_speakers: set[str] = set()
    if only_speakers or only_voices:
        targets = set()
        for key, row in old.items():          # 以 index 为准：它描述的是「磁盘上现在是什么」
            sp = (row.get("speaker") or "").strip()
            if only_voices and (row.get("voice") or "") in only_voices:
                targets.add(key)
            if only_speakers and sp in only_speakers:
                targets.add(key)
                hit_speakers.add(sp)
        for it in items:                       # index 里漏记的句子（从没生成过）
            sp = (it.get("speaker") or "").strip()
            if only_speakers and sp in only_speakers:
                targets.add(it["key"])
                hit_speakers.add(sp)
        if only_speakers:
            missing = sorted(only_speakers - hit_speakers)
            if missing:
                print(f"[only] !! 这些说话人一句都没命中: {missing}", flush=True)
        if not targets:
            print("[only] 没有命中任何句子，什么都不做", flush=True)

    todo = []
    for it in items:
        f = out_dir / f"{safe_name(it['key'])}.wav"
        done = f.is_file() and f.stat().st_size > 1000 and it["key"] in old and it["key"] not in stale_keys
        if done and (targets is None or it["key"] in targets):
            try:
                samples, rate = _sf.read(str(f), dtype="float32")
                voice_quality.check(samples, rate)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"[repair] {it['key']} 需补录：{exc}", flush=True)
                done = False
                if not args.force and old[it["key"]].get("voice"):
                    it = {**it, "voice": old[it["key"]]["voice"]}
        if targets is not None:
            if it["key"] not in targets:      # 不在命中范围：一个字都不动
                continue
            if done and not force_targets:
                continue
            todo.append(it)
        elif not done or args.force:
            todo.append(it)

    if targets is not None:
        want = collections.Counter(it["voice"] for it in todo)
        print(
            f"[only] 命中 {len(targets)} 句 / 实际重生成 {len(todo)} 句 / "
            f"旧音色 {sorted(only_voices) if only_voices else ''} "
            f"说话人 {sorted(hit_speakers) if hit_speakers else ''} / "
            f"新音色 {dict(want)}",
            flush=True,
        )
        stuck = sorted(set(want) & set(library.NPC_RECAST))
        if stuck:
            print(f"[only] !! 要重生成的句子里还有再旅者音色 {stuck}（池子没剔干净？）", flush=True)

    print(
        f"[cast] {args.scene_id} 共 {len(items)} 句 / 需生成 {len(todo)} 句 / "
        f"音色 {cast['voices']} / {cast['chars']} 字",
        flush=True,
    )
    rows = retained_rows(old, expected, force=args.force, limit=args.limit)
    seen = {r["key"] for r in rows}
    gen_s = audio_s = 0.0

    def build_idx() -> dict:
        rs = sorted(rows, key=lambda r: r["i"])
        return {
            "sceneId": args.scene_id,
            "lang": args.lang,
            "title": cast["title"],
            "chapter": cast["chapter"],
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "sampleRate": config.SAMPLE_RATE,
            "engine": "GLM-TTS base (single-chunk)",
            "expectedKeys": sorted(expected),
            "items": rs,
            "totalDur": round(sum(r["dur"] for r in rs), 3),
            "warmRtf": round(gen_s / audio_s, 3) if audio_s else None,
        }

    def flush_index() -> None:
        try:
            pending = idx_path.with_suffix(".json.tmp")
            pending.write_text(json.dumps(build_idx(), ensure_ascii=False, indent=1), encoding="utf-8")
            pending.replace(idx_path)
        except Exception as exc:  # noqa: BLE001 - 写索引失败不该中断生成
            print(f"[warn] 写 index.json 失败：{exc}", flush=True)

    if not todo:
        if adopted:
            flush_index()
        print("[done] 无需生成", flush=True)
        return

    import soundfile as sf  # noqa: PLC0415
    import torch  # noqa: PLC0415
    from terrastory import audio_compat  # noqa: PLC0415

    t0 = time.time()
    audio_compat.install()
    gi, seed_util, frontend, text_frontend, llm, token2wav = load_glm()
    device = gi.DEVICE
    print(f"[glm] ready {time.time()-t0:.1f}s on {device}", flush=True)
    bank = VoiceBank(gi, frontend, text_frontend)
    failed = []
    for n, it in enumerate(todo, 1):
        vt = time.time()
        b = bank.get(it["voice"])
        speak = tn.normalize(it["text"])
        def take(prompt, seed):
            seed_util.set_seed(seed)
            return synth(gi, frontend, text_frontend, llm, token2wav, b, prompt, seed, device)

        try:
            a = voice_quality.generate_checked(take, speak, args.seed, config.SAMPLE_RATE)
        except Exception as e:  # noqa: BLE001
            failed.append(it["key"])
            print(f"  !! {it['key']} 合成失败: {e}", flush=True)
            continue
        f = out_dir / f"{safe_name(it['key'])}.wav"
        tmp = str(f) + ".tmp.wav"
        sf.write(tmp, a, config.SAMPLE_RATE)
        os.replace(tmp, str(f))
        dur = len(a) / config.SAMPLE_RATE
        gen_s += time.time() - vt
        audio_s += dur
        row = {
            "key": it["key"],
            "i": it["i"],
            "speaker": it["speaker"],
            "voice": it["voice"],
            "text": it["text"],
            "tn": speak,
            "file": f.name,
            "dur": round(dur, 3),
        }
        if it["key"] in seen:
            rows = [r for r in rows if r["key"] != it["key"]]
        rows.append(row)
        seen.add(it["key"])
        if n % 5 == 0:
            flush_index()          # 防止中途取消/崩溃导致整章重来
        print(
            f"  {n}/{len(todo)} {it['voice']:22s} {dur:5.2f}s "
            f"gen={time.time()-vt:5.2f}s  {it['text'][:24]}",
            flush=True,
        )

    idx = build_idx()
    pending_index = idx_path.with_suffix(".json.tmp")
    pending_index.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    pending_index.replace(idx_path)
    if failed:
        raise SystemExit(f"有 {len(failed)} 句合成失败，未覆盖原 WAV：{failed[:8]}")
    print(
        f"[done] {len(rows)} 句 / {idx['totalDur']:.1f}s 音频 / "
        f"耗时 {time.time()-t0:.0f}s / RTF {idx['warmRtf']}",
        flush=True,
    )


if __name__ == "__main__":
    main()
