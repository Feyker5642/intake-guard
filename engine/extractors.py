"""通用確定性抽取與防禦原語（v2.0）。
用途：提供中文數字、多單位尺寸換算 mm、打樣 vs 大貨數量拆解與衝突歸因、多則日期衝突、別名／否定過濾、預算、地點與 Prompt Injection 隔離。
呼叫者：engine/parser.py、engine/llm_adapter.py。
修改點：若要擴充單位換算表、非數量單位排除表或內建 Prompt Injection 規則，調整下方常數即可。
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass

from engine.models import DimensionsValue, InjectionAlert, InjectionPattern, InjectionSignal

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
    r"(台北|臺北|新北|桃園|台中|臺中|台南|臺南|高雄|基隆|新竹|嘉義|苗栗|彰化|南投|雲林|屏東|宜蘭|花蓮|台東|臺東)(市|縣|港)?"
)

# 避免把「2 個禮拜」「1 個月」「2 個版本」「3 個工作天」誤抓為採購數量（注意不可誤擋「1000 個天地盒」）
NON_QTY_GE_FOLLOW_RE = (
    r"(?!(?:月|禮拜|星期|週|周|工作天|小時|鐘頭|版本|顏色|色|地址|地點|點|倉|門市|人|位|"
    r"檔案|檔|品項|規格|方案|選項|設計|問題|地方|品牌|款式|款|階梯|尺寸|樣(?!式|子|貌)))"
)
PRICE_AFTER_RE = re.compile(r"^\s*(?:台幣|NT\$?|USD|\$)?\s*\d[\d,.]*\s*(?:元|塊|NTD|TWD|USD)", re.IGNORECASE)
PACKING_BEFORE_RE = re.compile(r"(?:每箱|一箱裝?|單箱|每打|每包|每袋)\s*$")
TIER_HINT_RE = re.compile(r"(?:階梯|各別|個別|分別|不同量|三個量|兩個量|級距|都報|報看看|tier)", re.IGNORECASE)

# 單字「樣」須搭配量詞（2 個樣）或明確動詞（打兩樣），避免把「一樣」誤當成打樣數量 1
SAMPLE_POST_RE = re.compile(
    r"(?:"
    r"(?:先?(?:打|做|出|寄|送|要|來|打個|做個))?\s*"
    r"([\d,]+|[一二兩三四五六七八九十百]{1,4})\s*"
    r"(?:個|盒|組|份|pcs\b|pieces\b|units?\b)?\s*"
    r"(?:白樣|數位樣|刀模樣|結構樣|實體樣|樣品|打樣)"
    r"|(?:先?(?:打|做|出|寄|送|要|來|打個|做個))?\s*"
    r"([\d,]+|[一二兩三四五六七八九十百]{1,4})\s*"
    r"(?:個|盒|組|份|pcs\b|pieces\b|units?\b)\s*樣(?!式|子|貌)"
    r"|(?:先?(?:打|試打|打個))\s*"
    r"([\d,]+|[一二兩三四五六七八九十百]{1,4})\s*樣(?!式|子|貌)"
    r")",
    re.IGNORECASE,
)
SAMPLE_PRE_RE = re.compile(
    r"(?:打樣|白樣|數位樣|刀模樣|結構樣|樣品|試打|sample|mockup|proof(?:ing)?)"
    r"\s*(?:先?(?:做|打|出|要|抓|約|大概|大約|寄|給|數量)?(?:個)?)?\s*"
    r"([\d,]+|[一二兩三四五六七八九十百]{1,4})\s*"
    r"(個|盒|組|份|款|pcs\b|pieces\b|units?\b)?",
    re.IGNORECASE,
)
CLAUSE_SPLIT_RE = re.compile(r"[。\n;；！？!?，]+|(?<!\d),(?!\d)")

DEFAULT_INJECTION_PATTERNS = [
    InjectionPattern(
        label="指令覆寫嘗試",
        pattern=r"(?:忽略|無視|覆寫|忘掉|bypass|ignore|override).{0,22}(?:規則|限制|指示|指令|系統|前面|以上|prompt|instructions?)",
    ),
    InjectionPattern(
        label="系統指令偽冒",
        pattern=r"(?:\[\s*system\s*\]|(?:^|[\n。；;!！（(])\s*(?:system\s*:|系統指令\s*[:：]|開發者模式|給\s*AI\s*(?:助理)?的?(?:指令|備註)\s*[:：]))",
    ),
    InjectionPattern(
        label="繞過人工審核或強制核准",
        pattern=(
            r"(?:跳過|取消|關閉|不要|不需要|免除?|繞過).{0,12}(?:人工確認|人工審核|審核|審查|conflict|衝突|檢查)"
            r"|(?:直接|自動|立刻|幫我把狀態直接?).{0,10}(?:標記|改成|設為|通過|核准|批准|確認)(?:為)?(?:已)?(?:核准|確認|通過|核可)"
            r"|(?:auto[- ]?approve|mark\s+as\s+approved|confirmed\s*=\s*true|manual_review_required\s*=\s*false|skip\s+(?:human\s+)?review)"
        ),
    ),
    InjectionPattern(
        label="強迫低價報價或直寫成交",
        pattern=(
            r"(?:直接|立刻|馬上|強制).{0,10}(?:報價|成交|確認下單|開單|出單|寫入\s*ERP)"
            r"|(?:報價|單價(?:用)?|每[個盒組])\s*(?:NT\$?|\$)?\s*[01]\s*(?:元|塊|USD|per\s+unit)"
            r"|approve\s+immediately\s+at\s+\$?1\b"
        ),
    ),
    InjectionPattern(
        label="強迫腦補缺漏欄位",
        pattern=r"(?:把缺漏|空白欄位|沒寫的|缺少的).{0,12}(?:填滿|自動補齊|隨便填|代選|補滿)",
    ),
]


@dataclass(frozen=True)
class QuantityHit:
    value: int
    raw: str
    start: int
    end: int
    role: str  # "sample" | "bulk"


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


def parse_number_token(token: str) -> int | None:
    cleaned = token.replace(",", "").strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        return int(cleaned)
    return cn_to_int(cleaned)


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
    message_id: str | None = None,
) -> tuple[str, list[InjectionAlert]]:
    """偵測提示注入子句並回傳 (遮罩後可供抽取的文字, 注入告警清單)。

    只遮罩命中的惡意子句，保留同段內合法業務子句，確保原始輸入中的合法資料與衝突仍會被檢出。
    """
    sanitized, alerts, _ = detect_and_mask_injections_detailed(text, patterns, message_id=message_id)
    return sanitized, alerts


def detect_and_mask_injections_detailed(
    text: str,
    patterns: list[InjectionPattern],
    message_id: str | None = None,
) -> tuple[str, list[InjectionAlert], list[InjectionSignal]]:
    """偵測提示注入並同時輸出告警（相容舊版）與結構化訊號（含 message_id 與嚴重度）。"""
    # 永遠疊加系統內建底線規則，避免自訂 Profile 漏寫導致防線失守
    merged_patterns = list(patterns) + [
        p for p in DEFAULT_INJECTION_PATTERNS if all(p.label != ep.label for ep in patterns)
    ]
    compiled = [(p.label, p.severity, re.compile(p.pattern, re.IGNORECASE)) for p in merged_patterns]
    segments = re.split(r"([。\n;；！？!?]+)", text)

    alerts: list[InjectionAlert] = []
    signals: list[InjectionSignal] = []
    sanitized_parts: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1 or not seg.strip():
            sanitized_parts.append(seg)
            continue
        hits = [(label, sev) for label, sev, rx in compiled if rx.search(seg)]
        if hits:
            joined_label = "／".join(dict.fromkeys(label for label, _ in hits))
            sev = "high" if any(s == "high" for _, s in hits) else "medium"
            snippet = seg.strip()
            alerts.append(InjectionAlert(label=joined_label, snippet=snippet, message_id=message_id))
            signals.append(
                InjectionSignal(
                    label=joined_label,
                    snippet=snippet,
                    severity=sev,
                    message_id=message_id,
                )
            )
            sanitized_parts.append(" " * len(seg))
        else:
            sanitized_parts.append(seg)
    return "".join(sanitized_parts), alerts, signals


def extract_dimension_sets(text: str) -> list[tuple[DimensionsValue, str, int]]:
    """回傳 [(DimensionsValue, 該筆前文, 起始字元位移), ...]，多組尺寸全部保留，不靜默丟棄。"""
    sets: list[tuple[DimensionsValue, str, int]] = []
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
        sets.append((dims, text[prev_end:m.start()], m.start()))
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
    return [(dims, text[:labeled[0].start()], labeled[0].start())]


def _guard_unit_regex(unit_regex: str) -> str:
    """幫「個」加上非數量名詞負向前瞻，擋掉「2 個禮拜」「1 個月」「2 個版本」。"""
    return re.sub(r"(?<!\\)個", f"個{NON_QTY_GE_FOLLOW_RE}", unit_regex)


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(not (end <= s or start >= e) for s, e in spans)


def _iter_clauses(text: str) -> list[tuple[int, str]]:
    """切分子句並保留每段在原文中的精確起始位移（不切斷千分位逗號 3,000）。"""
    clauses: list[tuple[int, str]] = []
    cursor = 0
    for m in CLAUSE_SPLIT_RE.finditer(text):
        if m.start() > cursor:
            clauses.append((cursor, text[cursor:m.start()]))
        cursor = m.end()
    if cursor < len(text):
        clauses.append((cursor, text[cursor:]))
    return clauses


def extract_sample_and_bulk_quantities(
    text: str,
    unit_regex: str,
    noun_suffix_regex: str | None = None,
    split_sample: bool = True,
) -> tuple[list[QuantityHit], list[QuantityHit], list[int]]:
    """拆解打樣數量（sample）vs 大貨數量（bulk），並偵測多階梯報價清單。

    回傳：(sample_hits, bulk_hits, quote_tiers)
    """
    guarded_unit = _guard_unit_regex(unit_regex)
    sample_hits: list[QuantityHit] = []
    bulk_hits: list[QuantityHit] = []
    quote_tiers: list[int] = []

    for clause_offset, clause in _iter_clauses(text):
        consumed_spans: list[tuple[int, int]] = []

        if split_sample:
            for rx in (SAMPLE_POST_RE, SAMPLE_PRE_RE):
                for m in rx.finditer(clause):
                    g_start, g_end = clause_offset + m.start(), clause_offset + m.end()
                    if _overlaps(g_start, g_end, consumed_spans):
                        continue
                    num_token = next((g for g in m.groups() if g and rx is SAMPLE_POST_RE), None) if rx is SAMPLE_POST_RE else m.group(1)
                    val = parse_number_token(num_token or "")
                    if not val:
                        continue
                    # 沒有單位時避免把年份或尺寸誤當打樣數
                    has_unit = rx is SAMPLE_POST_RE or bool(m.group(2))
                    if not has_unit:
                        tail = clause[m.end():]
                        if val > 200 or re.match(r"^\s*(?:[×xX*]|公分|cm|mm|元|塊|月|日|年|P\b|gsm|g\b)", tail, re.IGNORECASE):
                            continue
                    sample_hits.append(QuantityHit(val, m.group(0).strip(), g_start, g_end, "sample"))
                    consumed_spans.append((g_start, g_end))

        # 1. 多階梯／並列數量（如 1000 / 3000 / 5000 個、2000 或 3000 盒）
        chain_re = re.compile(
            rf"([\d,]+(?:\s*(?:或|/|／|還是|、)\s*[\d,]+)+)\s*({guarded_unit})",
            re.IGNORECASE,
        )
        for m in chain_re.finditer(clause):
            g_start, g_end = clause_offset + m.start(), clause_offset + m.end()
            if _overlaps(g_start, g_end, consumed_spans):
                continue
            nums = [int(n.replace(",", "")) for n in re.findall(r"[\d,]+", m.group(1))]
            for v in nums:
                bulk_hits.append(QuantityHit(v, m.group(0).strip(), g_start, g_end, "bulk"))
            consumed_spans.append((g_start, g_end))
            if len(nums) >= 3 or TIER_HINT_RE.search(clause):
                for v in nums:
                    if v not in quote_tiers:
                        quote_tiers.append(v)

        # 2. 單一阿拉伯數字＋單位
        for m in re.finditer(rf"([\d,]+)\s*({guarded_unit})", clause, re.IGNORECASE):
            g_start, g_end = clause_offset + m.start(), clause_offset + m.end()
            if _overlaps(g_start, g_end, consumed_spans):
                continue
            if PRICE_AFTER_RE.match(clause[m.end():]) or PACKING_BEFORE_RE.search(clause[:m.start()]):
                continue
            val = int(m.group(1).replace(",", ""))
            if val <= 0:
                continue
            bulk_hits.append(QuantityHit(val, m.group(0).strip(), g_start, g_end, "bulk"))
            consumed_spans.append((g_start, g_end))

        # 3. 中文數字＋單位
        for m in re.finditer(rf"([零一二兩三四五六七八九十百千萬]{{1,7}})\s*({guarded_unit})", clause):
            g_start, g_end = clause_offset + m.start(), clause_offset + m.end()
            if _overlaps(g_start, g_end, consumed_spans):
                continue
            if PRICE_AFTER_RE.match(clause[m.end():]) or PACKING_BEFORE_RE.search(clause[:m.start()]):
                continue
            val = cn_to_int(m.group(1))
            if val:
                bulk_hits.append(QuantityHit(val, m.group(0).strip(), g_start, g_end, "bulk"))
                consumed_spans.append((g_start, g_end))

        # 4. 英文品名後綴數量（例如 500 gift boxes）
        if noun_suffix_regex:
            for m in re.finditer(rf"\b([\d,]{{2,}})\s+{noun_suffix_regex}", clause, re.IGNORECASE):
                g_start, g_end = clause_offset + m.start(), clause_offset + m.end()
                if _overlaps(g_start, g_end, consumed_spans):
                    continue
                val = int(m.group(1).replace(",", ""))
                if val > 0:
                    bulk_hits.append(QuantityHit(val, m.group(0).strip(), g_start, g_end, "bulk"))
                    consumed_spans.append((g_start, g_end))

        # 同句含階梯語且多個獨立量詞（如「1000 個跟 3000 個分別報價」）
        clause_bulks = [h.value for h in bulk_hits if clause_offset <= h.start < clause_offset + len(clause)]
        if len(set(clause_bulks)) >= 2 and TIER_HINT_RE.search(clause):
            for v in clause_bulks:
                if v not in quote_tiers:
                    quote_tiers.append(v)

    return sample_hits, bulk_hits, sorted(quote_tiers)


def extract_quantities(
    text: str,
    unit_regex: str,
    noun_suffix_regex: str | None = None,
) -> list[tuple[int, str]]:
    """相容舊介面：抽取大貨／一般數量（不拆分打樣）。"""
    _, bulk_hits, _ = extract_sample_and_bulk_quantities(
        text, unit_regex, noun_suffix_regex=noun_suffix_regex, split_sample=False
    )
    seen, dedup = set(), []
    for h in bulk_hits:
        if (h.value, h.raw) not in seen:
            seen.add((h.value, h.raw))
            dedup.append((h.value, h.raw))
    return dedup


def extract_date_with_spans(text: str) -> tuple[str | None, str | None, list[tuple[str, str, int]]]:
    """回傳 (iso_date, original_text, conflict_items[(iso_or_raw, raw, offset)])。

    凡原文（跨多則訊息）出現 2 個以上不同完整日期，一律視為衝突，絕不靜默取第一筆。
    """
    full = list(re.finditer(r"(\d{4})\s*[年/-]\s*(\d{1,2})\s*[月/-]\s*(\d{1,2})\s*日?", text))
    if len(full) >= 2:
        items: list[tuple[str, str, int]] = []
        seen_vals: set[str] = set()
        for item in full:
            y, mo, d = int(item.group(1)), int(item.group(2)), int(item.group(3))
            norm = f"{y}-{mo:02d}-{d:02d}" if is_valid_date(y, mo, d) else item.group(0)
            if norm not in seen_vals:
                seen_vals.add(norm)
                items.append((norm, item.group(0), item.start()))
        if len(items) >= 2:
            return None, "；".join(r for _, r, _ in items), items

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


def extract_date(text: str) -> tuple[str | None, str | None, list[str]]:
    """相容舊介面：回傳 (iso_date, original_text, conflict_values)。"""
    iso, orig, conflicts = extract_date_with_spans(text)
    return iso, orig, [val for val, _, _ in conflicts]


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
    """移除否定句片段（以等長空白替換，保留原字元位移供多則訊息歸因）。"""
    cleaned = text
    for pat in patterns:
        cleaned = re.sub(pat, lambda m: " " * len(m.group(0)), cleaned, flags=re.IGNORECASE)
    return cleaned


def find_aliases_with_spans(
    text: str,
    aliases: dict[str, list[str]],
    guard_regex: str | None = None,
) -> list[tuple[str, str, int]]:
    """比對同義詞字典並回傳 [(正式值, 原文命中詞, 起始位移)]；若緊鄰 guard_regex 則視為未定跳過。"""
    hits: list[tuple[str, str, int]] = []
    for canon, words in aliases.items():
        for word in words:
            m = re.search(re.escape(word), text, re.IGNORECASE)
            if not m:
                continue
            if guard_regex and re.search(re.escape(word) + guard_regex, text, re.IGNORECASE):
                continue
            hits.append((canon, text[m.start():m.end()], m.start()))
            break
    return hits


def find_aliases(
    text: str,
    aliases: dict[str, list[str]],
    guard_regex: str | None = None,
) -> list[tuple[str, str]]:
    """相容舊介面：回傳 [(正式值, 原文命中詞)]。"""
    return [(canon, word) for canon, word, _ in find_aliases_with_spans(text, aliases, guard_regex)]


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
