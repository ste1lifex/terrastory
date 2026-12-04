#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PRTS 剧本 (.txt) -> 结构化演出 cues。

纯标准库实现，不依赖 pixi / Vue / 浏览器。

解析规则与命令语义来自对两个 PRTS 前端实现的**反编译**：
  * Widget:ScenarioSimulator（旧版 DOM 播放器，源码未混淆）—— 剧本分词、
    44 条命令的完整执行体、960x540 舞台坐标、CSS 槽位；
  * StoryPlayer(DdUuBxIH.js)（新版 pixi 播放器，minified）—— 更贴近游戏的
    命令参数表、1280x720 逻辑坐标、`restPosition` 立绘定位、focus 子集语义、
    对话框版式常量、图层 z 序。
详见 docs/PRTS_PLAYER_SPEC.md。

输出字段对齐 web/app.js 的 cue 格式（`applyCue` / `CUES`）：
  顶层 cue:  {index, lineNumber, raw, kind, type, zh?, spk_zh?, media?}
  media cue: {type: <app.js 里的 media 类型>, ...参数}
另外给 graph.lines 起个别名，可直接塞进 library.playback_lines 的合并逻辑。

CLI:
    python pipeline/prts_script.py <剧本.txt> [-o out.json] [--stats]
    python pipeline/prts_script.py --corpus data/story [--stats] [--top 30]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

VERSION = 1

# ---------------------------------------------------------------------------
# 0. 常量（与反编译结果一一对应，见 docs/PRTS_PLAYER_SPEC.md）
# ---------------------------------------------------------------------------

#: 1280x720 逻辑舞台；立绘槽位横坐标（StoryPlayer: Ua={l:440,m:640,r:840}）
STAGE_W = 1280
STAGE_H = 720
SLOT_X = {"l": 440, "m": 640, "r": 840}

#: 旧播放器用 960x540 DOM 舞台，剧本坐标 * pos_multiply 后落位
POS_MULTIPLY = 0.75

#: 对话版式（StoryPlayer 常量；1280x720）
MESSAGE_TOP = 93.5
MESSAGE_WIDTH = 735
MESSAGE_LEFT = 23.88
MESSAGE_ASIDE_LEFT = -86
MESSAGE_ANCHOR_X = 0.28
MESSAGE_MAX_HEIGHT = 89
NAME_LEFT = 20.7501
NAME_WIDTH = 312.3
NAME_TOP = 84.9
NAME_FONT_MAX = 30
NAME_FONT_MIN = 25
BOTTOM_HEIGHT = 182

#: 台词里的换行是**字面量反斜杠 n**（两个字符），渲染前必须换成真换行
LITERAL_NEWLINE = "\\n"

#: 命令正则（与 context.gq-G4CUt.js / simulator.js 完全一致）
#: 组: 1=带括号的命令名 2=括号内参数串 3=裸命令名 4=裸内容(可能是 name="X") 5=行尾台词
COMMAND_RE = re.compile(r"^\[\s*(?:(.*?)\((.*)\)|(?:([.|\w]*)|(.*)))\s*\]\s*(.*)", re.S)
#: 台词头（只认 name="..."）
NAME_HEADER_RE = re.compile(r'^name\s*=\s*"((?:\\.|[^"])*)"\s*$')

#: 未识别命令 → 仍然进 cues（kind=unknown），同时汇总进 unhandled
MAX_RAW = 400


# ---------------------------------------------------------------------------
# 1. 词法层：参数串解析（对应 context.gq-G4CUt.js 的 de/P/F/I/L）
# ---------------------------------------------------------------------------

_ESCAPES = {
    '"': '"',
    "'": "'",
    "/": "/",
    "\\": "\\",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_UNESCAPE_RE = re.compile(r"\\(u[\da-fA-F]{4}|.)")
_TRIM_CHARS = " \t\r\n\u0085\0"


def unescape_quoted(s: str) -> str:
    """去掉首尾引号并解转义（\\uXXXX、\\n、\\t、\\" ...）。"""
    body = s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'" else s
    if body is s:
        body = s[1:-1] if s.startswith(('"', "'")) and s.endswith(('"', "'")) else s

    def repl(m: re.Match) -> str:
        tok = m.group(1)
        if len(tok) == 5:  # uXXXX
            return chr(int(tok[1:], 16))
        return _ESCAPES.get(tok, "\\" + tok)

    return _UNESCAPE_RE.sub(repl, body)


def parse_scalar(tok: str):
    """参数值类型推断（F）：引号串 / 布尔 / null / 数字 / 原样字符串。"""
    tok = tok.strip()
    if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
        return unescape_quoted(tok)
    if tok == "true":
        return True
    if tok == "false":
        return False
    if tok in ("null", "undefined"):
        return None
    if tok in ("NaN", "Infinity", "-Infinity"):
        return float(tok.replace("Infinity", "inf"))
    if re.fullmatch(r"0x[0-9a-f]+", tok, re.I):
        return int(tok, 16)
    if re.fullmatch(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", tok):
        return float(tok) if any(c in tok for c in ".eE") else int(tok)
    return tok


def split_args(text: str) -> list[tuple[str, bool]]:
    """按顶层逗号切分参数串 → [(part, comma_terminated)]。

    引号内的逗号、括号内的逗号都不切（`posfrom="400,350"`）。
    """
    out: list[tuple[str, bool]] = []
    cur: list[str] = []
    depth = 0
    quote = None
    escaped = False
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if quote:
            cur.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            cur.append(ch)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            part = "".join(cur).strip()
            if part:
                out.append((part, True))
            cur = []
            continue
        cur.append(ch)
    part = "".join(cur).strip()
    if part:
        out.append((part, False))
    return out


def parse_args(text: str) -> dict:
    """`k=v, k="v", k=a b, flag` → dict。

    与新版播放器一致：只在**第一个** `=` 处切 key/value；没有 `=` 的裸 token
    会被丢弃（旧版播放器会当 key 存成 undefined）；`k=` 且被逗号结束 → None。
    """
    args: dict = {}
    if not text:
        return args
    for part, comma_terminated in split_args(text):
        eq = part.find("=")
        if eq < 0:
            continue
        key = part[:eq].strip()
        if not key:
            continue
        raw_val = part[eq + 1:].strip(_TRIM_CHARS)
        if comma_terminated and raw_val == "":
            args[key] = None
        else:
            args[key] = parse_scalar(raw_val)
    return args


def arg(args: dict, name: str, default=None, *, ci: bool = True):
    """取参数：先精确，再大小写不敏感兜底（剧本里 `fedetime`/`blok` 这类笔误很多）。"""
    if name in args:
        return args[name]
    if ci:
        low = name.lower()
        for k, v in args.items():
            if k.lower() == low:
                return v
    return default


def arg_num(args: dict, name: str, default: float | None = None) -> float | None:
    """取数字参数（G）：非数字/缺失 → default。"""
    v = arg(args, name)
    if v is None or isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def arg_int(args: dict, name: str, default: int | None = None) -> int | None:
    v = arg_num(args, name)
    return default if v is None else int(v)


def arg_str(args: dict, name: str, default=None):
    """取字符串参数（H）：数字/布尔会转成字符串。"""
    v = arg(args, name, default)
    if v is None:
        return default
    if isinstance(v, bool):
        return "true" if v else "false"
    return v if isinstance(v, str) else str(v)


def arg_bool(args: dict, name: str, default=False) -> bool:
    """取布尔参数（W）：true/false 字符串也认。"""
    v = arg(args, name)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        low = v.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
        return default
    if isinstance(v, (int, float)):
        return v != 0
    return default


def point(args: dict, name: str) -> dict | None:
    """"x,y" → {x, y}（Ls / Us）。"""
    v = arg_str(args, name)
    if not v:
        return None
    parts = [p.strip() for p in v.split(",")]
    if len(parts) != 2:
        return {"x": 0, "y": 0}
    try:
        return {"x": float(parts[0]), "y": float(parts[1])}
    except ValueError:
        return {"x": 0, "y": 0}


# ---------------------------------------------------------------------------
# 2. 行切分与单行结构化（对应 context.gq-G4CUt.js 的 z / R / B）
# ---------------------------------------------------------------------------

def split_lines(text: str) -> list[tuple[int, str]]:
    """把剧本原文切成 [(行号, 行文本)]。

    - \\r\\n / \\r → \\n
    - 行尾反斜杠 = 续行（把下一行直接拼上，不插空格）
    - 空行 / 纯空白行 / `//` 注释行丢弃
    - 行号按**物理行**计数（续行合并后仍用第一行的行号）
    """
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[tuple[int, str]] = []
    i = 0
    n = len(raw_lines)
    while i < n:
        first = i + 1
        line = raw_lines[i]
        while line.endswith("\\") and i + 1 < n:
            line = line[:-1] + raw_lines[i + 1]
            i += 1
        i += 1
        if not line or line.strip() == "" or re.match(r"^\s*//", line):
            continue
        out.append((first, line))
    return out


def parse_line(raw: str, line_number: int = 1) -> dict:
    """单行 → {kind: dialogue|narration|command|unknown, ...}。

    dialogue: `[name="X"]台词`
    command : `[Cmd(k=v,...)]` / `[Cmd]` / `[k=v]台词`（后者命令名回落为 dialog）
    narration: 整行没有 `[...]` 头
    """
    node = {"lineNumber": line_number, "raw": raw}
    m = COMMAND_RE.match(raw)
    if not m:
        node.update(kind="narration", text=raw)
        return node

    paren_name, paren_args, bare_word, bare_rest, trailing = m.groups()
    header = NAME_HEADER_RE.match(bare_rest.strip()) if bare_rest else None
    if header:
        node.update(
            kind="dialogue",
            speaker=unescape_quoted('"' + header.group(1) + '"'),
            text=trailing,
            paramPresent=True,
        )
        return node

    name = (bare_word or paren_name or "dialog").strip().lower()
    arg_text = paren_args if paren_args is not None else (bare_rest or "")
    node.update(
        kind="command",
        command=name,
        args=parse_args(arg_text),
        content=trailing,
        paramPresent=paren_args is not None or bool(bare_rest),
    )
    return node


def parse_script(text: str) -> list[dict]:
    """整篇剧本 → 节点列表（尾部自动补 `[endtip]`，与原版播放器一致）。"""
    nodes = [parse_line(raw, ln) for ln, raw in split_lines(text)]
    if not nodes or nodes[-1].get("kind") != "command" or nodes[-1].get("command") != "endtip":
        last_ln = nodes[-1]["lineNumber"] if nodes else 1
        nodes.append(
            {
                "kind": "command",
                "command": "endtip",
                "args": {"block": True},
                "content": "",
                "paramPresent": True,
                "lineNumber": last_ln,
                "raw": "[endtip(block=true)]",
                "synthetic": True,
            }
        )
    return nodes


# ---------------------------------------------------------------------------
# 3. 语义层：命令 → cue
# ---------------------------------------------------------------------------

def _num(v, default=None):
    if v is None or isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _layout(args: dict) -> dict:
    """图像/背景的布局参数（ks）：screenadapt + scale + x/y。"""
    return {
        "screenadapt": (arg_str(args, "screenadapt") or "").strip().lower() or None,
        "xscale": _num(arg(args, "xScale"), None) if arg(args, "xScale") is not None else _num(arg(args, "xscale"), 1.0),
        "yscale": _num(arg(args, "yScale"), None) if arg(args, "yScale") is not None else _num(arg(args, "yscale"), 1.0),
        "x": _num(arg(args, "x"), 0.0),
        "y": _num(arg(args, "y"), 0.0),
        "tiled": arg_bool(args, "tiled", False),
        "width": _num(arg(args, "width"), 1.0),
        "height": _num(arg(args, "height"), 1.0),
    }


def _tween(args: dict) -> dict:
    """tween 参数（As）：from/to 四元组 + ease/loop。"""
    def g(name, dflt=None, ci=True):
        return _num(arg(args, name), dflt)

    return {
        "ease": arg_str(args, "ease", "Linear"),
        "loop": arg_bool(args, "loop", False),
        "from": {
            "x": g("xFrom", 0.0),
            "y": g("yFrom", 0.0),
            "xscale": g("xScaleFrom", 1.0),
            "yscale": g("yScaleFrom", 1.0),
        },
        "to": {
            "x": g("xTo", 0.0),
            "y": g("yTo", 0.0),
            "xscale": g("xScaleTo", 1.0),
            "yscale": g("yScaleTo", 1.0),
        },
    }


def _fade(args: dict, default_sec: float | None = None) -> float:
    for key in ("fadetime", "duration"):
        v = arg_num(args, key)
        if v is not None:
            return float(v)
    return float(default_sec) if default_sec is not None else 0.0


#: 命令名 → 处理函数；返回值是 dict / list[dict] / None（None = 纯 no-op，但仍记一条 cue）
HANDLERS: dict = {}


def handler(*names):
    def deco(fn):
        for n in names:
            HANDLERS[n] = fn
        return fn

    return deco


# ---- 背景 / 图像 / 大背景 --------------------------------------------------

@handler("background")
def _h_background(node, args):
    image = arg_str(args, "image")
    lay = _layout(args)
    return {
        "type": "background",
        "resource": image,
        "layout": lay,
        "screenadapt": lay["screenadapt"],
        "fadetime": _fade(args, 0.15),
        "block": arg_bool(args, "block", False),
        "clear": not image,
    }


@handler("backgroundtween")
def _h_backgroundtween(node, args):
    mv = _tween(args)
    return {
        "type": "image-tween",
        "target": "background",
        "duration": _num(arg(args, "duration"), 0.15),
        "block": arg_bool(args, "block", False),
        **mv,
    }


@handler("image")
def _h_image(node, args):
    image = arg_str(args, "image")
    lay = _layout(args)
    return {
        "type": "image",
        "resource": image,
        "layout": lay,
        "screenadapt": lay["screenadapt"],
        "fadetime": _fade(args, 0.15),
        "block": arg_bool(args, "block", False),
        "clear": not image,
    }


@handler("imagetween")
def _h_imagetween(node, args):
    mv = _tween(args)
    return {
        "type": "image-tween",
        "target": "image",
        "duration": _num(arg(args, "duration"), 0.15),
        "block": arg_bool(args, "block", False)
        or arg(args, "duration") is None,  # 没写 duration 时命令默认阻塞
        **mv,
    }


@handler("imagerotate")
def _h_imagerotate(node, args):
    return {
        "type": "image-rotate",
        "angle": _num(arg(args, "angle"), 0.0),
        "duration": _num(arg(args, "fadetime"), 0.0),
        "circles": arg_int(args, "circles", 0),
        "inverse": arg_bool(args, "inverse", False),
        "block": arg_bool(args, "block", False),
    }


@handler("imgeffect")
def _h_imgeffect(node, args):
    return {
        "type": "image-effect",
        "name": arg_str(args, "name"),
        "resource": arg_str(args, "image"),
        "layer": arg_int(args, "layer", 0),
        "clear": not arg_str(args, "image"),
    }


@handler("gridbg", "verticalbg", "largebg", "largeimg")
def _h_largebg(node, args):
    group = arg_str(args, "imagegroup") or arg_str(args, "cggroup") or ""
    return {
        "type": "mosaic",  # app.js 里叫 mosaic（旧数据沿用）
        "kind": node["command"],
        "target": "background" if node["command"].endswith("bg") else "image",
        "imagegroup": [p.strip().lower() for p in group.split("/") if p.strip()],
        "solidwidth": [_num(x, 0.0) for x in (arg_str(args, "solidwidth") or "").split("/") if x.strip()],
        "solidheight": [_num(x, 0.0) for x in (arg_str(args, "solidheight") or "").split("/") if x.strip()],
        "x": _num(arg(args, "x"), 0.0),
        "y": _num(arg(args, "y"), 0.0),
        "layout": {"x": _num(arg(args, "x"), 0.0), "y": _num(arg(args, "y"), 0.0)},
        "fadetime": _fade(args, 0.15),
        "block": arg_bool(args, "block", False),
        "scale": 1.2,  # 组合背景整体 matrix(1.2,0,0,1.2)（旧 DOM 版）
    }


@handler("largebgtween", "largeimgtween")
def _h_largebgtween(node, args):
    mv = _tween(args)
    return {
        "type": "mosaic-tween",
        "target": "background" if node["command"].endswith("bgtween") else "image",
        "duration": _num(arg(args, "duration"), 0.15),
        "block": arg_bool(args, "block", False),
        **mv,
    }


# ---- 立绘 ----------------------------------------------------------------

def _parse_slot(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("l", "left", "char_left", "1"):
        return "l"
    if s in ("m", "middle", "center", "c", "char_middle", "3"):
        return "m"
    if s in ("r", "right", "char_right", "2"):
        return "r"
    return None


def _focus_slots(raw) -> tuple[str, list[str]]:
    """focus 参数 → (mode, 点亮的槽位列表)。

    StoryPlayer: 缺省/`all` → l,m,r 全亮（== 不压暗）；`none` → 空（全压暗）；
    其余按逗号分隔取子集。旧 DOM 版在“有 name 但没 focus”时把 focus 当成
    当前 slot（只亮自己），新版不是这样 —— 以新版为准。
    """
    s = "" if raw is None else str(raw).strip().lower()
    if s in ("", "all"):
        return "all", ["l", "m", "r"]
    slots = []
    for part in s.split(","):
        slot = _parse_slot(part)
        if slot and slot not in slots:
            slots.append(slot)
    if not slots and s in ("none", "0", "false"):
        return "none", []
    return ("subset", slots) if slots else ("unnamed", [])


def _actor(node, args, slot: str, name: str) -> dict:
    bstart = arg(args, "bstart", arg(args, "blackstart"))
    bend = arg(args, "bend", arg(args, "blackend"))
    return {
        "slot": slot,
        "id": name,
        "resource": None,
        "blackstart": _num(bstart, None),
        "blackend": _num(bend, None),
        "fade": _fade(args, 0.15),
    }


@handler("charslot")
def _h_charslot(node, args):
    raw_slot = arg_str(args, "slot")
    name = arg_str(args, "name")
    duration = _num(arg(args, "duration"), 0.15)
    isblock = arg_bool(args, "isblock", arg_bool(args, "block", False))
    seq_end = arg_bool(args, "end", True)

    if not raw_slot:
        # 不带 slot = 清空全部立绘（fadeToExit(duration*950)，旧版 0.15s 默认）
        return {
            "type": "slot",
            "slot": None,
            "actors": [],
            "clear_all": True,
            "duration": duration,
            "block": isblock,
            "sequence_end": seq_end,
        }

    slot = _parse_slot(raw_slot)
    if slot is None:
        return {
            "type": "slot",
            "slot": raw_slot,
            "unsupported_slot": True,
            "actors": [],
            "duration": duration,
            "block": False,
            "sequence_end": seq_end,
        }

    focus_mode, focus_slots = _focus_slots(arg(args, "focus"))
    common = {
        "slot": slot,
        "duration": duration,
        "block": isblock and seq_end,
        "sequence_end": seq_end,
        "focus_mode": focus_mode,
        "focus_slots": focus_slots,
        # app.js applyFocus 只认 list/number；缺失时不给 focus 字段 == 不压暗
        "focus": None if focus_mode in ("all", "unnamed") else focus_slots,
        "action": (arg_str(args, "action") or "").strip().lower() or None,
        "posfrom": point(args, "posfrom"),
        "posto": point(args, "posto"),
        "poszoom": point(args, "poszoom"),
        "scale": _num(arg(args, "scale"), None),
        "xscale": _num(arg(args, "xscale"), None),
        "yscale": _num(arg(args, "yscale"), None),
        "alpha_from": _num(arg(args, "afrom"), None),
        "alpha_to": _num(arg(args, "ato"), None),
        "power": _num(arg(args, "power"), 0.0),
        "times": arg_num(args, "times", 0),
        "random": arg_num(args, "random", None),
        "angle": _num(arg(args, "angle"), None),
        "circles": arg_int(args, "circles", None),
        "inverse": arg_bool(args, "inverse", False),
        "focus_duration": _num(arg(args, "focusduration"), 0.0),
    }

    if name == "char_empty":
        # 空占位：清掉该槽的图，但槽容器/变换状态保留
        return {**common, "type": "slot", "actors": [], "clear_slot": True, "placeholder": True}

    if not name:
        # 只对已存在的槽做「动作 / 位移 / 重设 focus」，**不清人**
        # （两个实现都只在 name 为空时不碰图；清单一槽用 name="char_empty"）
        return {**common, "type": "slot-update", "update_slot": slot}

    cue = {**common, "type": "slot", "actors": [_actor(node, args, slot, name)]}
    cue["actor"] = cue["actors"][0]
    return cue


@handler("character")
def _h_character(node, args):
    """旧版双人命令：name/name2 → l/r 或 m；未指定的槽位会被清空。"""
    name = arg_str(args, "name")
    name2 = arg_str(args, "name2")
    fadetime = _num(arg(args, "fadetime"), 0.15)
    focus = arg_num(args, "focus", 0) or 0
    focus = int(focus)
    slots: dict = {"l": None, "m": None, "r": None}
    if name2:
        slots["l"] = _actor(node, args, "l", name) if name else None
        slots["r"] = _actor(node, args, "r", name2)
    else:
        slots["m"] = _actor(node, args, "m", name) if name else None
    actors = [a for a in slots.values() if a]
    # focus: 0=两边都亮 / 1=亮左 / 2=亮右（StoryPlayer: 左槽 a>1 压暗，右槽 !{0,2} 压暗）
    if focus == 1:
        lit = ["l"]
    elif focus == 2:
        lit = ["r"]
    else:
        lit = ["l", "m", "r"]
    return {
        "type": "actors",
        "slots": slots,
        "actors": actors,
        "clear": [s for s, a in slots.items() if not a],
        "focus": None if focus == 0 else lit,
        "focus_mode": "subset" if focus else "all",
        "focus_slots": lit,
        "focus_raw": focus,
        "fadetime": fadetime,
        "block": arg_bool(args, "block", False),
        "transtype": arg_int(args, "transtype", 0),
    }


@handler("characteraction")
def _h_characteraction(node, args):
    action = (arg_str(args, "type") or "").strip().lower() or None
    slot = _parse_slot(arg(args, "name")) or "l"
    return {
        "type": "character-action",
        "action": action,
        "slot": slot,
        "duration": _num(arg(args, "fadetime"), 1.0 if action in ("exit", "zoom") else 0.5),
        "xpos": _num(arg(args, "xpos"), None),
        "ypos": _num(arg(args, "ypos"), None),
        "power": _num(arg(args, "power"), 0.0),
        "times": arg_num(args, "times", 0),
        "direction": (arg_str(args, "direction") or "").strip().lower() or None,
        "stop": arg_bool(args, "stop", False),
        "scale": _num(arg(args, "scale"), None),
        "block": arg_bool(args, "block", arg_bool(args, "isblock", False)),
    }


@handler("charactercutin")
def _h_charactercutin(node, args):
    return {
        "type": "illustration",  # 旧数据用 illustration 表示 cutin
        "kind": "charactercutin",
        "widget_id": arg_str(args, "widgetID"),
        "resource": None,
        "name": arg_str(args, "name"),
        "fadestyle": (arg_str(args, "fadestyle") or "").strip().lower() or None,
        "offsetx": _num(arg(args, "offsetx"), None),
        "offsety": _num(arg(args, "offsety"), None),
        "width": _num(arg(args, "width"), None),
        "height": _num(arg(args, "height"), None),
        "fadetime": _fade(args, 0.4),
        "block": arg_bool(args, "block", False),
        "clear": not arg_str(args, "widgetID"),
    }


@handler("interlude")
def _h_interlude(node, args):
    return {
        "type": "interlude",
        "channel": arg_int(args, "channel", 0),
        "name": arg_str(args, "name"),
        "type_hint": arg_str(args, "type"),
        "maskid": arg_str(args, "maskid"),
        "slot": arg_str(args, "slot"),
        "direction": arg_str(args, "direction"),
        "size": point(args, "size"),
        "offset": point(args, "offset"),
        "pfrom": point(args, "pfrom"),
        "pto": point(args, "pto"),
        "sfrom": point(args, "sfrom"),
        "sto": point(args, "sto"),
        "afrom": _num(arg(args, "afrom"), None),
        "ato": _num(arg(args, "ato"), None),
        "duration": _num(arg(args, "duration"), None),
        "clear": arg_bool(args, "clear", False),
        "block": arg_bool(args, "block", False),
    }


# ---- CG / 道具 -----------------------------------------------------------

@handler("cgitem")
def _h_cgitem(node, args):
    image = arg_str(args, "image")
    ident = arg_str(args, "id")
    key = f"{image}_{ident}" if image and ident else (image or ident or "")
    return {
        "type": "cg-item",
        "key": key,
        "resource": image,
        "id": ident,
        "style": (arg_str(args, "style") or "cg").strip().lower(),
        "layer": arg_int(args, "layer", 0),
        "width": _num(arg(args, "width"), None),
        "height": _num(arg(args, "height"), None),
        "x": None,
        "y": None,
        "posfrom": point(args, "pfrom"),
        "posto": point(args, "pto"),
        "pduration": _num(arg(args, "pduration"), 0.0),
        "pdelay": _num(arg(args, "pdelay"), 0.0),
        "sfrom": _num(arg(args, "sfrom"), 1.0),
        "sto": _num(arg(args, "sto"), 1.0),
        "sduration": _num(arg(args, "sduration"), 0.0),
        "sdelay": _num(arg(args, "sdelay"), 0.0),
        "rfrom": _num(arg(args, "rfrom"), None),
        "rto": _num(arg(args, "rto"), None),
        "rduration": _num(arg(args, "rduration"), 0.0),
        "afrom": _num(arg(args, "afrom"), 1.0),
        "ato": _num(arg(args, "ato"), 1.0),
        "aduration": _num(arg(args, "aduration"), 0.0),
        "adelay": _num(arg(args, "adelay"), 0.0),
        "colorfrom": arg_str(args, "cfrom"),
        "colorto": arg_str(args, "cto"),
        "ease": arg_str(args, "ease", "Linear"),
        "block": arg_bool(args, "block", False),
    }


@handler("hidecgitem")
def _h_hidecgitem(node, args):
    image = arg_str(args, "image")
    ident = arg_str(args, "id")
    key = f"{image}_{ident}" if image and ident else (image or ident or "")
    return {
        "type": "cg-clear",  # 旧数据里 hidecgitem → cg-clear
        "key": key or None,
        "resource": image,
        "duration": _num(arg(args, "duration"), _num(arg(args, "fadetime"), 0.13)),
        "ease": arg_str(args, "ease", "Linear"),
        "block": arg_bool(args, "block", False),
        "clear_all": not key,
    }


@handler("cgitemshake")
def _h_cgitemshake(node, args):
    image = arg_str(args, "image")
    ident = arg_str(args, "id")
    key = f"{image}_{ident}" if image and ident else (image or ident or "")
    duration = _num(arg(args, "duration"), -1.0)
    return {
        "type": "cg-item-shake",
        "key": key or None,
        "duration": duration,
        "infinite": duration is not None and duration < 0,
        "stop": arg_bool(args, "stop", False),
        "fadeout": arg_bool(args, "fadeout", False),
        "randomness": _num(arg(args, "randomness"), 90.0),
        "vibrato": arg_int(args, "vibrato", 10),
        "xstrength": _num(arg(args, "xstrength"), 1.0),
        "ystrength": _num(arg(args, "ystrength"), 0.0),
        "block": arg_bool(args, "block", False),
    }


@handler("showitem")
def _h_showitem(node, args):
    return {
        "type": "item",
        "resource": arg_str(args, "image"),
        "key": arg_str(args, "image"),
        "fadetime": _fade(args, 0.16),
        "block": arg_bool(args, "block", True),
        "layer": arg_int(args, "layer", 0),
    }


@handler("hideitem")
def _h_hideitem(node, args):
    return {
        "type": "item-clear",
        "fadetime": _fade(args, 0.16),
        "block": arg_bool(args, "block", False),
        "clear_all": True,
    }


# ---- 遮罩 / 幕布 / 镜头 ---------------------------------------------------

@handler("blocker")
def _h_blocker(node, args):
    a = _num(arg(args, "a"), 1.0)
    r = _num(arg(args, "r"), 0.0)
    g = _num(arg(args, "g"), 0.0)
    b = _num(arg(args, "b"), 0.0)
    fade = arg_num(args, "fadetime")
    fade = 0.4 if fade is None else fade  # StoryPlayer: fadetime 默认 0.4s
    rgb255 = all(x is not None and x >= 200 for x in (r, g, b))
    return {
        "type": "blocker",
        "a": a,
        "r": r,
        "g": g,
        "b": b,
        "fadetime": float(fade),
        "block": arg_bool(args, "block", False),
        "style": (arg_str(args, "style") or "default").strip().lower(),
        "image": arg_str(args, "image"),
        "inverse": arg_bool(args, "inverse", False),
        "from": {
            "a": _num(arg(args, "afrom"), None),
            "r": _num(arg(args, "rfrom"), None),
            "g": _num(arg(args, "gfrom"), None),
            "b": _num(arg(args, "bfrom"), None),
        },
        # 旧数据把「白色 Blocker」单独当作闪白 cue；这里两种都给出
        "flash": rgb255,
        "flash_opacity": a,
        "duration": float(fade),
    }


@handler("curtain")
def _h_curtain(node, args):
    direction = arg(args, "direction")
    return {
        "type": "curtain",
        "direction": direction,
        "fillfrom": _num(arg(args, "fillfrom"), 1.0),
        "fillto": _num(arg(args, "fillto"), 0.0),
        "fadetime": _fade(args, 0.4),
        "a": _num(arg(args, "a"), 1.0),
        "afrom": _num(arg(args, "afrom"), None),
        "ato": _num(arg(args, "ato"), None),
        "grad": arg_bool(args, "grad", False),
        "block": arg_bool(args, "block", False),
        "clear": direction is None,
    }


@handler("camerashake")
def _h_camerashake(node, args):
    duration = _num(arg(args, "duration"), -1.0)
    return {
        "type": "camera-shake",
        "duration": duration,
        "infinite": duration is not None and duration < 0,
        "xstrength": _num(arg(args, "xstrength"), 1.0),
        "ystrength": _num(arg(args, "ystrength"), 0.0),
        "randomness": _num(arg(args, "randomness"), 90.0),
        "vibrato": arg_int(args, "vibrato", 10),
        "fadeout": arg_bool(args, "fadeout", False),
        "stop": arg_bool(args, "stop", False),
        "block": arg_bool(args, "block", False),
    }


@handler("cameraeffect")
def _h_cameraeffect(node, args):
    return {
        "type": "camera-effect",
        "effect": arg_str(args, "effect"),
        "amount": _num(arg(args, "amount"), 1.0),
        "initamount": _num(arg(args, "initamount"), None),
        "fadetime": _fade(args, 0.4),
        "keep": arg_bool(args, "keep", False),
        "block": arg_bool(args, "block", False),
    }


@handler("focusout")
def _h_focusout(node, args):
    return {
        "type": "focus-out",
        "id": arg_str(args, "id"),
        "type_hint": arg_str(args, "type"),
        "from": _num(arg(args, "from"), None),
        "to": _num(arg(args, "to"), 0.0),
        "duration": _num(arg(args, "duration"), 0.0),
        "block": arg_bool(args, "block", False),
    }


@handler("focusparam")
def _h_focusparam(node, args):
    return {"type": "focus-param", "args": args}


# ---- 音频 ----------------------------------------------------------------

@handler("playmusic")
def _h_playmusic(node, args):
    return {
        "type": "music",
        "key": arg_str(args, "key"),
        "intro": arg_str(args, "intro"),
        "loop": arg_str(args, "key"),
        "volume": _num(arg(args, "volume"), 1.0),
        "crossfade": _num(arg(args, "crossfade"), 0.4),
        "delay": _num(arg(args, "delay"), 0.0),
        "block": False,
    }


@handler("stopmusic")
def _h_stopmusic(node, args):
    return {
        "type": "music",
        "key": None,
        "loop": None,
        "intro": None,
        "volume": 0.0,
        "fadetime": _num(arg(args, "fadetime"), 1.0),
        "stop": True,
    }


@handler("musicvolume")
def _h_musicvolume(node, args):
    return {
        "type": "music-volume",
        "volume": _num(arg(args, "volume"), 1.0),
        "fadetime": _num(arg(args, "fadetime"), 0.0),
    }


@handler("playsound")
def _h_playsound(node, args):
    return {
        "type": "sound",
        "key": arg_str(args, "key"),
        "channel": arg_str(args, "channel"),
        "loop": arg_bool(args, "loop", False),
        "volume": _num(arg(args, "volume"), 1.0),
        "delay": _num(arg(args, "delay"), 0.0),
    }


@handler("stopsound")
def _h_stopsound(node, args):
    return {
        "type": "sound-stop",
        "key": arg_str(args, "key"),
        "channel": arg_str(args, "channel"),
        "fadetime": _num(arg(args, "fadetime"), 1.0),
    }


@handler("soundvolume")
def _h_soundvolume(node, args):
    return {
        "type": "sound-volume",
        "channel": arg_str(args, "channel"),
        "volume": _num(arg(args, "volume"), 1.0),
        "fadetime": _num(arg(args, "fadetime"), 0.0),
    }


# ---- 文本类 --------------------------------------------------------------

@handler("dialog")
def _h_dialog_cmd(node, args):
    """`[Dialog]` 裸命令 = 收起对话框；`[name=X]台词` 走 command 形式时带 content。"""
    name = arg_str(args, "name")
    content = (node.get("content") or "").strip()
    if not content:
        return {"type": "dialog-clear", "fadetime": _fade(args, 0.0)}
    return None, {  # 特殊：命令形式但其实是台词（`[name=X]台词`）
        "kind": "dialogue",
        "type": "dialogue",
        "zh": content,
        "spk_zh": name or "",
        "narration": not bool(name),
        "from_command": node["command"],
    }


@handler("aside")
def _h_aside(node, args):
    return {"type": "dialog-aside", "aside": True, "content": node.get("content") or ""}


@handler("multiline")
def _h_multiline(node, args):
    return {
        "type": "multiline",
        "name": arg_str(args, "name"),
        "text": node.get("content") or "",
        "end": arg_bool(args, "end", False),
        "delay": _num(arg(args, "delay"), 0.0),
    }


@handler("endtip")
def _h_endtip(node, args):
    return {"type": "endtip", "block": arg_bool(args, "block", True)}


@handler("subtitle")
def _h_subtitle(node, args):
    text = arg_str(args, "text") or (node.get("content") or "").strip()
    if not text:
        return {"type": "subtitle-clear", "fadetime": _fade(args, 0.0)}
    return None, {  # screen 文本行
        "kind": "screen",
        "type": "screen",
        "zh": text,
        "spk_zh": "",
        "subtitle": {
            "x": _num(arg(args, "x"), 0.0),
            "y": _num(arg(args, "y"), 0.0),
            "size": _num(arg(args, "size"), 18.0),
            "width": _num(arg(args, "width"), 675.0),
            "alignment": (arg_str(args, "alignment") or "left").strip().lower(),
            "delay": _num(arg(args, "delay"), 0.03),
            "fadetime": _fade(args, 0.0),
        },
    }


@handler("sticker")
def _h_sticker(node, args):
    return {
        "type": "sticker",
        "id": arg_str(args, "id"),
        "text": arg_str(args, "text"),
        "x": _num(arg(args, "x"), 0.0),
        "y": _num(arg(args, "y"), 0.0),
        "size": _num(arg(args, "size"), 18.0),
        "width": _num(arg(args, "width"), 675.0),
        "alignment": (arg_str(args, "alignment") or "left").strip().lower(),
        "delay": _num(arg(args, "delay"), 0.03),
        "multi": arg_bool(args, "multi", False),
        "block": arg_bool(args, "block", False),
        "duration": _num(arg(args, "duration"), 0.0),
        "clear": not arg_str(args, "text"),
    }


@handler("stickerclear")
def _h_stickerclear(node, args):
    return {"type": "sticker-clear", "all": True, "fadetime": 0.2}


@handler("stickertween")
def _h_stickertween(node, args):
    return {
        "type": "sticker-tween",
        "id": arg_str(args, "id"),
        "duration": _num(arg(args, "duration"), 0.0),
        "x": _num(arg(args, "x"), None),
        "y": _num(arg(args, "y"), None),
        "scale": _num(arg(args, "scale"), None),
        "afrom": _num(arg(args, "afrom"), None),
        "ato": _num(arg(args, "ato"), None),
    }


@handler("timerclear")
def _h_timerclear(node, args):
    return {
        "type": "timer-clear",
        "fadetime": _num(arg(args, "duration"), 0.0),
        "ato": _num(arg(args, "ato"), 0.0),
    }


@handler("timersticker")
def _h_timersticker(node, args):
    return {
        "type": "timer-sticker",
        "x": _num(arg(args, "x"), 0.0),
        "y": _num(arg(args, "y"), 0.0),
        "size": _num(arg(args, "size"), 18.0),
        "time": _num(arg(args, "time"), -1.0),
    }


@handler("animtext")
def _h_animtext(node, args):
    return {
        "type": "animtext",
        "id": arg_str(args, "id"),
        "name": arg_str(args, "name"),
        "style": arg_str(args, "style"),
        "pos": arg_str(args, "pos"),
        "block": arg_bool(args, "block", False),
    }


@handler("animtextclean")
def _h_animtextclean(node, args):
    return {"type": "animtext-clear", "all": True}


@handler("avgdisplay")
def _h_avgdisplay(node, args):
    return {
        "type": "avg-display",
        "slot": arg_str(args, "slot"),
        "style": arg_str(args, "style"),
        "layer": arg_int(args, "layer", 0),
        "entryindex": arg_int(args, "entryindex", 0),
        "duration": _num(arg(args, "duration"), 0.0),
        "rox": _num(arg(args, "rox"), 0.0),
        "roy": _num(arg(args, "roy"), 0.0),
        "roz": _num(arg(args, "roz"), 0.0),
    }


@handler("spellsticker")
def _h_spellsticker(node, args):
    return {
        "type": "spell-sticker",
        "id": arg_str(args, "id"),
        "style": arg_str(args, "style"),
        "action": arg_str(args, "action"),
        "x": _num(arg(args, "x"), 0.0),
        "y": _num(arg(args, "y"), 0.0),
        "xscale": _num(arg(args, "xscale"), 1.0),
        "yscale": _num(arg(args, "yscale"), 1.0),
        "angle": _num(arg(args, "angle"), 0.0),
        "alpha": _num(arg(args, "alpha"), 1.0),
        "block": arg_bool(args, "block", False),
    }


@handler("spellstickerclear")
def _h_spellstickerclear(node, args):
    return {"type": "spell-sticker-clear", "all": True}


# ---- 变体台词（带头像 / 内心独白 / 教程气泡 / 弹窗 / 章节分隔） -----------

def _head_name(head: str | None) -> str:
    """`$avatar_jesica` / `npc_693_1` → 立绘/头像 id（去掉 $ 前缀）。"""
    if not head:
        return ""
    h = str(head).strip()
    return h[1:] if h.startswith("$") else h


@handler("narration")
def _h_narration(node, args):
    text = (node.get("content") or "").strip()
    if not text:
        return {"type": "noop", "command": "narration"}
    return None, {
        "kind": "dialogue",
        "type": "dialogue",
        "zh": text,
        "spk_zh": "",
        "narration": True,
        "delay": _num(arg(args, "delay"), 0.0),
    }


@handler("popupdialog")
def _h_popupdialog(node, args):
    text = (node.get("content") or "").strip()
    head = _head_name(arg_str(args, "dialogHead"))
    if not text:
        return {"type": "dialog-popup-clear", "head": head}
    return None, {
        "kind": "dialogue",
        "type": "dialogue",
        "zh": text,
        "spk_zh": arg_str(args, "name") or "",
        "speakerArt": head,
        "popup": True,
        "avatar": True,
    }


@handler("voicewithin")
def _h_voicewithin(node, args):
    text = (node.get("content") or "").strip()
    head = _head_name(arg_str(args, "head"))
    if not text:
        return {"type": "noop", "command": "voicewithin"}
    return None, {
        "kind": "dialogue",
        "type": "dialogue",
        "zh": text,
        "spk_zh": arg_str(args, "name") or "",
        "speakerArt": head,
        "voice_within": True,
        "delay": _num(arg(args, "delay"), 0.0),
    }


@handler("tutorial")
def _h_tutorial(node, args):
    text = (node.get("content") or "").strip()
    head = _head_name(arg_str(args, "dialogHead"))
    if not text:
        return {
            "type": "tutorial",
            "head": head,
            "focusX": _num(arg(args, "focusX"), None),
            "focusY": _num(arg(args, "focusY"), None),
            "focusWidth": _num(arg(args, "focusWidth"), None),
            "focusHeight": _num(arg(args, "focusHeight"), None),
            "black": arg_str(args, "black"),
            "meta": True,
        }
    return None, {
        "kind": "dialogue",
        "type": "dialogue",
        "zh": text,
        "spk_zh": arg_str(args, "name") or "",
        "speakerArt": head,
        "tutorial": True,
        "avatar": True,
        "focus_rect": {
            "x": _num(arg(args, "focusX"), None),
            "y": _num(arg(args, "focusY"), None),
            "w": _num(arg(args, "focusWidth"), None),
            "h": _num(arg(args, "focusHeight"), None),
        },
    }


@handler("div")
def _h_div(node, args):
    text = (node.get("content") or "").strip()
    if not text:
        return {"type": "divider-clear"}
    return None, {
        "kind": "screen",
        "type": "screen",
        "zh": text,
        "spk_zh": "",
        "divider": True,
    }


@handler("inputblocker")
def _h_inputblocker(node, args):
    return {
        "type": "blocker",
        "a": _num(arg(args, "black"), 0.0) if arg(args, "black") is not None else 0.0,
        "r": 0.0,
        "g": 0.0,
        "b": 0.0,
        "fadetime": _num(arg(args, "fadetime"), 0.2),
        "block": False,
        "style": "inputblocker",
        "image": None,
        "inverse": False,
        "from": {"a": None, "r": None, "g": None, "b": None},
        "flash": False,
        "flash_opacity": 0.0,
        "duration": _num(arg(args, "fadetime"), 0.2),
        "block_input": arg_bool(args, "blockInput", True),
    }


@handler("emoji")
def _h_emoji(node, args):
    return {
        "type": "emoji",
        "emoji": arg_str(args, "emoji"),
        "target": arg_str(args, "target"),
        "x": _num(arg(args, "x"), None),
        "y": _num(arg(args, "y"), None),
    }


@handler("withdraw")
def _h_withdraw(node, args):
    return {
        "type": "character-withdraw",
        "resource": arg_str(args, "id") or arg_str(args, "enemyAliasId"),
        "fadetime": _num(arg(args, "fadetime"), 0.16),
    }


@handler("playanim")
def _h_playanim(node, args):
    return {
        "type": "character-anim",
        "resource": arg_str(args, "id") or arg_str(args, "enemyAliasId"),
        "anim": arg_str(args, "anim"),
        "dir": (arg_str(args, "dir") or "").strip().lower() or None,
        "loop": arg_bool(args, "loop", False),
        "meta": True,
    }


# ---- 分支 / 选项 / 流程 ---------------------------------------------------

@handler("decision")
def _h_decision(node, args):
    """选项框。两种写法：options/values 用 `;` 分隔，或 option1..N / value1..N。"""
    options = arg_str(args, "options")
    values = arg_str(args, "values")
    if options is not None and values is not None:
        opts = [p for p in options.split(";")]
        vals = [p for p in values.split(";")]
    else:
        opts, vals = [], []
        i = 1
        while True:
            o = arg_str(args, f"option{i}")
            if o is None:
                break
            opts.append(o)
            vals.append(arg_str(args, f"value{i}") or str(i))
            i += 1
    opts = [o for o in opts if o is not None]
    return {
        "type": "choice",
        "options": [{"zh": o} for o in opts],
        "values": [_num(v, 0) for v in vals],
        "block": True,
    }


@handler("predicate")
def _h_predicate(node, args):
    refs = arg_str(args, "references")
    return {
        "type": "branch",
        "references": [r.strip() for r in refs.split(",") if r.strip()] if refs else None,
        "block": False,
    }


@handler("delay")
def _h_delay(node, args):
    t = arg_num(args, "time")
    if t is None:
        t = arg_num(args, "delay")
    return {"type": "delay", "time": t if t is not None else 1.0, "block": True}


@handler("header")
def _h_header(node, args):
    return {"type": "header", "args": args, "block": False, "meta": True}


@handler("skipnode")
def _h_skipnode(node, args):
    return {"type": "skipnode", "mode": arg_str(args, "mode"), "meta": True}


@handler("theater")
def _h_theater(node, args):
    return {"type": "theater", "mode": arg_bool(args, "mode", False), "meta": True}


@handler("video")
def _h_video(node, args):
    return {
        "type": "video",
        "resource": arg_str(args, "res"),
        "time": _num(arg(args, "time"), None),
        "block": True,
    }


@handler("end", "save", "title", "warp")
def _h_meta_flow(node, args):
    return {"type": "meta", "kind": node["command"], "args": args, "block": False, "meta": True}


@handler("effect", "bgeffect", "createeffect", "finisheffect")
def _h_effect(node, args):
    return {
        "type": "particle",
        "kind": node["command"],
        "name": arg_str(args, "name") or arg_str(args, "key"),
        "layer": arg_int(args, "layer", 0),
        "x": _num(arg(args, "x"), 0.0),
        "y": _num(arg(args, "y"), 0.0),
        "block": False,
    }


# ---------------------------------------------------------------------------
# 4. 组装 cues
# ---------------------------------------------------------------------------

#: 这些命令在游戏里是「玩法/系统侧」的，前端照理不渲染；出现时记为 meta 而不是 unhandled
META_COMMANDS = {
    "battle.pause", "battle.delay", "battle.lockfunction", "battle.unlockfunction",
    "battle.switchtodefaultuistate", "battle.ensureminsp", "battle.ensuremincost",
    "battle.lockautochesshud", "battle.unlockautochesshud", "battle.autochessonlyallow",
    "battle.autochessonlydisable", "battle.autochessregisterhandinst",
    "battle.autochessregisterbattlechar", "battle.autochesssetdeploytutorial",
    "battle.autochesssetequiptutorial", "battle.autochesssetpaused", "battle.setdragoperationlock",
    "battle.lockvase", "battle.elay", "battle.switchtodefaultuistate",
    "summonenemy", "summontrap", "sandboxv3summontrap", "tutorial", "condition",
    "inputblocker", "cooperatebattle.camerafocusto", "cooperatebattle.lockcamera",
    "sandboxbattle.camerafocusto", "sandboxbattle.lockcamera", "resetcamera",
    "camerafocusto", "uioperation", "gotopage", "gotocharinfo", "gotostage",
    "deliveritem", "withdraw", "withdrawsource", "obtain", "additem", "addfavor",
    "charselect.applysortfilter", "shop.switchtoptab", "gacha", "entertouristmode",
    "usewhiteloadingmaskonfinish", "arkodc_ensure_task_hud_stable", "startbattle",
    "createeffect", "finisheffect", "move", "setposition", "camerascale",
    "sandboxv2.ensuredungeonstable", "sandboxv2.ensuredungeonquest",
    "sandboxv2.dungeonfocusnode", "sandboxv2.closegainitempage", "sandboxv2.opengainitempage",
    "sandboxv2.settlegameandleave", "sandboxv2.dungeonbacktodungeonstate",
    "sandboxv3openshop", "sandboxv3activepredefine", "sandboxv3.dungeonfocusnode",
    "activity.resettoentry", "crisisv2.resettoentry", "crisisv2.focusslot",
    "crisisv2.switchmap", "crisisv2.hidepreview", "building.focusbroom",
    "building.ensureoperationmode", "building.privatereturn", "building.focusonprivateowner",
    "campaign.registerzonebtn", "campaign.focuszone", "autochess.focusstageinfo",
    "autochess.focusband", "autochess.shopdetailfocus", "autochess.shoplistfocusdiychess",
    "carving.selecthandcard", "carving.selectcardslot", "carving.focusbuycard",
    "firework.waitforcraftpagestable", "interlock.ensuremapstatus", "mixstory.focusstoryline",
    "narration", "emoji", "voicewithin", "playanim", "div", "optionbranch",
    "orderrift", "foginview", "fognotinview", "glitchtween", "condition", "save",
}


def _classify(cmd: str) -> tuple[str, bool]:
    """命令名 → (处理族, 是否已实现语义)。"""
    if cmd in HANDLERS:
        return "visual", True
    if cmd in META_COMMANDS or cmd.startswith("battle.") or cmd.startswith("sandbox") \
            or cmd.startswith("cooperatebattle.") or cmd.startswith("crisisv2.") \
            or cmd.startswith("building.") or cmd.startswith("campaign.") \
            or cmd.startswith("autochess.") or cmd.startswith("carving."):
        return "meta", False
    return "unknown", False


class CueBuilder:
    """节点列表 → cue 列表（保持行序；维护小状态机）。"""

    def __init__(self) -> None:
        self.cues: list[dict] = []
        self.unhandled: list[dict] = []
        self.command_counts: dict[str, int] = {}
        self.type_counts: dict[str, int] = {}
        self.warnings: list[str] = []
        self.index = 0

    # -- 内部 --------------------------------------------------------------
    def _push(self, node: dict, cue: dict) -> dict:
        cue.setdefault("lineNumber", node.get("lineNumber"))
        cue.setdefault("raw", node.get("raw"))
        if cue.get("raw") and len(cue["raw"]) > MAX_RAW:
            cue["raw"] = cue["raw"][:MAX_RAW] + "…"
        cue["index"] = self.index
        self.index += 1
        self.cues.append(cue)
        self.type_counts[cue.get("type", "?")] = self.type_counts.get(cue.get("type", "?"), 0) + 1
        return cue

    def add_node(self, node: dict) -> None:
        kind = node.get("kind")
        if kind == "dialogue":
            text = (node.get("text") or "").strip()
            if not text:
                return
            self._push(
                node,
                {
                    "kind": "dialogue",
                    "type": "dialogue",
                    "zh": text,
                    "spk_zh": (node.get("speaker") or "").strip(),
                    "narration": not (node.get("speaker") or "").strip(),
                },
            )
            return
        if kind == "narration":
            text = (node.get("text") or "").strip()
            if not text:
                return
            self._push(
                node,
                {"kind": "dialogue", "type": "dialogue", "zh": text, "spk_zh": "", "narration": True},
            )
            return
        if kind != "command":
            return

        cmd = node.get("command") or ""
        self.command_counts[cmd] = self.command_counts.get(cmd, 0) + 1
        fn = HANDLERS.get(cmd)
        if fn is not None:
            res = fn(node, node.get("args") or {})
            # (None, 台词型 payload) 约定
            if isinstance(res, tuple):
                _, payload = res
                self._push(node, payload)
                return
            if res is None:
                self._push(node, {"kind": "noop", "type": "command", "command": cmd})
                return
            if isinstance(res, list):
                for cue in res:
                    self._push(node, cue)
                return
            cue = dict(res)
            cue.setdefault("command", cmd)
            self._push(node, cue)
            return

        family, implemented = _classify(cmd)
        self.unhandled.append(
            {
                "command": cmd,
                "family": family,  # meta = 玩法/系统侧命令（不渲染）；unknown = 真不认识
                "lineNumber": node.get("lineNumber"),
                "raw": node.get("raw")[:MAX_RAW],
            }
        )
        self._push(
            node,
            {
                "kind": "unknown",
                "type": "meta" if family == "meta" else "unknown",
                "command": cmd,
                "args": node.get("args") or {},
                "content": node.get("content") or "",
                "implemented": implemented,
            },
        )

    def build(self, nodes: list[dict]) -> list[dict]:
        for node in nodes:
            self.add_node(node)
        return self.cues

    def stats(self) -> dict:
        summary = self._unhandled_summary()
        meta = [u for u in summary if u["family"] == "meta"]
        unknown = [u for u in summary if u["family"] != "meta"]
        return {
            "cues": len(self.cues),
            "commands": dict(sorted(self.command_counts.items(), key=lambda kv: -kv[1])),
            "cueTypes": dict(sorted(self.type_counts.items(), key=lambda kv: -kv[1])),
            "unhandledCount": len(self.unhandled),
            "unhandledMetaCount": sum(u["count"] for u in meta),
            "unhandledUnknownCount": sum(u["count"] for u in unknown),
            "unhandled": summary,
            "unhandledMeta": meta,
            "unhandledUnknown": unknown,
            "warnings": self.warnings,
        }

    def _unhandled_summary(self) -> list[dict]:
        agg: dict[str, dict] = {}
        for item in self.unhandled:
            cur = agg.setdefault(
                item["command"],
                {
                    "command": item["command"],
                    "family": item.get("family", "unknown"),
                    "count": 0,
                    "firstLine": item["lineNumber"],
                    "sample": item["raw"][:160],
                },
            )
            cur["count"] += 1
        return sorted(agg.values(), key=lambda d: -d["count"])


# ---------------------------------------------------------------------------
# 5. 对外 API
# ---------------------------------------------------------------------------

def parse_script_to_cues(text: str, source: str = "") -> dict:
    nodes = parse_script(text)
    builder = CueBuilder()
    cues = builder.build(nodes)
    stats = builder.stats()
    # 别名节点（dialogue/narration 用的是字符串 zh，其它 int）
    scene = Path(source).stem if source else ""
    out = {
        "version": VERSION,
        "source": source,
        "scene": scene,
        "stage": {"width": STAGE_W, "height": STAGE_H, "slotX": SLOT_X, "posMultiply": POS_MULTIPLY},
        "stats": stats,
        "unhandled": stats["unhandled"],
        "cues": cues,
        # 可直接喂给 library.playback_lines（读 graph["lines"]）的别名
        "graph": {"scene": scene, "lines": cues},
    }
    return out


def parse_file(path: str | Path) -> dict:
    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    return parse_script_to_cues(text, str(p))


# ---------------------------------------------------------------------------
# 6. CLI
# ---------------------------------------------------------------------------

def _print_stats(res: dict, top: int = 25) -> None:
    st = res["stats"]
    print(f"# {res['source'] or '(stdin)'}")
    print(f"cues: {st['cues']}")
    print("cue types:")
    for k, v in st["cueTypes"].items():
        print(f"  {k:20s} {v}")
    print(f"commands (top {top}):")
    for k, v in list(st["commands"].items())[:top]:
        print(f"  {k:24s} {v}")
    print(f"unhandled: {st['unhandledCount']} cues "
          f"(meta {st['unhandledMetaCount']} / unknown {st['unhandledUnknownCount']})")
    for u in st["unhandled"][:top]:
        print(f"  [{u['family']:7s}] {u['command']:22s} x{u['count']:<6d} line {u['firstLine']}  {u['sample'][:70]}")


def _corpus(root: Path, top: int) -> int:
    files = sorted(root.rglob("*.txt"))
    if not files:
        print(f"no .txt under {root}", file=sys.stderr)
        return 2
    import collections

    agg_cmd: collections.Counter = collections.Counter()
    agg_type: collections.Counter = collections.Counter()
    agg_unh: collections.Counter = collections.Counter()
    agg_unh_family: dict[str, str] = {}
    first_seen: dict[str, str] = {}
    failures: list[tuple[str, str]] = []
    total_cues = 0
    for i, f in enumerate(files, 1):
        try:
            res = parse_file(f)
        except Exception as exc:  # noqa: BLE001 - 语料统计要跑完全站，不能因单个文件中断
            failures.append((str(f), repr(exc)))
            continue
        total_cues += res["stats"]["cues"]
        agg_cmd.update(res["stats"]["commands"])
        agg_type.update(res["stats"]["cueTypes"])
        for u in res["stats"]["unhandled"]:
            agg_unh[u["command"]] += u["count"]
            agg_unh_family.setdefault(u["command"], u.get("family", "unknown"))
            first_seen.setdefault(u["command"], str(f))
        if i % 500 == 0:
            print(f"  ... {i}/{len(files)}", file=sys.stderr)
    print(f"files: {len(files)}  parsed: {len(files) - len(failures)}  failures: {len(failures)}")
    print(f"cues: {total_cues}")
    print(f"distinct commands: {len(agg_cmd)}")
    print("\n## cue types")
    for k, v in agg_type.most_common():
        print(f"  {k:20s} {v}")
    meta_n = sum(v for k, v in agg_unh.items() if agg_unh_family.get(k) == "meta")
    unknown_n = sum(v for k, v in agg_unh.items() if agg_unh_family.get(k) != "meta")
    print(
        f"\n## unhandled commands ({len(agg_unh)} distinct, {sum(agg_unh.values())} occurrences: "
        f"meta {meta_n} / unknown {unknown_n})"
    )
    print("\n### unknown（真不认识：笔误 / 未收录）")
    for k, v in agg_unh.most_common():
        if agg_unh_family.get(k) != "meta":
            print(f"  {k:26s} {v:7d}   e.g. {first_seen.get(k, '')}")
    print(f"\n### meta（玩法/系统侧命令，前端不渲染；top {top}）")
    for k, v in agg_unh.most_common():
        if agg_unh_family.get(k) == "meta" and top > 0:
            print(f"  {k:26s} {v:7d}   e.g. {first_seen.get(k, '')}")
            top -= 1
    if failures:
        print(f"\n## failures ({len(failures)})")
        for p, e in failures[:10]:
            print(f"  {p}: {e}")
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="PRTS 剧本 (.txt) → 结构化演出 cues（纯 Python，无第三方依赖）"
    )
    ap.add_argument("script", nargs="?", help="剧本文件路径（data/story/**/*.txt）")
    ap.add_argument("-o", "--out", help="输出 JSON 路径（缺省打印到 stdout）")
    ap.add_argument("--stats", action="store_true", help="打印统计（cue 数量 / 命令频次 / 未识别清单）")
    ap.add_argument("--corpus", help="扫描整个目录做全站统计（如 data/story）")
    ap.add_argument("--top", type=int, default=25, help="统计里最多列多少条（默认 25）")
    ap.add_argument("--indent", type=int, default=None, help="JSON 缩进（默认紧凑单行）")
    ap.add_argument("--raw", action="store_true", help="保留每行的 raw 原文（默认保留，--no-raw 去掉）")
    ap.add_argument("--no-raw", dest="raw", action="store_false")
    ap.add_argument("--quiet", action="store_true", help="只写文件，不打印统计")
    args = ap.parse_args(argv)

    if args.corpus:
        return _corpus(Path(args.corpus), args.top)
    if not args.script:
        ap.print_help()
        return 2

    res = parse_file(args.script)
    if not args.raw:
        for cue in res["cues"]:
            cue.pop("raw", None)
    text = json.dumps(res, ensure_ascii=False, indent=args.indent)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        if not args.quiet:
            _print_stats(res, args.top)
            print(f"\nwrote {args.out}")
    else:
        if not args.quiet:
            _print_stats(res, args.top)
            print()
        try:
            print(text)
        except BrokenPipeError:  # 管道给 head 时不要吐 traceback
            try:
                sys.stdout.close()
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
