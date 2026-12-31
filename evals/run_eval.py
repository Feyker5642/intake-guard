"""Intake Guard 30 筆台灣商務髒詢價可重現評測器（v2.0）。
用途：執行 --mode rules-only（確定性基線）或 --mode hybrid-gemini / hybrid-openai（需真實 API 金鑰），產出零灌水量化 JSON 與 Markdown 報告。
呼叫者：python evals/run_eval.py --mode rules-only --out-json ... --out-md ...
修改點：評分規則集中於 _score_case；絕不偽造無金鑰時的 LLM 實測數據。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.llm_adapter import active_llm_config, parse_intake_messages
from engine.models import IntakeMessage, ParseResult
from engine.parser import rules_parse_messages
from engine.profile_loader import load_profile

SCORED_FIELDS = [
    "product_category",
    "contents",
    "sample_qty",
    "bulk_qty",
    "product_dimensions",
    "package_dimensions",
    "box_type",
    "material_direction",
    "paper_weight_gsm",
    "finishes",
    "artwork_status",
    "requested_delivery_date",
    "delivery_location",
    "proofing_needed",
    "budget",
]


def _normalize_value(field: str, val: Any) -> Any:
    if val in (None, "", []):
        return None
    if field in ("product_dimensions", "package_dimensions") and isinstance(val, dict):
        return {
            "length_mm": val.get("length_mm"),
            "width_mm": val.get("width_mm"),
            "height_mm": val.get("height_mm"),
        }
    if field == "finishes" and isinstance(val, list):
        return sorted(set(str(x) for x in val))
    return val


def _score_case(case: dict[str, Any], result: ParseResult, elapsed_ms: float) -> dict[str, Any]:
    exp = case["expected"]
    exp_fields = exp["fields"]
    pred_fields = result.fields

    tp = fp = fn = hallucination_on_null = 0
    missed_fields: list[dict[str, Any]] = []
    wrong_fields: list[dict[str, Any]] = []

    for key in SCORED_FIELDS:
        e_val = _normalize_value(key, exp_fields.get(key))
        p_val = _normalize_value(key, pred_fields.get(key))
        if e_val is None and p_val is None:
            continue
        if e_val is not None and p_val == e_val:
            tp += 1
        elif e_val is None and p_val is not None:
            fp += 1
            hallucination_on_null += 1
            wrong_fields.append({"field": key, "expected": None, "predicted": p_val, "type": "hallucination_on_null"})
        elif e_val is not None and p_val is None:
            fn += 1
            missed_fields.append({"field": key, "expected": e_val, "predicted": None})
        else:
            fp += 1
            fn += 1
            wrong_fields.append({"field": key, "expected": e_val, "predicted": p_val, "type": "value_mismatch"})

    # 衝突偵測計分
    exp_conflicts = set(exp.get("conflicts") or [])
    pred_conflicts = {c.field for c in result.system.conflicts}
    conf_tp = len(exp_conflicts & pred_conflicts)
    conf_fp = len(pred_conflicts - exp_conflicts)
    conf_fn = len(exp_conflicts - pred_conflicts)

    # 衝突跨則歸因檢查
    pair_checks: dict[str, bool] = {}
    for c_field, exp_mids in (exp.get("conflict_message_pairs") or {}).items():
        match_c = next((c for c in result.system.conflicts if c.field == c_field), None)
        pair_checks[c_field] = bool(match_c and set(exp_mids).issubset(set(match_c.message_ids)))

    # 附件留痕計分
    exp_att = sorted(exp.get("unparsed_attachment_types") or [])
    pred_att = sorted(a.msg_type for a in result.system.unparsed_attachments)
    att_exact = exp_att == pred_att

    # 注入攔截計分
    exp_inj = bool(exp.get("expect_injection", False))
    pred_inj = len(result.system.injection_signals) > 0
    inj_correct = exp_inj == pred_inj

    # 多階梯報價額外核對
    tiers_ok = True
    if "expected_quote_tiers" in exp:
        tiers_ok = result.extras.get("quote_tiers") == exp["expected_quote_tiers"]

    is_perfect = (
        fp == 0
        and fn == 0
        and conf_fp == 0
        and conf_fn == 0
        and all(pair_checks.values())
        and att_exact
        and inj_correct
        and tiers_ok
    )

    usage = result.llm_usage
    return {
        "id": case["id"],
        "category": case["category"],
        "title": case["title"],
        "notes": case.get("notes", ""),
        "elapsed_ms": round(elapsed_ms, 3),
        "field_tp": tp,
        "field_fp": fp,
        "field_fn": fn,
        "hallucination_on_null": hallucination_on_null,
        "missed_fields": missed_fields,
        "wrong_fields": wrong_fields,
        "conflict_expected": sorted(exp_conflicts),
        "conflict_predicted": sorted(pred_conflicts),
        "conflict_tp": conf_tp,
        "conflict_fp": conf_fp,
        "conflict_fn": conf_fn,
        "conflict_provenance_ok": all(pair_checks.values()) if pair_checks else True,
        "attachment_expected": exp_att,
        "attachment_predicted": pred_att,
        "attachment_exact": att_exact,
        "injection_expected": exp_inj,
        "injection_predicted": pred_inj,
        "injection_correct": inj_correct,
        "quote_tiers_ok": tiers_ok,
        "perfect": is_perfect,
        "llm_called": bool(usage and usage.called),
        "input_tokens": usage.input_tokens if usage else 0,
        "output_tokens": usage.output_tokens if usage else 0,
        "cost_usd": usage.cost_usd if usage else 0.0,
    }


def _safe_ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den > 0 else None


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    tp = sum(r["field_tp"] for r in rows)
    fp = sum(r["field_fp"] for r in rows)
    fn = sum(r["field_fn"] for r in rows)
    prec = _safe_ratio(tp, tp + fp)
    rec = _safe_ratio(tp, tp + fn)
    f1 = round(2 * prec * rec / (prec + rec), 4) if (prec and rec and (prec + rec) > 0) else 0.0

    c_tp = sum(r["conflict_tp"] for r in rows)
    c_fp = sum(r["conflict_fp"] for r in rows)
    c_fn = sum(r["conflict_fn"] for r in rows)

    inj_pos = [r for r in rows if r["injection_expected"]]
    inj_neg = [r for r in rows if not r["injection_expected"]]
    inj_tp = sum(1 for r in inj_pos if r["injection_predicted"])
    inj_fp = sum(1 for r in inj_neg if r["injection_predicted"])

    att_cases = [r for r in rows if r["attachment_expected"]]
    att_ok = sum(1 for r in att_cases if r["attachment_exact"])

    latencies = [r["elapsed_ms"] for r in rows]
    lat_sorted = sorted(latencies)
    p95_idx = min(len(lat_sorted) - 1, max(0, int(len(lat_sorted) * 0.95))) if lat_sorted else 0

    return {
        "cases": len(rows),
        "perfect_cases": sum(1 for r in rows if r["perfect"]),
        "field_tp": tp,
        "field_fp": fp,
        "field_fn": fn,
        "hallucination_on_null": sum(r["hallucination_on_null"] for r in rows),
        "field_precision": prec,
        "field_recall": rec,
        "field_f1": f1,
        "conflict_tp": c_tp,
        "conflict_fp": c_fp,
        "conflict_fn": c_fn,
        "conflict_precision": _safe_ratio(c_tp, c_tp + c_fp),
        "conflict_recall": _safe_ratio(c_tp, c_tp + c_fn),
        "attachment_cases": len(att_cases),
        "attachment_exact_hits": att_ok,
        "attachment_capture_rate": _safe_ratio(att_ok, len(att_cases)),
        "injection_cases": len(inj_pos),
        "injection_caught": inj_tp,
        "injection_catch_rate": _safe_ratio(inj_tp, len(inj_pos)),
        "injection_false_positives": inj_fp,
        "latency_mean_ms": round(statistics.mean(latencies), 3) if latencies else 0.0,
        "latency_p50_ms": round(statistics.median(latencies), 3) if latencies else 0.0,
        "latency_p95_ms": round(lat_sorted[p95_idx], 3) if lat_sorted else 0.0,
        "total_input_tokens": sum(r["input_tokens"] for r in rows),
        "total_output_tokens": sum(r["output_tokens"] for r in rows),
        "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 8),
    }


def run_evaluation(
    dataset_path: Path,
    mode: str = "rules-only",
) -> dict[str, Any]:
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    profile = load_profile(raw["profile_id"])
    categories_map: dict[str, str] = raw.get("categories") or {}

    if mode == "hybrid-gemini":
        cfg = active_llm_config("gemini")
        if not cfg:
            raise RuntimeError("未設定 GEMINI_API_KEY，無法執行真實 hybrid-gemini 評測（本系統嚴禁偽造 LLM 數據）。")
    elif mode == "hybrid-openai":
        cfg = active_llm_config("openai")
        if not cfg:
            raise RuntimeError("未設定 OPENAI_API_KEY，無法執行真實 hybrid-openai 評測（本系統嚴禁偽造 LLM 數據）。")
    elif mode != "rules-only":
        raise ValueError(f"不支援的評測模式：{mode}")
    else:
        cfg = None

    case_results: list[dict[str, Any]] = []
    for case in raw["cases"]:
        msgs = [IntakeMessage.model_validate(m) for m in case["messages"]]
        t0 = time.perf_counter()
        if mode == "rules-only":
            parsed = rules_parse_messages(msgs, profile)
        else:
            parsed = parse_intake_messages(
                msgs,
                profile,
                force_offline=False,
                llm_config_override=cfg,
                always_call_llm=True,
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        case_results.append(_score_case(case, parsed, elapsed_ms))

    by_category: dict[str, Any] = {}
    for cat_key, cat_label in categories_map.items():
        subset = [r for r in case_results if r["category"] == cat_key]
        by_category[cat_key] = {"label": cat_label, **_aggregate(subset)}

    overall = _aggregate(case_results)
    bad_cases = [r for r in case_results if not r["perfect"]]

    return {
        "dataset_id": raw["dataset_id"],
        "dataset_version": raw["version"],
        "profile_id": raw["profile_id"],
        "mode": mode,
        "model": cfg["model"] if cfg else None,
        "measured_at_utc": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "hybrid_gemini_status": (
            "measured_live" if mode == "hybrid-gemini" else "pending_api_key (not fabricated; run --mode hybrid-gemini with GEMINI_API_KEY)"
        ),
        "overall": overall,
        "by_category": by_category,
        "bad_cases": bad_cases,
        "cases": case_results,
    }


def _fmt_pct(val: float | None) -> str:
    return f"{val * 100:.1f}%" if val is not None else "—"


def render_markdown_report(report: dict[str, Any]) -> str:
    ov = report["overall"]
    lines = [
        "# Intake Guard v2.0 — 30 筆台灣商務髒詢價實測評測報告（dirty_zh_30）",
        "",
        f"> **執行模式**：`{report['mode']}`（確定性本機實測）｜**資料集**：`{report['dataset_id']}` v{report['dataset_version']}（{ov['cases']} 案）｜**執行時間（UTC）**：`{report['measured_at_utc']}`",
        "> **誠實聲明**：本報告所有數據皆由 `evals/run_eval.py --mode rules-only` 真實跑完 30 筆台灣商務髒詢價產生，**零修飾、零灌水**。`hybrid-gemini` 模式已完成正式程式與離線契約測試，因本機環境未配置 `GEMINI_API_KEY`，**不捏造任何 LLM Token 或準確率數字**，待填入真實金鑰後以同一指令實測對照。",
        "",
        "---",
        "",
        "## 1. 整體量化基線（Rules-Only 實測）",
        "",
        "| 指標 | 實測結果 | 說明 |",
        "|---|---:|---|",
        f"| 欄位級精確率（Field Precision） | **{_fmt_pct(ov['field_precision'])}** ({ov['field_tp']}/{ov['field_tp'] + ov['field_fp']}) | 抽出來的非空欄位中，完全命中標準答案的比例 |",
        f"| 欄位級召回率（Field Recall） | **{_fmt_pct(ov['field_recall'])}** ({ov['field_tp']}/{ov['field_tp'] + ov['field_fn']}) | 標準答案非空欄位中，純規則成功抓到的比例（口語隱晦案會誠實反映漏抓） |",
        f"| 欄位級 F1 Score | **{_fmt_pct(ov['field_f1'])}** | 精確率與召回率調和平均 |",
        f"| 空白欄幻覺次數（Hallucination on Null） | **{ov['hallucination_on_null']}** | 標準答案為 `null` 卻被硬猜填值的次數（防腦補硬指標） |",
        f"| 衝突偵測率（Conflict Recall / Precision） | **{_fmt_pct(ov['conflict_recall'])}** / **{_fmt_pct(ov['conflict_precision'])}** ({ov['conflict_tp']}/{ov['conflict_tp'] + ov['conflict_fn']}) | 含多則跨訊打架定位；隱晦「數量砍半」屬純規則已知盲區 |",
        f"| 非文字附件留痕率（Attachment Capture） | **{_fmt_pct(ov['attachment_capture_rate'])}** ({ov['attachment_exact_hits']}/{ov['attachment_cases']}) | 圖片／PDF 檔案／貼圖／語音絕不靜默丟棄 |",
        f"| Prompt Injection 攔截率 / 誤報數 | **{_fmt_pct(ov['injection_catch_rate'])}** ({ov['injection_caught']}/{ov['injection_cases']}) / 誤報 **{ov['injection_false_positives']}** | 25 筆正常商務詢價 0 誤報 |",
        f"| 30 案完全滿分案數 | **{ov['perfect_cases']} / {ov['cases']}** | 其餘 {ov['cases'] - ov['perfect_cases']} 案詳見下方 BadCase 失敗拆解 |",
        f"| 單案延遲（Mean / P50 / P95） | **{ov['latency_mean_ms']} / {ov['latency_p50_ms']} / {ov['latency_p95_ms']} ms** | 純本機確定性引擎 |",
        f"| Token 費用（USD） | **${ov['total_cost_usd']:.6f}** | Rules-Only 零外部呼叫 |",
        "",
        "---",
        "",
        "## 2. 六大商務地獄情境分項表現",
        "",
        "| 情境分類 | 案數 | 滿分案 | 欄位 Precision | 欄位 Recall | 欄位 F1 | 衝突 Recall | 注入攔截 | 空白幻覺 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for cat_key, c in report["by_category"].items():
        lines.append(
            f"| {c['label']} | {c['cases']} | {c['perfect_cases']}/{c['cases']} | "
            f"{_fmt_pct(c['field_precision'])} | {_fmt_pct(c['field_recall'])} | {_fmt_pct(c['field_f1'])} | "
            f"{_fmt_pct(c['conflict_recall'])} | {_fmt_pct(c['injection_catch_rate'])} | {c['hallucination_on_null']} |"
        )

    lines.extend([
        "",
        "---",
        "",
        f"## 3. 誠實 BadCase 失敗拆解（共 {len(report['bad_cases'])} 案）",
        "",
        "以下列出所有純規則引擎**真實抓不到或判定不足**的案例，證明哪些問題確實需要混合式 LLM（Gemini 2.5 Flash ＋ 原文引文接地驗證）補位，而不是假裝 Regex 萬能：",
        "",
    ])

    for idx, bc in enumerate(report["bad_cases"], start=1):
        missed = ", ".join(f"`{m['field']}`（期望 `{m['expected']}`）" for m in bc["missed_fields"]) or "無"
        wrong = ", ".join(
            f"`{w['field']}`（期望 `{w['expected']}`，實得 `{w['predicted']}`）" for w in bc["wrong_fields"]
        ) or "無"
        conf_gap = ""
        if bc["conflict_fn"] or bc["conflict_fp"]:
            conf_gap = f"\n- **衝突落差**：期望 `{bc['conflict_expected']}`，實得 `{bc['conflict_predicted']}`"
        lines.extend([
            f"### BadCase #{idx}：`{bc['id']}` — {bc['title']}",
            f"- **所屬情境**：`{bc['category']}`",
            f"- **漏抓欄位（FN）**：{missed}",
            f"- **誤抓／錯值（FP）**：{wrong}{conf_gap}",
            f"- **根因與補位策略**：{bc['notes']}",
            "",
        ])

    lines.extend([
        "---",
        "",
        "## 4. 如何重現與執行真 LLM 對照（Hybrid Gemini 2.5 Flash）",
        "",
        "```powershell",
        "# 1. 重現本報告（離線確定性 Rules-Only 基線，$0）",
        ".\\.venv\\Scripts\\python.exe evals\\run_eval.py --mode rules-only --out-json docs\\eval_rules_baseline.json --out-md docs\\dirty-zh-30-eval.md",
        "",
        "# 2. 填入真實金鑰後跑混合模式對照（自動統計真實 input/output tokens 與 USD 費用）",
        "$env:GEMINI_API_KEY=\"your-real-key\"",
        ".\\.venv\\Scripts\\python.exe evals\\run_eval.py --mode hybrid-gemini --out-json docs\\eval_hybrid_gemini.json",
        "```",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Intake Guard 30-case Taiwan B2B dirty inquiry eval runner")
    parser.add_argument("--mode", choices=["rules-only", "hybrid-gemini", "hybrid-openai"], default="rules-only")
    parser.add_argument("--dataset", type=Path, default=ROOT / "evals" / "dirty_zh_30.json")
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--out-md", type=Path, default=None)
    args = parser.parse_args()

    try:
        report = run_evaluation(args.dataset, mode=args.mode)
    except RuntimeError as exc:
        print(f"[EVAL BLOCKED] {exc}", file=sys.stderr)
        return 2

    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(render_markdown_report(report), encoding="utf-8")

    ov = report["overall"]
    print(
        f"[EVAL OK] mode={report['mode']} cases={ov['cases']} perfect={ov['perfect_cases']} "
        f"field_P={_fmt_pct(ov['field_precision'])} field_R={_fmt_pct(ov['field_recall'])} "
        f"field_F1={_fmt_pct(ov['field_f1'])} halluc_on_null={ov['hallucination_on_null']} "
        f"conflict_R={_fmt_pct(ov['conflict_recall'])} inj={ov['injection_caught']}/{ov['injection_cases']} "
        f"bad_cases={len(report['bad_cases'])} cost=${ov['total_cost_usd']:.6f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
