# -*- coding: utf-8 -*-
"""WeTextProcessing `tn.english.normalizer.Normalizer` 的兼容实现（保守版）。"""
from __future__ import annotations

import re


class Normalizer:
    def __init__(self, **kwargs) -> None:
        pass

    def normalize(self, text: str, **kwargs) -> str:
        if not isinstance(text, str):
            return text
        text = re.sub(r"[ \t]+", " ", text).strip()
        return text

    def __call__(self, text: str, **kwargs) -> str:
        return self.normalize(text, **kwargs)
