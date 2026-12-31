"""設定檔驅動的離線規則解析器、多則碎句彙整、確定性複核、追問組句與匯出把關（v2.0）。
用途：依任意 ProfileSpec 解析單段文字或多則碎句對話（含附件留痕、打樣/大貨拆解、衝突訊息溯源與注入隔離）。
呼叫者：engine/llm_adapter.py、engine/store.py、engine/line_webhook.py、server.py、evals/run_eval.py。
修改點：若需調整欄位狀態命名、衝突判定或 CSV 欄位格式，請改 validate_result 與 build_export_csv。
"""
from __future__ import annotations

import csv
import io
import re
from typing import Any

from engine.extractors import (
    QuantityHit,
    detect_and_mask_injections_detailed,
    extract_budget,
    extract_date_with_spans,
    extract_dimension_sets,
    extract_location,
    extract_sample_and_bulk_quantities,
    find_aliases_with_spans,
    find_undecided_alias_pair,
    normalize_iso,
    strip_negated_patterns,
)
from engine.models import (
    Ambiguity,
    Conflict,
    DimensionsValue,
    FieldSpec,
    IntakeMessage,
    ParseResult,
    ProfileSpec,
    SystemSummary,
    UnparsedAttachment,
)

ATTACHMENT_REASONS = {
    "image": "收到圖片附件，系統不猜測圖片中尺寸或設計規格，請業務人工開啟檢視",
    "file": "收到檔案附件，未自動解析檔案內容，請業務人工檢視原檔",
    "sticker": "收到貼圖訊息，無結構化規格資訊",
    "audio": "收到語音訊息，未自動轉錄，請人工確認內容",
    "video": "收到影片訊息，未自動解析，請人工確認內容",
    "location": "收到位置分享附件，請確認是否為交貨地點",
}


class _SpanIndex:
    """將合併字串的字元位移反查回精確的來源 message_id。"""

    def __init__(self, entries: list[tuple[int, int, str]]) -> None:
        self._entries = entries

    def locate(self, offset: int) -> str | None:
        for start, end, msg_id in self._entries:
            if start <= offset < end:
                return msg_id
        return self._entries[-1][2] if self._entries else None


def _init_fields(profile: ProfileSpec) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for f in profile.fields:
        fields[f.key] = [] if f.kind in ("alias_multi", "keywords_multi") else None
        if f.mirror_key and f.mirror_key not in fields:
            fields[f.mirror_key] = None
    return fields


def _set_field_and_mirror(
    spec: FieldSpec,
    value: Any,
    evidence: str | None,
    fields: dict[str, Any],
    sysf: SystemSummary,
    msg_id: str | None = None,
) -> None:
    fields[spec.key] = value
    if spec.mirror_key:
        fields[spec.mirror_key] = value
    if evidence:
        sysf.evidence_by_field[spec.key] = evidence
        if spec.mirror_key:
            sysf.evidence_by_field[spec.mirror_key] = evidence
        if msg_id:
            src = {"message_id": msg_id, "value": str(value), "snippet": evidence}
            sysf.evidence_sources[spec.key] = [src]
            if spec.mirror_key:
                sysf.evidence_sources[spec.mirror_key] = [src]


def _build_conflict_provenance(
    items: list[tuple[str, str, int]],
    span_idx: _SpanIndex,
) -> tuple[list[str], list[dict[str, str]]]:
    msg_ids: list[str] = []
    sources: list[dict[str, str]] = []
    for val, snippet, offset in items:
        mid = span_idx.locate(offset) or ""
        if mid and mid not in msg_ids:
            msg_ids.append(mid)
        sources.append({"message_id": mid, "value": val, "snippet": snippet})
    return msg_ids, sources


def _apply_dimensions(
    text: str,
    profile: ProfileSpec,
    fields: dict[str, Any],
    extras: dict[str, Any],
    sysf: SystemSummary,
    span_idx: _SpanIndex,
) -> None:
    dim_specs = [f for f in profile.fields if f.kind == "dimensions"]
    if not dim_specs:
        return
    primary = next((f for f in dim_specs if f.dimension_role == "primary"), dim_specs[0])
    secondary = next((f for f in dim_specs if f.dimension_role == "secondary"), None)
    prim_rx = re.compile(primary.context_regex) if primary.context_regex else None
    sec_rx = re.compile(secondary.context_regex) if (secondary and secondary.context_regex) else None

    for dims, context, offset in extract_dimension_sets(text):
        has_prim = bool(prim_rx and prim_rx.search(context))
        has_sec = bool(sec_rx and sec_rx.search(context))
        if has_prim and not has_sec:
            target_key, target_label = primary.key, primary.label
        elif secondary and has_sec:
            target_key, target_label = secondary.key, secondary.label
        else:
            extras["dimensions_unclassified"] = dims.model_dump()
            sysf.ambiguous_fields.append(
                Ambiguity(
                    field="dimensions",
                    reason="無法判定尺寸歸屬，未自動寫入任何尺寸欄位",
                    evidence=dims.original_text or "",
                    message_id=span_idx.locate(offset),
                )
            )
            continue
        _assign_or_conflict_dim(target_key, target_label, dims, offset, fields, sysf, span_idx)


def _assign_or_conflict_dim(
    key: str,
    label: str,
    dims: DimensionsValue,
    offset: int,
    fields: dict[str, Any],
    sysf: SystemSummary,
    span_idx: _SpanIndex,
) -> None:
    prior = [c for c in sysf.conflicts if c.field == key]
    existing = fields.get(key)
    mid = span_idx.locate(offset) or ""
    raw = dims.original_text or ""
    if existing is None and not prior:
        fields[key] = dims.model_dump()
        sysf.evidence_by_field[key] = raw
        if mid:
            sysf.evidence_sources[key] = [{"message_id": mid, "value": raw, "snippet": raw}]
        return

    if prior:
        values = prior[0].values + [raw]
        msg_ids = list(prior[0].message_ids)
        if mid and mid not in msg_ids:
            msg_ids.append(mid)
        sources = list(prior[0].sources) + [{"message_id": mid, "value": raw, "snippet": raw}]
    else:
        first_raw = existing.get("original_text", "")
        first_src = (sysf.evidence_sources.get(key) or [{"message_id": "", "value": first_raw, "snippet": first_raw}])[0]
        values = [first_raw, raw]
        msg_ids = list(dict.fromkeys(m for m in (first_src.get("message_id", ""), mid) if m))
        sources = [first_src, {"message_id": mid, "value": raw, "snippet": raw}]

    sysf.conflicts = [c for c in sysf.conflicts if c.field != key]
    sysf.conflicts.append(
        Conflict(
            field=key,
            label=label,
            values=values,
            evidence="；".join(values),
            message_ids=msg_ids,
            sources=sources,
        )
    )
    fields[key] = None
    sysf.evidence_by_field.pop(key, None)


def _apply_quantity_hits(
    spec: FieldSpec,
    hits: list[QuantityHit],
    fields: dict[str, Any],
    sysf: SystemSummary,
    span_idx: _SpanIndex,
) -> None:
    if not hits:
        return
    uniq_vals: list[int] = []
    rep_by_val: dict[int, QuantityHit] = {}
    for h in hits:
        if h.value not in rep_by_val:
            uniq_vals.append(h.value)
            rep_by_val[h.value] = h

    if len(uniq_vals) == 1:
        first = rep_by_val[uniq_vals[0]]
        _set_field_and_mirror(spec, first.value, first.raw, fields, sysf, span_idx.locate(first.start))
        return

    ordered_vals = sorted(uniq_vals)
    prov_items = [(str(v), rep_by_val[v].raw, rep_by_val[v].start) for v in ordered_vals]
    msg_ids, sources = _build_conflict_provenance(prov_items, span_idx)
    sysf.conflicts.append(
        Conflict(
            field=spec.key,
            label=spec.label,
            values=[str(v) for v in ordered_vals],
            evidence="；".join(h.raw for h in hits),
            message_ids=msg_ids,
            sources=sources,
        )
    )
    fields[spec.key] = None
    if spec.mirror_key:
        fields[spec.mirror_key] = None


def _extract_single_field(
    text: str,
    spec: FieldSpec,
    fields: dict[str, Any],
    extras: dict[str, Any],
    sysf: SystemSummary,
    span_idx: _SpanIndex,
    sample_hits_cache: list[QuantityHit],
) -> None:
    ev = sysf.evidence_by_field
    if spec.kind == "alias_single":
        cleaned = strip_negated_patterns(text, spec.negated_patterns)
        hits = find_aliases_with_spans(cleaned, spec.aliases, spec.guard_regex)
        if len(hits) == 1:
            canon, word, offset = hits[0]
            _set_field_and_mirror(spec, canon, word, fields, sysf, span_idx.locate(offset))
        elif len(hits) > 1:
            msg_ids, sources = _build_conflict_provenance([(c, w, off) for c, w, off in hits], span_idx)
            sysf.conflicts.append(
                Conflict(
                    field=spec.key,
                    label=spec.label,
                    values=[c for c, _, _ in hits],
                    evidence="；".join(w for _, w, _ in hits),
                    message_ids=msg_ids,
                    sources=sources,
                )
            )
    elif spec.kind == "alias_multi":
        hits = find_aliases_with_spans(text, spec.aliases, spec.guard_regex)
        dropped, pair_ev = find_undecided_alias_pair(text, spec.aliases, spec.undecided_regex)
        if dropped:
            hits = [(c, w, off) for c, w, off in hits if c not in dropped]
            sysf.ambiguous_fields.append(
                Ambiguity(field=spec.key, reason=f"{spec.label}選項未決（或），不代選", evidence=pair_ev or "")
            )
        fields[spec.key] = list(dict.fromkeys(c for c, _, _ in hits))
        if fields[spec.key]:
            ev[spec.key] = "、".join(w for _, w, _ in hits)
            sysf.evidence_sources[spec.key] = [
                {"message_id": span_idx.locate(off) or "", "value": c, "snippet": w}
                for c, w, off in hits
            ]
    elif spec.kind == "quantity" and spec.unit_regex:
        sample_hits, bulk_hits, quote_tiers = extract_sample_and_bulk_quantities(
            text,
            spec.unit_regex,
            noun_suffix_regex=spec.noun_suffix_regex,
            split_sample=spec.split_sample_qty,
        )
        if spec.split_sample_qty:
            sample_hits_cache.extend(sample_hits)
        if quote_tiers:
            extras["quote_tiers"] = quote_tiers
        _apply_quantity_hits(spec, bulk_hits, fields, sysf, span_idx)
    elif spec.kind == "sample_quantity":
        if sample_hits_cache:
            hits = sample_hits_cache
        elif spec.unit_regex:
            hits, _, _ = extract_sample_and_bulk_quantities(text, spec.unit_regex, split_sample=True)
        else:
            hits = []
        _apply_quantity_hits(spec, hits, fields, sysf, span_idx)
    elif spec.kind == "number_range" and spec.pattern:
        m = re.search(spec.pattern, text, re.IGNORECASE)
        if m:
            num = int(m.group(1))
            lo = spec.min_value if spec.min_value is not None else num
            hi = spec.max_value if spec.max_value is not None else num
            if lo <= num <= hi:
                _set_field_and_mirror(spec, num, m.group(0), fields, sysf, span_idx.locate(m.start()))
    elif spec.kind == "date":
        iso, original, conflict_items = extract_date_with_spans(text)
        if spec.original_field and original:
            extras[spec.original_field] = original
        if conflict_items:
            msg_ids, sources = _build_conflict_provenance(conflict_items, span_idx)
            sysf.conflicts.append(
                Conflict(
                    field=spec.key,
                    label=spec.label,
                    values=[v for v, _, _ in conflict_items],
                    evidence=original or "",
                    message_ids=msg_ids,
                    sources=sources,
                )
            )
        elif iso:
            fields[spec.key] = iso
            ev[spec.key] = original or iso
        elif original:
            sysf.ambiguous_fields.append(
                Ambiguity(field=spec.key, reason="日期不完整或不存在，僅保留原文，不自動產生日期", evidence=original)
            )
    elif spec.kind == "location":
        loc, loc_ev = extract_location(text, spec.prefix_regex)
        if loc:
            fields[spec.key] = loc
            ev[spec.key] = loc_ev or loc
    elif spec.kind == "budget":
        val, b_ev = extract_budget(text)
        if val:
            fields[spec.key] = val
            ev[spec.key] = b_ev or val
    elif spec.kind == "keywords_multi":
        found = [kw for kw in spec.keywords if kw in text]
        fields[spec.key] = found
        if found:
            ev[spec.key] = "、".join(found)
    elif spec.kind == "regex_flag" and spec.pattern:
        m = re.search(spec.pattern, text, re.IGNORECASE)
        if m:
            _set_field_and_mirror(spec, spec.flag_value or "是", m.group(0).strip(), fields, sysf, span_idx.locate(m.start()))


def rules_parse_messages(messages: list[IntakeMessage], profile: ProfileSpec) -> ParseResult:
    """多則碎句與附件離線規則解析——保留每則訊息 ID 歸因與非文字附件留痕。"""
    normalized_msgs: list[IntakeMessage] = []
    for idx, msg in enumerate(messages, start=1):
        mid = msg.id or f"msg-{idx}"
        normalized_msgs.append(msg.model_copy(update={"id": mid}))

    sysf = SystemSummary()
    sanitized_chunks: list[str] = []
    raw_chunks: list[str] = []
    span_entries: list[tuple[int, int, str]] = []
    cursor = 0

    for msg in normalized_msgs:
        if msg.msg_type != "text":
            sysf.unparsed_attachments.append(
                UnparsedAttachment(
                    message_id=msg.id,
                    msg_type=msg.msg_type,
                    reason=ATTACHMENT_REASONS.get(msg.msg_type, "非文字附件未自動解析，需人工檢視"),
                    ts=msg.ts,
                    meta=dict(msg.attachment_meta),
                )
            )
            continue
        raw_text = msg.text or ""
        raw_chunks.append(raw_text)
        sanitized, alerts, signals = detect_and_mask_injections_detailed(
            raw_text, profile.injection_patterns, message_id=msg.id
        )
        sysf.injection_alerts.extend(alerts)
        sysf.injection_signals.extend(signals)
        start = cursor
        sanitized_chunks.append(sanitized)
        cursor += len(sanitized)
        span_entries.append((start, cursor, msg.id))
        cursor += 1  # newline separator

    combined_sanitized = "\n".join(sanitized_chunks)
    combined_raw = "\n".join(raw_chunks)
    span_idx = _SpanIndex(span_entries)

    fields = _init_fields(profile)
    extras: dict[str, Any] = {}
    sample_hits_cache: list[QuantityHit] = []

    _apply_dimensions(combined_sanitized, profile, fields, extras, sysf, span_idx)
    # 確保 quantity 先於 sample_quantity 執行，讓同一輪抽樣結果共用
    ordered_specs = sorted(
        (s for s in profile.fields if s.kind != "dimensions"),
        key=lambda s: 1 if s.kind == "sample_quantity" else 0,
    )
    for spec in ordered_specs:
        _extract_single_field(combined_sanitized, spec, fields, extras, sysf, span_idx, sample_hits_cache)

    # 若明確抓到打樣數量，自動同步 proofing_needed（若 Profile 有此欄位）
    if fields.get("sample_qty") and "proofing_needed" in fields and not fields.get("proofing_needed"):
        fields["proofing_needed"] = "是"
        if "sample_qty" in sysf.evidence_by_field:
            sysf.evidence_by_field["proofing_needed"] = sysf.evidence_by_field["sample_qty"]

    for marker in profile.ambiguity_markers:
        if marker in combined_sanitized:
            sysf.ambiguous_fields.append(
                Ambiguity(field="general", reason=f"內文含約略語「{marker}」，請人工覆核精確數值", evidence=marker)
            )
            break

    result = ParseResult(
        profile_id=profile.id,
        profile_name=profile.name,
        raw_request=combined_raw,
        messages=normalized_msgs,
        fields=fields,
        extras=extras,
        system=sysf,
        parser_mode="offline_rules",
    )
    return validate_result(result, profile)


def rules_parse(text: str, profile: ProfileSpec) -> ParseResult:
    """相容舊介面：單段文字離線設定檔驅動規則解析——無須任何外部金鑰與網路。"""
    return rules_parse_messages([IntakeMessage(id="msg-1", text=text, msg_type="text")], profile)


def _sync_mirror_fields(result: ParseResult, profile: ProfileSpec, confirmed: set[str]) -> set[str]:
    """同步 mirror_key（如 quantity ↔ bulk_qty），避免只修其中一邊造成不一致。"""
    expanded = set(confirmed)
    for spec in profile.fields:
        if not spec.mirror_key:
            continue
        mk = spec.mirror_key
        if mk in expanded and spec.key not in expanded:
            expanded.add(spec.key)
            if result.fields.get(mk) is not None:
                result.fields[spec.key] = result.fields[mk]
        elif spec.key in expanded:
            expanded.add(mk)
            result.fields[mk] = result.fields.get(spec.key)
        elif result.fields.get(spec.key) is not None and result.fields.get(mk) is None:
            result.fields[mk] = result.fields[spec.key]
        elif result.fields.get(mk) is not None and result.fields.get(spec.key) is None:
            result.fields[spec.key] = result.fields[mk]
    return expanded


def validate_result(
    result: ParseResult,
    profile: ProfileSpec,
    confirmed_fields: set[str] | None = None,
) -> ParseResult:
    """確定性複核層：驗證日期格式、計算完整度、逐欄狀態、風險提示與追問句。"""
    confirmed = _sync_mirror_fields(result, profile, confirmed_fields or set())
    sysf = result.system

    for fkey in confirmed:
        sysf.conflicts = [c for c in sysf.conflicts if c.field != fkey]
        sysf.ambiguous_fields = [a for a in sysf.ambiguous_fields if a.field != fkey]
        sysf.evidence_by_field.pop(fkey, None)

    for spec in profile.fields:
        if spec.kind == "date" and result.fields.get(spec.key):
            raw_val = str(result.fields[spec.key])
            if not normalize_iso(raw_val):
                result.fields[spec.key] = None
                sysf.ambiguous_fields.append(
                    Ambiguity(field=spec.key, reason="非合法 YYYY-MM-DD 格式，已清空", evidence=raw_val)
                )

    conflict_keys = {c.field for c in sysf.conflicts}
    ambig_keys = {a.field for a in sysf.ambiguous_fields}
    dim_unclassified = "dimensions" in ambig_keys

    missing: list[str] = []
    required_count, filled_count = 0, 0
    for spec in profile.fields:
        val = result.fields.get(spec.key)
        is_empty = val in (None, "", [])
        if spec.required:
            required_count += 1
            if is_empty:
                missing.append(spec.label)
            else:
                filled_count += 1
        if spec.key in confirmed:
            status = "已確認"
        elif spec.key in conflict_keys:
            status = "衝突"
        elif spec.key in ambig_keys or (spec.kind == "dimensions" and dim_unclassified and is_empty):
            status = "不確定"
        else:
            status = "缺漏" if is_empty else "已抽取"
        sysf.status_by_field[spec.key] = status
        if spec.mirror_key:
            sysf.status_by_field[spec.mirror_key] = status

    sysf.missing_fields = missing
    sysf.data_completeness = f"{filled_count}/{required_count}"
    sysf.risk_notes = _compute_risk_notes(result, profile)
    sysf.manual_review_required = True
    result.followup_message = build_followup_message(result, profile)
    return result


def _compute_risk_notes(result: ParseResult, profile: ProfileSpec) -> list[str]:
    notes: list[str] = []
    sig_count = max(len(result.system.injection_signals), len(result.system.injection_alerts))
    if sig_count:
        notes.append(f"偵測到 {sig_count} 處疑似提示注入，已隔離指令並維持所有防呆底線")

    if result.system.unparsed_attachments:
        types = "、".join(dict.fromkeys(a.msg_type for a in result.system.unparsed_attachments))
        notes.append(
            f"收到 {len(result.system.unparsed_attachments)} 則非文字附件（{types}），"
            "系統不猜測圖片／檔案內容，請業務人工開啟原檔核對"
        )

    if result.extras.get("quote_tiers"):
        tiers_str = " / ".join(str(v) for v in result.extras["quote_tiers"])
        notes.append(f"客戶詢問多階梯數量報價（{tiers_str}），最終下單數量仍須人工確認後鎖定")

    dim_specs = [f for f in profile.fields if f.kind == "dimensions"]
    primary = next((f for f in dim_specs if f.dimension_role == "primary"), None)
    secondary = next((f for f in dim_specs if f.dimension_role == "secondary"), None)
    if primary and secondary and result.fields.get(primary.key) and not result.fields.get(secondary.key):
        if secondary.missing_when_primary_risk:
            notes.append(secondary.missing_when_primary_risk)
    if result.extras.get("dimensions_unclassified"):
        notes.append("有一組尺寸無法判定歸屬，已保留於未歸類暫存區，未自動填入正式欄位")

    for spec in profile.fields:
        val = result.fields.get(spec.key)
        if val and spec.supported_values and val not in spec.supported_values and spec.unsupported_risk_template:
            notes.append(spec.unsupported_risk_template.format(value=val))
    return notes


def build_followup_message(result: ParseResult, profile: ProfileSpec) -> str:
    """依缺漏與衝突自動組合可直接複製給客戶的禮貌追問訊息。"""
    cfg = profile.followup
    missing = result.system.missing_fields
    conflicts = result.system.conflicts
    if not missing and not conflicts:
        return cfg.all_complete

    parts: list[str] = []
    if missing:
        listed = "、".join(missing[: cfg.max_items])
        if len(missing) > cfg.max_items:
            listed += f" 等共 {len(missing)} 項"
        parts.append(f"{cfg.prefix}{listed}。")
    if conflicts:
        c_desc = "；".join(f"{c.label}（{' 或 '.join(c.values)}）" for c in conflicts)
        parts.append(f"{cfg.conflict_prefix}{c_desc}。")
    if result.system.unparsed_attachments:
        parts.append("另外您傳送的圖片／檔案我們已收到，將由專員人工檢視後一併確認。")
    for tip_rule in cfg.conditional_tips:
        if any(item in missing for item in tip_rule.when_missing_any):
            parts.append(tip_rule.tip)
    return "\n".join(parts)


def build_export_payload(result: ParseResult, confirmed: bool) -> dict[str, Any]:
    """硬防線：未經人工確認禁止匯出正式 JSON，確認後僅在匯出副本翻轉旗標。"""
    if not confirmed:
        raise PermissionError("尚未完成人工確認，禁止匯出正式資料")
    system_copy = result.system.model_dump()
    system_copy["manual_review_required"] = False
    return {
        "profile_id": result.profile_id,
        "profile_name": result.profile_name,
        "raw_request": result.raw_request,
        "fields": result.fields,
        "extras": result.extras,
        "followup_message": result.followup_message,
        "_system": system_copy,
        "_meta": {
            "tool": "Intake Guard",
            "version": "2.0.0",
            "confirmed": True,
            "parser_mode": result.parser_mode,
            "model_name": result.model_name,
            "note": "人工確認後之結構化需求整理，非正式報價或自動下單憑證",
        },
    }


def _format_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        return "、".join(str(x) for x in val)
    if isinstance(val, dict):
        parts = [f"{k}={v}" for k, v in val.items() if v is not None]
        return " | ".join(parts)
    return str(val)


def build_export_csv(result: ParseResult, profile: ProfileSpec, confirmed: bool) -> str:
    """硬防線：未經人工確認禁止匯出 CSV；輸出為適合表單匯入的逐欄結構。"""
    if not confirmed:
        raise PermissionError("尚未完成人工確認，禁止匯出正式資料")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["欄位代碼", "欄位名稱", "是否必填", "狀態", "確認後數值", "原文依據"])
    for spec in profile.fields:
        writer.writerow([
            spec.key,
            spec.label,
            "是" if spec.required else "否",
            result.system.status_by_field.get(spec.key, ""),
            _format_cell(result.fields.get(spec.key)),
            result.system.evidence_by_field.get(spec.key, ""),
        ])
    return "\ufeff" + buf.getvalue()
