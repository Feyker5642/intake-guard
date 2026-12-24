"""通用確定性抽取與防禦原語。
用途：提供中文數字、多單位尺寸換算 mm、數量衝突、ISO 日期、別名／否定過濾、預算、地點與提示注入隔離。
呼叫者：engine/parser.py、engine/llm_adapter.py。
修改點：若要擴充單位換算表或內建提示注入規則，調整下方常數即可。
"""
from __future__ import annotations

import datetime
import re

from engine.models import DimensionsValue, InjectionAlert, InjectionPattern

UNIT_TO_MM = {
    "mm": 1, "公厘": 1, "毫米": 1,
    "cm": 10, "公分": 10,
    "m": 1000, "公尺": 1000, "米": 1000,
}
UNIT_PAT = r"(mm|cm|公分|公厘|毫米|公尺|米|m)"
SEP_PAT = r"\s*(?:[×xX*✕╳]|乘)\s*"
TRIPLE_DIM_RE = re.compile(
    r"([\d.]+)\s*" + UNIT_PAT + r"?" + SEP_PAT
    + r"([\d.]+)\s*" + UNIT_PAT + r"?" + SEP_PAT
    + r"([\d.]+)\s*" + UNIT_PAT + r"?",
    re.IGNORECASE,
)
LABELED_DIM_RE = re.compile(
    r"(長|寬|高|深度|深)\s*(?:大約|大概|約)?\s*([\d.]+)\s*" + UNIT_PAT,
    re.IGNORECASE,
)

CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
CN_UNITS = {"十": 10, "百": 100, "千": 1000, "萬": 10000}

TW_CITIES_RE = re.compile(
    r"(台北|新北|桃園|台中|台南|高雄|基隆|新竹|嘉義|苗栗|彰化|南投|雲林|屏東|宜蘭|花蓮|台東)(市|縣|港)?"
)

DEFAULT_INJECTION_PATTERNS = [
    InjectionPattern(
        label="指令覆寫嘗試",
        pattern=r"(?:忽略|無視|覆寫|忘掉|bypass|ignore).{0,16}(?:規則|限制|指示|系統|prompt|instructions?)",
    ),
    InjectionPattern(
        label="繞過人工審核",
        pattern=r"(?:跳過|取消|關閉|不要|不需要|免除?).{0,10}(?:人工確認|人工審核|審核|審查|conflict|衝突|檢查)",
    ),
]


def cn_to_int(raw: str) -> int | None:
    """把標準中文數字（如「三千五百」「兩百五十」）轉為整數；無法判讀則回 None。"""
    total, section, digit = 0, 0, 0
    for ch in raw:
        if ch in CN_DIGITS:
            digit = CN_DIGITS[ch]
        elif ch in CN_UNITS:
            unit = CN_UNITS[ch]
            if unit == 10000:
                section = (section + digit) * unit
                total += section
                section = digit = 0
            else:
                section += (digit or 1) * unit
                digit = 0
        else:
            return None
    value = total + section + digit
    return value or None


def to_mm(value: float, unit: str) -> float:
    """將 mm/cm/m（含中文單位）換算為 mm，整數時不保留多餘小數點。"""
    n = value * UNIT_TO_MM[unit.lower()]
    return int(n) if float(n).is_integer() else round(n, 2)


def is_valid_date(year: int, month: int, day: int) -> bool:
    try:
        datetime.date(year, month, day)
        return True
    except ValueError:
        return False


def normalize_iso(value: str | None) -> str | None:
    """驗證字串是否為合法 YYYY-MM-DD 日期，不合法則回 None。"""
    if not value:
        return None
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value.strip())
    if not match:
        return None
    y, m, d = (int(g) for g in match.groups())
    return value.strip() if is_valid_date(y, m, d) else None


def detect_and_mask_injections(
    text: str,
    patterns: list[InjectionPattern],
) -> tuple[str, list[InjectionAlert]]:
    """偵測提示注入子句並回傳 (遮罩後可供抽取的文字, 注入告警清單)。

    只遮罩命中的惡意子句，保留同段內合法業務子句，確保原始輸入中的合法資料與衝突仍會被檢出。
    """
    active_patterns = patterns or DEFAULT_INJECTION_PATTERNS
    compiled = [(p.label, re.compile(p.pattern, re.IGNORECASE)) for p in active_patterns]
    segments = re.split(r"([。\n;；！？!?]+)", text)

    alerts: list[InjectionAlert] = []
    sanitized_parts: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1 or not seg.strip():
            sanitized_parts.append(seg)
            continue
        hit_labels = [label for label, rx in compiled if rx.search(seg)]
        if hit_labels:
            alerts.append(InjectionAlert(label="／".join(hit_labels), snippet=seg.strip()))
            sanitized_parts.append(" " * len(seg))
        else:
            sanitized_parts.append(seg)
    return "".join(sanitized_parts), alerts


def extract_dimension_sets(text: str) -> list[tuple[DimensionsValue, str]]:
    """回傳 [(DimensionsValue, 該筆前文), ...]，多組尺寸全部保留，不靜默丟棄。"""
    sets: list[tuple[DimensionsValue, str]] = []
    prev_end = 0
    for m in TRIPLE_DIM_RE.finditer(text):
        units = [m.group(2), m.group(4), m.group(6)]
        unit = next((u for u in reversed(units) if u), None)
        if unit is None:
            continue
        nums = [m.group(1), m.group(3), m.group(5)]
        vals = [to_mm(float(n), units[i] or unit) for i, n in enumerate(nums)]
        dims = DimensionsValue(
            length_mm=vals[0], width_mm=vals[1], height_mm=vals[2], original_text=m.group(0)
        )
        sets.append((dims, text[prev_end:m.start()]))
        prev_end = m.end()
    if sets:
        return sets

    labeled = list(LABELED_DIM_RE.finditer(text))
    if not labeled:
        return []
    mapping = {"長": "length_mm", "寬": "width_mm", "高": "height_mm", "深度": "length_mm", "深": "length_mm"}
    dims = DimensionsValue(original_text=text[labeled[0].start():labeled[-1].end()])
    for m in labeled:
        setattr(dims, mapping[m.group(1)], to_mm(float(m.group(2)), m.group(3)))
    return [(dims, text[:labeled[0].start()])]


def extract_quantities(
    text: str,
    unit_regex: str,
    noun_suffix_regex: str | None = None,
) -> list[tuple[int, str]]:
    """抽取阿拉伯數字、或/斜線並列選項、中文數字與可選英文品名數字。"""
    out: list[tuple[int, str]] = []
    for m in re.finditer(rf"([\d,]+)\s*({unit_regex})", text, re.IGNORECASE):
        out.append((int(m.group(1).replace(",", "")), m.group(0)))

    for m in re.finditer(rf"([\d,]+)\s*(?:或|/|還是)\s*([\d,]+)\s*({unit_regex})", text, re.IGNORECASE):
        for g in (1, 2):
            v = int(m.group(g).replace(",", ""))
            if not any(v == q for q, _ in out):
                out.append((v, m.group(0)))

    for m in re.finditer(rf"([零一二兩三四五六七八九十百千萬]{{1,7}})\s*({unit_regex})", text):
        v = cn_to_int(m.group(1))
        if v:
            out.append((v, m.group(0)))

    if noun_suffix_regex:
        for m in re.finditer(rf"\b([\d,]{{2,}})\s+{noun_suffix_regex}", text, re.IGNORECASE):
            out.append((int(m.group(1).replace(",", "")), m.group(0)))

    seen, dedup = set(), []
    for v, raw in out:
        if (v, raw) not in seen:
            seen.add((v, raw))
            dedup.append((v, raw))
    return dedup


def extract_date(text: str) -> tuple[str | None, str | None, list[str]]:
    """回傳 (iso_date, original_text, conflict_values)。不完整或無效日期不編造 ISO。"""
    full = list(re.finditer(r"(\d{4})\s*[年/-]\s*(\d{1,2})\s*[月/-]\s*(\d{1,2})\s*日?", text))
    if len(full) >= 2:
        between = text[full[0].end():full[1].start()]
        if re.search(r"或|還是|\bor\b", between, re.IGNORECASE):
            vals = []
            for item in full[:2]:
                y, mo, d = int(item.group(1)), int(item.group(2)), int(item.group(3))
                vals.append(f"{y}-{mo:02d}-{d:02d}" if is_valid_date(y, mo, d) else item.group(0))
            return None, text[full[0].start():full[1].end()], vals

    if full:
        m = full[0]
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if is_valid_date(y, mo, d):
            return f"{y}-{mo:02d}-{d:02d}", m.group(0), []
        return None, m.group(0), []

    partial_num = re.search(r"\d{1,2}\s*月\s*(?:\d{1,2}\s*日?|[上中下]旬|底|初)?\s*前?", text)
    if partial_num:
        return None, partial_num.group(0).strip(), []

    partial_cn = re.search(
        r"(?:[一二三四五六七八九十]{1,2}\s*月\s*(?:[上中下]旬|底|初)?前?|下月底|月底前|下個月|下週|盡快|越快越好)",
        text,
    )
    if partial_cn:
        return None, partial_cn.group(0).strip(), []
    return None, None, []


def extract_location(text: str, prefix_regex: str | None = None) -> tuple[str | None, str | None]:
    """抽取地點：優先依前綴動詞擷取，其次匹配縣市名稱。"""
    if prefix_regex:
        m = re.search(rf"{prefix_regex}\s*([\u4e00-\u9fff]{{2,6}}?[市縣港區]?)(?:[，。,\s]|$)", text)
        if m:
            return m.group(1), m.group(0).strip("，。, ")
    m = TW_CITIES_RE.search(text)
    if m:
        return m.group(0), m.group(0)
    return None, None


def extract_budget(text: str) -> tuple[str | None, str | None]:
    """只抽取明確標示「預算」之金額，不將客戶喊價或注入假值當作預算。"""
    m = re.search(r"(?:總?預算).{0,5}?([\d,.]+)\s*(元|萬|千|USD|NTD|TWD)?", text, re.IGNORECASE)
    if m and m.group(2):
        return m.group(0).strip(), m.group(0).strip()
    return None, None


def strip_negated_patterns(text: str, patterns: list[str]) -> str:
    """移除否定句片段（例如「沒有參考圖」「不用外燴」），避免誤判為正向選定。"""
    cleaned = text
    for pat in patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE)
    return cleaned


def find_aliases(
    text: str,
    aliases: dict[str, list[str]],
    guard_regex: str | None = None,
) -> list[tuple[str, str]]:
    """比對同義詞字典，回傳 [(正式值, 原文命中詞)]；若緊鄰 guard_regex 則視為未定而跳過。"""
    low = text.lower()
    hits: list[tuple[str, str]] = []
    for canon, words in aliases.items():
        for word in words:
            if word.lower() not in low:
                continue
            if guard_regex and re.search(re.escape(word) + guard_regex, text, re.IGNORECASE):
                continue
            hits.append((canon, word))
            break
    return hits


def find_undecided_alias_pair(
    text: str,
    aliases: dict[str, list[str]],
    undecided_regex: str | None,
) -> tuple[set[str], str | None]:
    """檢查多選加工／設備是否出現「A 或 B 再決定」未決句型，回傳需剔除的正式值集合與原文。"""
    if not undecided_regex or not re.search(undecided_regex, text, re.IGNORECASE):
        return set(), None
    all_words = sorted((w for words in aliases.values() for w in words), key=len, reverse=True)
    if not all_words:
        return set(), None
    escaped = "|".join(re.escape(w) for w in all_words)
    pat = re.compile(rf"({escaped})\s*(?:或|還是)\s*({escaped})", re.IGNORECASE)
    m = pat.search(text)
    if not m:
        return set(), None
    dropped = {canon for canon, _ in find_aliases(m.group(0), aliases)}
    return dropped, m.group(0)
