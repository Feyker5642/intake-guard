"""FastAPI HTTP 端點、靜態介面零 CDN 與安全匯出閘門整合測試。"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

os.environ["INTAKE_GUARD_FORCE_OFFLINE"] = "1"

from server import app  # noqa: E402

client = TestClient(app)


def test_index_html_served_with_zero_external_cdn():
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.text
    assert "Intake Guard" in body
    assert "http://" not in body and "https://" not in body, "不得引入任何外部 CDN"
    assert "/static/styles.css" in body and "/static/app.js" in body

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    assert "https://" not in css_resp.text


def test_health_and_profiles_endpoints():
    health = client.get("/api/health").json()
    assert health["status"] == "ok"
    assert health["profiles_count"] >= 2
    assert health["llm_configured"] is False

    profs = client.get("/api/profiles").json()["profiles"]
    ids = {p["id"] for p in profs}
    assert {"packaging", "event_venue"} <= ids


def test_parse_revalidate_and_export_lifecycle():
    parsed = client.post(
        "/api/parse",
        json={
            "profile_id": "packaging",
            "text": "第一批 2000 個，正式 3000 個彩盒，2026-10-01 送到台北。",
        },
    )
    assert parsed.status_code == 200
    data = parsed.json()
    assert data["fields"]["quantity"] is None
    assert data["system"]["status_by_field"]["quantity"] == "衝突"

    # 未人工確認直接呼叫 /api/export 必須被 403 攔截
    blocked = client.post(
        "/api/export",
        json={"profile_id": "packaging", "result": data, "confirmed": False, "format": "json"},
    )
    assert blocked.status_code == 403

    # 行內人工修正後呼叫 /api/revalidate
    data["fields"]["quantity"] = 3000
    reval = client.post(
        "/api/revalidate",
        json={"profile_id": "packaging", "result": data, "confirmed_fields": ["quantity"]},
    )
    assert reval.status_code == 200
    updated = reval.json()
    assert updated["system"]["status_by_field"]["quantity"] == "已確認"
    assert updated["system"]["manual_review_required"] is True

    # 人工確認後可順利匯出 JSON 與 CSV
    ok_json = client.post(
        "/api/export",
        json={"profile_id": "packaging", "result": updated, "confirmed": True, "format": "json"},
    )
    assert ok_json.status_code == 200
    assert ok_json.json()["_meta"]["confirmed"] is True
    assert ok_json.json()["_system"]["manual_review_required"] is False

    ok_csv = client.post(
        "/api/export",
        json={"profile_id": "packaging", "result": updated, "confirmed": True, "format": "csv"},
    )
    assert ok_csv.status_code == 200
    assert "text/csv" in ok_csv.headers["content-type"]
    assert "3000" in ok_csv.text


def test_custom_inline_profile_works_without_writing_disk():
    custom_profile = {
        "id": "custom_repair",
        "name": "設備報修",
        "fields": [
            {
                "key": "device",
                "label": "設備型號",
                "required": True,
                "kind": "alias_single",
                "aliases": {"工業冷氣": ["工業冷氣", "冰水機"], "空壓機": ["空壓機"]},
            },
            {
                "key": "units",
                "label": "故障台數",
                "required": True,
                "kind": "quantity",
                "authoritative": True,
                "unit_regex": "台|組",
            },
        ],
    }
    resp = client.post(
        "/api/parse",
        json={
            "profile_id": "packaging",
            "text": "廠區有兩台冰水機昨天停機，急需檢修",
            "custom_profile": custom_profile,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["profile_id"] == "custom_repair"
    assert body["fields"]["device"] == "工業冷氣"
    assert body["fields"]["units"] == 2
    assert body["system"]["data_completeness"] == "2/2"


def test_invalid_profile_id_rejected():
    resp = client.get("/api/profiles/..%2F..%2Fetc")
    assert resp.status_code in (404, 422)
    resp2 = client.post("/api/parse", json={"profile_id": "nonexistent", "text": "hello"})
    assert resp2.status_code == 404
