"""合成、断点续跑和成片共用的语音信号检查。"""
from __future__ import annotations

import numpy as np


def check(samples, rate: int) -> None:
    """只拦截无法使用的音频。正常的短语气词无需满足长对白的时长。"""
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim != 1 or rate <= 0 or len(x) < rate * .12:
        raise ValueError("空音频或时长不足 120 ms")
    if not np.isfinite(x).all():
        raise ValueError("音频含无效采样")
    ac = x - x.mean()
    rms = float(np.sqrt(np.mean(ac ** 2)))
    if rms < .01 or np.count_nonzero(np.abs(ac) > .008) < rate * .025:
        raise ValueError(f"近乎静音或仅有瞬态噪声，RMS {rms:.5f}")


def _first_take(samples, rate: int):
    """短句重读只能在两段信号之间有明确静音时分割，无法判断就让调用方报错。"""
    x = np.asarray(samples, dtype=np.float32)
    check(x, rate)
    active = np.flatnonzero(np.abs(x) > max(.008, np.max(np.abs(x)) * .03))
    gaps = np.flatnonzero(np.diff(active) > rate * .18)
    if len(gaps) != 1:
        raise ValueError("重读的短句没有唯一清晰的停顿")
    left, right = active[gaps[0]:gaps[0] + 2]
    a, b = left - active[0], active[-1] - right
    if min(a, b) < max(.08 * rate, .5 * max(a, b)):
        raise ValueError("重读的两段语音长度差异过大")
    cut = (left + right) // 2
    check(x[cut:], rate)
    first = x[max(0, active[0] - int(.18 * rate)):min(cut, left + int(.16 * rate))]
    check(first, rate)
    return first


def _short_output_error(exc: Exception) -> bool:
    """GLM 可能在拼接空输出或处理过短的声学帧时就报错，此时还没有波形可检查。"""
    message = str(exc).strip().lower()
    if message.startswith("argument #"):  # torch 的反射填充会带参数编号
        message = message.partition(":")[2].lstrip()
    return message.startswith((
        "torch.cat(): expected a non-empty list of tensors",
        "stack expects a non-empty tensorlist",
        "need at least one array to concatenate",
        "zero-size array to reduction operation maximum which has no identity",
        "padding size should be less than the corresponding input dimension",
        "empty waveform", "empty audio", "audio is empty",
        "audio is too short", "input length is too short",
    )) or (
        message.startswith("calculated padded input size per channel:")
        and "kernel size can't be greater than actual input size" in message
    )


def generate_checked(render, text: str, seed: int, rate: int):
    """只在语音无效时换种子重试，不在台词里添加其他词句。"""
    short = len(text) <= 8
    for attempt in range(4):
        prompt = text if attempt < 2 else "……" + text + "……"
        try:
            samples = render(prompt, seed + attempt * 1037)
        except (RuntimeError, ValueError) as exc:
            # 只认短句输出的已知错误。显存、模型和运行环境故障应立即交还调用方。
            if not short or not _short_output_error(exc):
                raise
            continue
        try:
            check(samples, rate)
        except ValueError:
            if not short and attempt == 3:
                raise
            continue
        break
    else:
        samples = _first_take(render(text + "……" + text, seed + 1261), rate)

    x = np.asarray(samples, dtype=np.float32)
    rms = float(np.sqrt(np.mean(x ** 2)))
    if short and rms < .045:
        x = x * min(.072 / rms, .93 / np.max(np.abs(x)))
    return x
