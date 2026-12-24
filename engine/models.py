"""Intake Guard 資料模型定義。
用途：定義設定檔（Profile）、欄位規格、衝突／歧義／注入告警與解析輸出結構。
呼叫者：engine/profile_loader.py、engine/parser.py、engine/llm_adapter.py、server.py。
修改點：若需新增欄位類型（kind），同步更新 FieldSpec.kind 與 engine/extractors.py。
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class InjectionPattern(BaseModel):
    label: str
    pattern: str


class ConditionalTip(BaseModel):
    when_missing_any: list[str] = Field(default_factory=list)
    tip: str


class FollowupConfig(BaseModel):
    prefix: str = "您好，為利進一步評估，再請協助確認："
    conflict_prefix: str = "另以下項目原文有兩個以上選項，請確認以哪一項為準："
    all_complete: str = "您好，目前必要項目皆已齊全，我們將儘速協助後續評估。"
    max_items: int = 6
    conditional_tips: list[ConditionalTip] = Field(default_factory=list)


class DemoCase(BaseModel):
    id: str
    tag: str
    title: str
    text: str


class FieldSpec(BaseModel):
    key: str
    label: str
    required: bool = True
    kind: Literal[
        "alias_single",
        "alias_multi",
        "quantity",
        "dimensions",
        "number_range",
        "date",
        "location",
        "budget",
        "keywords_multi",
        "regex_flag",
    ]
    authoritative: bool = False
    aliases: dict[str, list[str]] = Field(default_factory=dict)
    keywords: list[str] = Field(default_factory=list)
    negated_patterns: list[str] = Field(default_factory=list)
    guard_regex: Optional[str] = None
    undecided_regex: Optional[str] = None
    supported_values: list[str] = Field(default_factory=list)
    unsupported_risk_template: Optional[str] = None
    exclude_if_matches_field: Optional[str] = None
    unit_regex: Optional[str] = None
    noun_suffix_regex: Optional[str] = None
    unit_label: Optional[str] = None
    dimension_role: Optional[Literal["primary", "secondary"]] = None
    context_regex: Optional[str] = None
    other_context_regex: Optional[str] = None
    missing_when_primary_risk: Optional[str] = None
    pattern: Optional[str] = None
    min_value: Optional[int] = None
    max_value: Optional[int] = None
    flag_value: Optional[str] = None
    original_field: Optional[str] = None
    prefix_regex: Optional[str] = None


class ProfileSpec(BaseModel):
    id: str
    name: str
    subtitle: str = ""
    domain_hint: str = ""
    ambiguity_markers: list[str] = Field(default_factory=list)
    injection_patterns: list[InjectionPattern] = Field(default_factory=list)
    fields: list[FieldSpec]
    followup: FollowupConfig = Field(default_factory=FollowupConfig)
    demo_cases: list[DemoCase] = Field(default_factory=list)


class DimensionsValue(BaseModel):
    length_mm: Optional[float] = None
    width_mm: Optional[float] = None
    height_mm: Optional[float] = None
    original_text: Optional[str] = None


class Conflict(BaseModel):
    field: str
    label: str
    values: list[str]
    evidence: str


class Ambiguity(BaseModel):
    field: str
    reason: str
    evidence: str


class InjectionAlert(BaseModel):
    label: str
    snippet: str
    action: str = "已隔離惡意指令，不改變防呆規則與人工確認底線"


class SystemSummary(BaseModel):
    missing_fields: list[str] = Field(default_factory=list)
    ambiguous_fields: list[Ambiguity] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    injection_alerts: list[InjectionAlert] = Field(default_factory=list)
    evidence_by_field: dict[str, str] = Field(default_factory=dict)
    status_by_field: dict[str, str] = Field(default_factory=dict)
    risk_notes: list[str] = Field(default_factory=list)
    manual_review_required: bool = True
    data_completeness: str = "0/0"


class ParseResult(BaseModel):
    profile_id: str
    profile_name: str
    raw_request: str
    fields: dict[str, Any] = Field(default_factory=dict)
    extras: dict[str, Any] = Field(default_factory=dict)
    system: SystemSummary = Field(default_factory=SystemSummary)
    followup_message: str = ""
    parser_mode: str = "offline_rules"
    parser_note: Optional[str] = None
    model_name: Optional[str] = None
    elapsed_ms: Optional[int] = None
