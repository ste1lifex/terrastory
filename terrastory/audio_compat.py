# -*- coding: utf-8 -*-
"""让 torchaudio 的读写走 soundfile，绕开 torchcodec / FFmpeg 依赖。

torchaudio 2.9+ 把 ``load``/``save`` 的默认后端换成了 torchcodec，
而 torchcodec 需要系统里有 FFmpeg 共享库（avcodec-*.dll 等）。
便携包里没有、用户机器也不保证有，于是：

    RuntimeError: Could not load libtorchcodec …

GLM-TTS 的推理链路只用到「读参考 wav / 写结果 wav」这点功能，
而 soundfile 已经能覆盖，所以把这两个函数换成 soundfile 实现即可。
"""
from __future__ import annotations


def install() -> bool:
    """给 torchaudio.load / torchaudio.save 打 soundfile 版实现。成功返回 True。"""
    try:
        import numpy as np
        import soundfile as sf
        import torch
        import torchaudio
    except Exception:  # noqa: BLE001 - 没装就静默跳过，保持原行为
        return False

    def _load(uri, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        data, sr = sf.read(str(uri), dtype="float32", always_2d=True)
        return torch.from_numpy(data.T.copy()), sr

    def _save(uri, src, sample_rate, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        arr = src.detach().cpu().numpy() if hasattr(src, "detach") else np.asarray(src)
        if arr.ndim == 2:
            arr = arr.T                     # (channels, n) -> (n, channels)
        sf.write(str(uri), arr, int(sample_rate))

    torchaudio.load = _load
    torchaudio.save = _save

    # GLM 的代码会直接摸 torch.npu（华为昇腾）；只有装了 torch_npu 才有这个属性。
    # 普通 N 卡机器上补一个「不可用」的桩，省得为了一个 is_available() 去装整套昇腾。
    if not hasattr(torch, "npu"):
        class _NpuStub:            # noqa: D401
            @staticmethod
            def is_available() -> bool:
                return False

        torch.npu = _NpuStub()     # type: ignore[attr-defined]
    return True
