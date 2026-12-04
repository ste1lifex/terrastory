# -*- coding: utf-8 -*-
"""WeTextProcessing `tn.chinese.normalizer.Normalizer` 的兼容实现（保守版）。"""
from __future__ import annotations

import re

_FULLWIDTH = {chr(0xFF01 + i): chr(0x21 + i) for i in range(94)}
_FULLWIDTH["\u3000"] = " "


def _full_to_half(text: str) -> str:
    return "".join(_FULLWIDTH.get(ch, ch) for ch in text)


class Normalizer:
    """签名对齐 WeTextProcessing，行为刻意保守。

    WeTextProcessing 的参数（remove_erhua / full_to_half / remove_interjections /
    overwrite_cache / remove_puncts …）都接受，但只有 full_to_half 生效。
    """

    def __init__(self, remove_erhua: bool = False, full_to_half: bool = True,
                 remove_interjections: bool = False, remove_puncts: bool = False,
                 overwrite_cache: bool = True, **kwargs) -> None:
        self.remove_erhua = remove_erhua
        self.full_to_half = full_to_half
        self.remove_interjections = remove_interjections
        self.remove_puncts = remove_puncts

    def normalize(self, text: str, **kwargs) -> str:
        if not isinstance(text, str):
            return text
        if self.full_to_half:
            text = _full_to_half(text)
        text = re.sub(r"[ \t]+", " ", text).strip()
        return text

    # 上游偶尔把 Normalizer 当 callable 用
    def __call__(self, text: str, **kwargs) -> str:
        return self.normalize(text, **kwargs)
