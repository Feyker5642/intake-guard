"""設定檔驅動的離線規則解析器、確定性複核、追問組句與匯出把關。
用途：依任意 ProfileSpec 解析原始文字，執行防腦補驗證，並在人工確認後匯出 JSON / CSV。
呼叫者：engine/llm_adapter.py、server.py、tests/*。
修改點：若需調整欄位狀態命名或 CSV 欄位格式，請改 validate_result 與 build_export_csv。
"""
from __future__ import annotations

import csv
import io
import re
from typing import Any

from engine.extractors import (
    detect_and_mask_injections,
    extract_budget,
    extract_date,
    extract_dimension_sets,
    extract_location,
    extract_quantities,
    find_aliases,
    find_undecided_alias_pair,
    normalize_iso,
    strip_negated_patterns,
)
from engine.models import (
    Ambiguity,
    Conflict,
    DimensionsValue,
    FieldSpec,
    ParseResult,
    ProfileSpec,
    SystemSummary,
)


def _init_fields(profile: ProfileSpec) -> dict[str, Any]:
    return {
        f.key: ([] if f.kind in ("alias_multi", "keywords_multi") else None)
        for f in profile.fields
    }


def _apply_dimensions(
    text: str,
    profile: ProfileSpec,
    fields: dict[str, Any],
    extras: dict[str, Any],
    sysf: SystemSummary,
) -> None:
    dim_specs = [f for f in profile.fields if f.kind == "dimensions"]
    if not dim_specs:
        return
    primary = next((f for f in dim_specs if f.dimension_role == "primary"), dim_specs[0])
    secondary = next((f for f in dim_specs if f.dimension_role == "secondary"), None)
    prim_rx = re.compile(primary.context_regex) if primary.context_regex else None
    sec_rx = re.compile(secondary.context_regex) if (secondary and secondary.context_regex) else None

    for dims, context in extract_dimension_sets(text):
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
                )
            )
            continue
        _assign_or_conflict_dim(target_key, target_label, dims, fields, sysf)


def _assign_or_conflict_dim(
    key: str,
    label: str,
    dims: DimensionsValue,
    fields: dict[str, Any],
    sysf: SystemSummary,
) -> None:
    prior = [c for c in sysf.conflicts if c.field == key]
    existing = fields.get(key)
    if existing is None and not prior:
        fields[key] = dims.model_dump()
        sysf.evidence_by_field[key] = dims.original_text or ""
        return
    prev_vals = prior[0].values if prior else [existing.get("original_text", "")]
    values = prev_vals + [dims.original_text or ""]
    sysf.conflicts = [c for c in sysf.conflicts if c.field != key]
    sysf.conflicts.append(Conflict(field=key, label=label, values=values, evidence="；".join(values)))
    fields[key] = None
    sysf.evidence_by_field.pop(key, None)


def _extract_single_field(
    text: str,
    spec: FieldSpec,
    fields: dict[str, Any],
    extras: dict[str, Any],
    sysf: SystemSummary,
) -> None:
    ev = sysf.evidence_by_field
    if spec.kind == "alias_single":
        cleaned = strip_negated_patterns(text, spec.negated_patterns)
        hits = find_aliases(cleaned, spec.aliases, spec.guard_regex)
        if len(hits) == 1:
            fields[spec.key] = hits[0][0]
            ev[spec.key] = hits[0][1]
        elif len(hits) > 1:
            sysf.conflicts.append(
                Conflict(
                    field=spec.key,
                    label=spec.label,
                    values=[c for c, _ in hits],
                    evidence="；".join(w for _, w in hits),
                )
            )
    elif spec.kind == "alias_multi":
        hits = find_aliases(text, spec.aliases, spec.guard_regex)
        dropped, pair_ev = find_undecided_alias_pair(text, spec.aliases, spec.undecided_regex)
        if dropped:
            hits = [(c, w) for c, w in hits if c not in dropped]
            sysf.ambiguous_fields.append(
                Ambiguity(field=spec.key, reason=f"{spec.label}選項未決（或），不代選", evidence=pair_ev or "")
            )
        fields[spec.key] = list(dict.fromkeys(c for c, _ in hits))
        if fields[spec.key]:
            ev[spec.key] = "、".join(w for _, w in hits)
    elif spec.kind == "quantity" and spec.unit_regex:
        qs = extract_quantities(text, spec.unit_regex, spec.noun_suffix_regex)
        uniq = sorted({q for q, _ in qs})
        if len(uniq) == 1:
            fields[spec.key] = uniq[0]
            ev[spec.key] = qs[0][1]
        elif len(uniq) > 1:
            sysf.conflicts.append(
                Conflict(
                    field=spec.key,
                    label=spec.label,
                    values=[str(q) for q in uniq],
                    evidence="；".join(t for _, t in qs),
                )
            )
    elif spec.kind == "number_range" and spec.pattern:
        m = re.search(spec.pattern, text, re.IGNORECASE)
        if m:
            num = int(m.group(1))
            lo = spec.min_value if spec.min_value is not None else num
            hi = spec.max_value if spec.max_value is not None else num
            if lo <= num <= hi:
                fields[spec.key] = num
                ev[spec.key] = m.group(0)
    elif spec.kind == "date":
        iso, original, conflict_vals = extract_date(text)
        if spec.original_field and original:
            extras[spec.original_field] = original
        if conflict_vals:
            sysf.conflicts.append(
                Conflict(field=spec.key, label=spec.label, values=conflict_vals, evidence=original or "")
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
            fields[spec.key] = spec.flag_value or "是"
            ev[spec.key] = m.group(0).strip()


def rules_parse(text: str, profile: ProfileSpec) -> ParseResult:
    """離線設定檔驅動規則解析——無須任何外部金鑰與網路。"""
    sanitized, alerts = detect_and_mask_injections(text, profile.injection_patterns)
    fields = _init_fields(profile)
    extras: dict[str, Any] = {}
    sysf = SystemSummary(injection_alerts=alerts)

    _apply_dimensions(sanitized, profile, fields, extras, sysf)
    for spec in profile.fields:
        if spec.kind != "dimensions":
            _extract_single_field(sanitized, spec, fields, extras, sysf)

    for marker in profile.ambiguity_markers:
        if marker in sanitized:
            sysf.ambiguous_fields.append(
                Ambiguity(field="general", reason=f"內文含約略語「{marker}」，請人工覆核精確數值", evidence=marker)
            )
            break

    result = ParseResult(
        profile_id=profile.id,
        profile_name=profile.name,
        raw_request=text,
        fields=fields,
        extras=extras,
        system=sysf,
        parser_mode="offline_rules",
    )
    return validate_result(result, profile)


def validate_result(
    result: ParseResult,
    profile: ProfileSpec,
    confirmed_fields: set[str] | None = None,
) -> ParseResult:
    """確定性複核層：驗證日期格式、計算完整度、逐欄狀態、風險提示與追問句。"""
    confirmed = confirmed_fields or set()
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
            sysf.status_by_field[spec.key] = "已確認"
        elif spec.key in conflict_keys:
            sysf.status_by_field[spec.key] = "衝突"
        elif spec.key in ambig_keys or (spec.kind == "dimensions" and dim_unclassified and is_empty):
            sysf.status_by_field[spec.key] = "不確定"
        else:
            sysf.status_by_field[spec.key] = "缺漏" if is_empty else "已抽取"

    sysf.missing_fields = missing
    sysf.data_completeness = f"{filled_count}/{required_count}"
    sysf.risk_notes = _compute_risk_notes(result, profile)
    sysf.manual_review_required = True
    result.followup_message = build_followup_message(result, profile)
    return result


def _compute_risk_notes(result: ParseResult, profile: ProfileSpec) -> list[str]:
    notes: list[str] = []
    if result.system.injection_alerts:
        notes.append(f"偵測到 {len(result.system.injection_alerts)} 處疑似提示注入，已隔離指令並維持所有防呆底線")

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
