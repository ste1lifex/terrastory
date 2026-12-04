"""中文 TTS 文本正则化（TN）。

GLM 自己的 text_normalize 走 WeTextProcessing，对「12月23日」「8:32 P.M.」这类
日期时间读得不对（会念成「一二月二三日」），必须在送合成前自己转一遍中文。

设计原则：
  * **只改该读的**。数字在编号里（12F / Mon3tr / ELC-001 / RI-FLDOP-41a0d7fc）不动，
    否则会念成「十二F」「Mon三tr」。
  * 日期、时刻、百分比、纯数量 → 中文读法。
  * 幂等：转完再跑一次结果不变。

用法：
    from terrastory import tn
    speak = tn.normalize("12月23日")        # -> "十二月二十三日"
    python -m terrastory.tn "111111"        # -> 十一万一千一百一十一
"""
from __future__ import annotations

import re

DIG = "零一二三四五六七八九"

# 数字后面跟这些量词/单位时，必须读成中文数字
_UNITS = (
    "年|月|日|号|岁|级|层|楼|区|个|人|名|位|种|次|回|遍|天|周|小时|分钟|分|秒|"
    "米|厘米|毫米|公里|千米|克|公斤|千克|吨|度|倍|条|只|辆|台|件|项|套|张|页|"
    "章|节|篇|段|步|招|剂|毫升|升|瓦|伏|度|层|排|列|组|队|班|届|期|版|处|点|"
    "成|折|万|亿|千|百|十"
)

# 编号：夹在字母/连字符里的数字。命中就整段跳过，不转。
_CODE_PATTERNS = [
    re.compile(r"[A-Za-z][A-Za-z0-9]*[-_]?[0-9]+[A-Za-z0-9]*"),   # Mon3tr, ELC-001, B25, 12F 的 F 侧
    re.compile(r"[0-9]+[A-Za-z][A-Za-z0-9]*"),                    # 12F, 3D
    re.compile(r"[0-9]+(?:[-_][0-9A-Za-z]+){2,}"),                # 41a0d7fc 之类长编号
]


# 专名发音表：拼写和读音对不上的词，先整体替换再走后面的规则。
# 加词条 = 加一行；键会被当作大小写不敏感的字面量匹配。
PRONOUNCE = {
    "mon3tr": "monster",   # 凯尔希的召唤物，念英文 monster
    "12f": "十二F",         # 干员 12F，念「十二F」
}


# 拉丁缩写：直接展开成 TTS 念得对的写法。
# 只处理带词边界的整词，避免把 "Dragon" 里的 Dr 也换掉。
_ABBREV = [
    (re.compile(r"(?<![A-Za-z])Dr\.(?![A-Za-z])", re.IGNORECASE), "Doctor"),   # Dr.博士
    (re.compile(r"(?<![A-Za-z])Dr(?![A-Za-z.])", re.IGNORECASE), "Doctor"),    # 不带点的 Dr
    (re.compile(r"(?<![A-Za-z])Miss\.(?![A-Za-z])", re.IGNORECASE), "Miss"),  # Miss.xxx
]


def _apply_abbrev(text: str) -> str:
    for pat, rep in _ABBREV:
        text = pat.sub(rep, text)
    return text


def _apply_pronounce(text: str) -> str:
    """按 PRONOUNCE 做长词优先的字面替换。"""
    for key in sorted(PRONOUNCE, key=len, reverse=True):
        text = re.sub(re.escape(key), PRONOUNCE[key], text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------- 整数 -> 中文
def _four(x: int) -> str:
    """0..9999 -> 中文（不含前后零）。"""
    assert 0 <= x <= 9999
    th, h, t, u = x // 1000, (x // 100) % 10, (x // 10) % 10, x % 10
    out = []
    if th:
        out.append(DIG[th] + "千")
    if h:
        out.append(DIG[h] + "百")
    elif th:
        out.append("零")
    if t:
        # 10..19 读「十X」而不是「一十X」
        out.append("十" if (t == 1 and not th and not h) else DIG[t] + "十")
    elif th or h:
        out.append("零")
    if u:
        out.append(DIG[u])
    s = "".join(out)
    # 去掉尾部多余的「零」（如 1100 -> 一千一百零零）
    s = re.sub("零+", "零", s)
    while s.endswith("零"):
        s = s[:-1]
    return s


def int2zh(n: int) -> str:
    """整数 -> 中文读法。支持到万亿级。"""
    if n == 0:
        return "零"
    if n < 0:
        return "负" + int2zh(-n)
    parts = []
    yi, rest = divmod(n, 10 ** 8)
    wan, ge = divmod(rest, 10 ** 4)
    if yi:
        parts.append(_four(yi) + "亿")
    if wan:
        head = "零" if (yi and wan < 1000) else ""
        parts.append(head + _four(wan) + "万")
    if ge:
        head = "零" if ((yi or wan) and ge < 1000) else ""
        body = _four(ge)
        if body == "零":
            body = ""
        parts.append(head + body)
    s = "".join(parts)
    return s or "零"


def digits2zh(s: str) -> str:
    """逐位读（年份用）。"""
    return "".join(DIG[int(c)] if c.isdigit() else c for c in s)


def _num(s: str) -> str:
    """纯数字串 -> 中文（保留前导零的逐位读）。"""
    if not s.isdigit():
        return s
    if len(s) > 1 and s[0] == "0":
        return digits2zh(s)
    return int2zh(int(s))


def _dec(s: str) -> str:
    if "." not in s:
        return _num(s)
    a, _, b = s.partition(".")
    return _num(a) + "点" + digits2zh(b)


# ---------------------------------------------------------------- 分步规则
def _protect_codes(text: str) -> tuple[str, list[str]]:
    """把编号挖走，避免被后面的数字规则误伤。"""
    stash: list[str] = []

    def sub(m: re.Match) -> str:
        stash.append(m.group(0))
        return chr(0xE000 + len(stash) - 1)

    for pat in _CODE_PATTERNS:
        text = pat.sub(sub, text)
    return text, stash


def _restore_codes(text: str, stash: list[str]) -> str:
    out = []
    for ch in text:
        if 0xE000 <= ord(ch) < 0xE000 + len(stash):
            out.append(stash[ord(ch) - 0xE000])
        else:
            out.append(ch)
    return "".join(out)


_AMPM = re.compile(r"\s*(?:A\.?\s?M\.?|a\.?\s?m\.?|上午)\s*$")
_PMPM = re.compile(r"\s*(?:P\.?\s?M\.?|p\.?\s?m\.?|下午)\s*$")


# ---------------------------------------------------------------- 舞台提示
# 剧本里夹在台词里的「（小声）」「（叹气）」这类是演出提示，不该念出来；
# 但「（奶奶……对了！）」这种是内心独白，必须念。
# 判别方式：括号内只含下列词表里的动作/语气词（且不含标点、长度很短）才算提示。
_CUE_WORDS = (
    "小声", "低声", "高声", "大声", "轻声", "柔声", "朗声", "沉声", "厉声", "冷声",
    "叹气", "深呼吸", "吸气", "喘气", "喘", "咽口水", "吸溜鼻子", "吸鼻子", "抽鼻子",
    "点头", "摇头", "使劲点头", "用力点头", "使劲摇头", "摆手", "摊手", "耸肩",
    "做口型", "竖起耳朵", "撇耳朵", "不满地撇耳朵", "跺脚", "着急跺脚",
    "咀嚼胡萝卜干", "咀嚼", "嚼", "笑", "冷笑", "苦笑", "轻笑", "干笑", "失笑",
    "沉默", "停顿", "顿", "顿了顿", "喃喃", "嘟囔", "小声嘟囔", "嘀咕",
    "哭腔", "哽咽", "抽泣", "发抖", "颤抖", "咬牙", "叹气声", "哼声", "鼻音",
    "打了个喷嚏", "咳嗽", "清嗓子", "迟疑", "犹豫", "无奈", "扶额", "挠头",
    "回头", "抬头", "低头", "转身", "走近", "后退", "坐下", "站起",
)
_ATTITUDE = re.compile(r"^[不满地 angrily 高声低声 急切 迟疑 无奈 得意 苦涩 认真 缓缓 轻轻]+$")


def _is_cue(inner: str) -> bool:
    """括号内容是不是「演出提示」。"""
    t = inner.strip()
    if not t or len(t) > 8:
        return False
    # 含标点 / 省略号 / 问号感叹号 → 是台词（内心独白），不是提示
    if re.search(r"[，。、；：？！…—~,.;:?!]", t):
        return False
    return t in _CUE_WORDS or _ATTITUDE.match(t) is not None


def _strip_cues(text: str) -> str:
    """去掉演出提示括号，保留内心独白；顺带去掉 *…* 包裹的音效/粗口占位。"""
    # *雷姆必拓粗口* / *富有个性的怪叫声* 这类是占位描写，念出来就变成
    # 「星号雷姆必拓粗口星号」，直接删掉。
    text = re.sub(r"\*[^*\n]{1,40}\*", "", text)
    # 「终~于来了」这类拖长音用的波浪号，别念出来
    text = re.sub(r"[~～]+", "", text)
    def repl(m: re.Match) -> str:
        return "" if _is_cue(m.group(1)) else m.group(0)
    return re.sub(r"[（(]([^）)]{1,12})[）)]", repl, text)


# ---------------------------------------------------------------- 异体/误读替换
# GLM 自带 configs/custom_replace.jsonl（噢→哦、欸→诶），但它用的是相对路径
# './configs/custom_replace.jsonl'，而我们的 gen_chapter 在仓库根启动，
# 文件找不到 → 这两个替换被静默跳过。结果「欸」走 pypinyin 拿到 ai1（āi），
# 而对话里的「欸」是叹词，应该是 éi/ēi，听感完全不对。
# 所以在这里自己兜住，与 cwd 无关。
_VARIANT = {"欸": "诶", "噢": "哦"}


def _apply_variant(text: str) -> str:
    for a, b in _VARIANT.items():
        text = text.replace(a, b)
    return text


def normalize(text: str) -> str:
    """主入口：可朗读的中文文本。"""
    if not text:
        return ""
    s = text
    # 防御性清洗：转义换行、残留富文本标签（正常管线里 clean_text 已处理，
    # 但 TN 也可能被单独调用）
    s = s.replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
    s = re.sub(r"<[^<>]{0,80}>", "", s)
    s = s.replace("\u3000", " ").replace("\u200b", "")
    s = _apply_variant(s)       # 欸→诶、噢→哦（GLM 那张表因相对路径没生效）
    s = _strip_cues(s)          # （小声）（叹气）这类演出提示不念
    s = re.sub(r"\s{2,}", " ", s).strip()
    s = re.sub(r"^[，,、；;：:。\.\s]+", "", s)      # 删掉提示后残留的行首标点
    s = _apply_abbrev(s)
    s = _apply_pronounce(s)
    s, stash = _protect_codes(s)

    # 1) 日期时间：1098年12月25日 8:32 P.M.
    def _datetime(m: re.Match) -> str:
        y, mo, d, hh, mm, ap = m.groups()
        out = []
        if y:
            out.append(digits2zh(y) + "年")
        if mo:
            out.append(_num(mo) + "月")
        if d:
            out.append(_num(d) + "日")
        if hh:
            period = ""
            if ap:
                period = "下午" if ap.lower().startswith(("p", "下午")) else "上午"
            # 口语保留 12 小时制：8:32 P.M. -> 下午八点三十二分
            out.append(period + _num(hh) + "点"
                       + (_num(mm) + "分" if mm and mm != "00" else ""))
        return "".join(out)

    s = re.sub(
        r"(?:(\d{3,4})年)?(?:(\d{1,2})月)?(?:(\d{1,2})[日号])?"
        r"(?:\s*(\d{1,2})[:：](\d{2})\s*(A\.?\s?M\.?|P\.?\s?M\.?|上午|下午)?)?",
        lambda m: _datetime(m) if any(m.groups()[:5]) else m.group(0),
        s,
        flags=re.IGNORECASE,
    )

    # 2) 单独的年（年份逐位读）
    s = re.sub(r"(\d{3,4})年", lambda m: digits2zh(m.group(1)) + "年", s)
    # 3) 月 / 日 / 号
    s = re.sub(r"(\d{1,2})月", lambda m: _num(m.group(1)) + "月", s)
    s = re.sub(r"(\d{1,2})([日号])", lambda m: _num(m.group(1)) + m.group(2), s)
    # 4) 时刻（剩下的 12:34）
    def _clock(m: re.Match) -> str:
        hh, mm, ap = m.group(1), m.group(2), m.group(3)
        period = ""
        if ap:
            period = "下午" if ap.lower()[0] == "p" or ap == "下午" else "上午"
        return period + _num(hh) + "点" + (_num(mm) + "分" if mm != "00" else "")
    s = re.sub(r"(\d{1,2})[:：](\d{2})\s*(A\.?\s?M\.?|P\.?\s?M\.?|上午|下午)?",
               lambda m: _clock(m) if m.group(1) else m.group(0), s, flags=re.IGNORECASE)

    # 5) 百分比 / 千分比
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", lambda m: "百分之" + _dec(m.group(1)), s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*‰", lambda m: "千分之" + _dec(m.group(1)), s)
    # 6) 分数 3/4
    s = re.sub(r"(?<!\d)(\d+)\s*/\s*(\d+)(?!\d)", lambda m: _num(m.group(2)) + "分之" + _num(m.group(1)), s)
    # 7) 摄氏度 / 度
    s = re.sub(r"(\d+(?:\.\d+)?)\s*℃", lambda m: _dec(m.group(1)) + "摄氏度", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*°\s*C", lambda m: _dec(m.group(1)) + "摄氏度", s)
    # 8) 范围 3-5 / 3~5
    s = re.sub(r"(?<=\d)\s*[-~～]\s*(?=\d)", "到", s)
    # 9) 小数
    s = re.sub(r"(?<!\d)(\d+)\.(\d+)(?!\d)", lambda m: _dec(m.group(0)), s)
    # 10) 剩下的纯整数（含紧跟单位）
    s = re.sub(r"\d+", lambda m: _num(m.group(0)), s)

    # 11) 符号
    s = s.replace("/", "，").replace("&", "和")
    s = s.replace("+", "加").replace("×", "乘").replace("→", "到")
    s = re.sub(r"[*#^@|\\]", "", s)
    s = re.sub(r"\s+", " ", s).strip()

    return _restore_codes(s, stash)


# ---------------------------------------------------------------- 自测
_CASES = [
    ("12月23日", "十二月二十三日"),
    ("111111", "十一万一千一百一十一"),
    ("1098年12月25日 8:32 P.M.", "一零九八年十二月二十五日下午八点三十二分"),
    ("11:28 a.m.", "上午十一点二十八分"),
    ("7:00 P.M.", "下午七点"),
    ("1079年", "一零七九年"),
    ("超过30%", "超过百分之三十"),
    ("3.5", "三点五"),
    ("4小时前", "四小时前"),
    ("第3章", "第三章"),
    ("10000", "一万"),
    ("100000001", "一亿零一"),
    ("1001", "一千零一"),
    ("1100", "一千一百"),
    ("20", "二十"),
    ("编号为“ELC-001”", "编号为“ELC-001”"),
    ("Mon3tr", "monster"),
    ("权限水平：8", "权限水平：八"),
    ("我不能完全保证这能够奏效，Mon3tr。", "我不能完全保证这能够奏效，monster。"),
    ("那，以后你就叫12F好了！", "那，以后你就叫十二F好了！"),
    ("MON3TR 来了", "monster 来了"),
    ("Dr.博士，你如果没有别的事，可以先离开。", "Doctor博士，你如果没有别的事，可以先离开。"),
    ("希望你能完好无损地把它带回来，Dr.博士。", "希望你能完好无损地把它带回来，Doctor博士。"),
    ("Dr 来了", "Doctor 来了"),
    ("Dragon", "Dragon"),
]

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        print(normalize(" ".join(sys.argv[1:])))
        raise SystemExit

    bad = 0
    for src, want in _CASES:
        got = normalize(src)
        ok = got == want
        bad += not ok
        print(("  ok  " if ok else "  FAIL") + f" {src!r} -> {got!r}" + ("" if ok else f"  期望 {want!r}"))
    # 幂等性
    for src, _ in _CASES:
        a, b = normalize(src), normalize(normalize(src))
        if a != b:
            bad += 1
            print(f"  FAIL 幂等 {src!r}: {a!r} != {b!r}")
    print(f"\n{bad} 个失败")
    raise SystemExit(1 if bad else 0)
