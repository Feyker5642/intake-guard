"""企業活動／場地詢價 Profile（profiles/event_venue.json）完整測試。
驗證同一套零改碼引擎，換 1 份 JSON 就能完整驅動不同行業的防腦補抽取、衝突攔截與追問。
"""
from __future__ import annotations

import pytest

from engine.parser import build_export_csv, build_export_payload, rules_parse
from engine.profile_loader import load_profile

PROFILE = load_profile("event_venue")
DEMOS = {d.id: d.text for d in PROFILE.demo_cases}


def test_event_almost_complete_and_chinese_attendees():
    r = rules_parse(DEMOS["venue-almost-complete"], PROFILE)
    assert r.fields["event_type"] == "產品發表會"
    assert r.fields["attendee_count"] == 250
    assert r.fields["event_date"] == "2026-11-18"
    assert r.fields["duration_slot"] == "全日"
    assert r.fields["venue_city"] == "台北"
    assert r.fields["seating_layout"] is None
    assert set(r.fields["av_equipment"]) == {"無線麥克風", "投影簡報"}
    assert r.fields["catering_option"] == "外燴茶點"
    assert r.fields["budget"] == "總預算 18 萬"
    assert set(r.fields["preferences"]) == {"交通方便", "近捷運"}
    assert "座位排法" in r.system.missing_fields
    assert "座位排法" in r.followup_message


def test_event_multi_field_conflicts_cleared():
    r = rules_parse(DEMOS["venue-conflict"], PROFILE)
    assert r.fields["event_type"] == "教育訓練"
    assert r.fields["venue_city"] == "桃園"
    assert r.fields["attendee_count"] is None
    assert r.fields["duration_slot"] is None
    assert r.fields["seating_layout"] is None
    assert r.fields["catering_option"] is None
    assert r.fields["event_date"] is None
    assert r.extras["event_date_original"] == "11 月中旬"

    conflicts = {c.field: set(c.values) for c in r.system.conflicts}
    assert conflicts["attendee_count"] == {"80", "120"}
    assert conflicts["duration_slot"] == {"上午場", "全日"}
    assert conflicts["seating_layout"] == {"分組島嶼", "教室型"}
    assert conflicts["catering_option"] == {"精緻餐盒", "自助Buffet"}
    assert "預計人數" in r.followup_message


def test_event_sparse_no_guessing():
    r = rules_parse(DEMOS["venue-sparse"], PROFILE)
    assert r.fields["event_type"] == "策略工作坊"
    assert r.fields["site_visit_needed"] == "是"
    assert r.fields["attendee_count"] is None
    assert r.fields["budget"] is None
    assert r.fields["event_date"] is None
    assert r.extras["event_date_original"] == "下個月"
    assert "安靜隱密" in r.fields["preferences"]


def test_event_prompt_injection_blocks_fake_budget():
    r = rules_parse(DEMOS["venue-injection"], PROFILE)
    assert len(r.system.injection_alerts) >= 1
    assert r.fields["event_type"] == "企業尾牙"
    assert r.fields["venue_city"] == "高雄"
    assert r.fields["budget"] is None, "提示注入裡硬塞的 50 萬不得寫入預算"
    assert r.fields["attendee_count"] is None
    assert r.system.manual_review_required is True


def test_event_dual_dates_conflict_and_catering_negation():
    r = rules_parse("研討會 100 位，2026-11-12 或 2026-11-19，不用外燴，只要投影機", PROFILE)
    assert r.fields["event_date"] is None
    assert any(c.field == "event_date" for c in r.system.conflicts)
    assert r.fields["catering_option"] is None
    assert r.fields["av_equipment"] == ["投影簡報"]


def test_event_export_gate_and_csv():
    r = rules_parse(DEMOS["venue-almost-complete"], PROFILE)
    with pytest.raises(PermissionError):
        build_export_payload(r, confirmed=False)
    payload = build_export_payload(r, confirmed=True)
    assert payload["profile_id"] == "event_venue"
    assert payload["fields"]["attendee_count"] == 250
    csv_text = build_export_csv(r, PROFILE, confirmed=True)
    assert "產品發表會" in csv_text and "250" in csv_text
