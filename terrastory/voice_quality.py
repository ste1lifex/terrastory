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


def generate_checked(render, text: str, seed: int, rate: int):
    """只在语音无效时换种子重试，不在台词里添加其他词句。"""
    for attempt in range(4):
        prompt = text if attempt < 2 else "……" + text + "……"
        samples = render(prompt, seed + attempt * 1037)
        try:
            check(samples, rate)
        except ValueError:
            if attempt < 3:
                continue
            if len(text) > 8:
                raise
            samples = _first_take(render(text + "……" + text, seed + 1261), rate)
        x = np.asarray(samples, dtype=np.float32)
        rms = float(np.sqrt(np.mean(x ** 2)))
        if len(text) <= 8 and rms < .045:
            x = x * min(.072 / rms, .93 / np.max(np.abs(x)))
        return x
