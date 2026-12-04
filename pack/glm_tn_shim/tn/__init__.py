# -*- coding: utf-8 -*-
"""Windows 便携包内置的轻量文本前端（替代 WeTextProcessing / pynini）。

GLM-TTS 上游代码在 `cosyvoice/cli/frontend.py` 里会 `from tn.chinese.normalizer
import Normalizer`（WeTextProcessing 提供的 `tn` 包）。WeTextProcessing 依赖
pynini，而 pynini 没有 Windows/cp312 的官方 wheel，源码包还要 OpenFst + MSVC。

所以便携包内置这个纯 Python 的兼容层：
  * API 与 WeTextProcessing 的 `Normalizer.normalize(text) -> str` 一致；
  * 只做保守处理（全角转半角、空白折叠），不做数字/单位/日期展开 ——
    这些在我们的 `terrastory/tn.py` 里已经先处理过一遍；
  * 需要原版行为时，装上 WeTextProcessing 覆盖本目录即可。
"""

__version__ = "0.0.0+portable"
