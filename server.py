"""Intake Guard FastAPI 伺服器入口。
用途：提供單頁工作台靜態頁面與結構化解析、重新驗證、設定檔管理、安全匯出 API。
呼叫者：uvicorn server:app --reload（或 tests/test_api.py）。
修改點：若需掛載新的 API 端點或調整輸出檔名，請在此檔案維護。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.llm_adapter import active_llm_config, parse_intake
from engine.models import ParseResult, ProfileSpec
from engine.parser import build_export_csv, build_export_payload, validate_result
from engine.profile_loader import list_profiles, load_profile, parse_custom_profile

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="Intake Guard",
    description="Anti-hallucination structured inquiry parser and follow-up layer.",
    version="0.1.0",
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ParseRequestBody(BaseModel):
    profile_id: str = "packaging"
    text: str
    force_offline: bool = False
    custom_profile: Optional[dict[str, Any]] = None


class RevalidateRequestBody(BaseModel):
    profile_id: str = "packaging"
    result: ParseResult
    confirmed_fields: list[str] = Field(default_factory=list)
    custom_profile: Optional[dict[str, Any]] = None


class ExportRequestBody(BaseModel):
    profile_id: str = "packaging"
    result: ParseResult
    confirmed: bool = False
    format: Literal["json", "csv"] = "json"
    custom_profile: Optional[dict[str, Any]] = None


def _resolve_profile(profile_id: str, custom_profile: dict[str, Any] | None) -> ProfileSpec:
    try:
        if custom_profile is not None:
            return parse_custom_profile(custom_profile)
        return load_profile(profile_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"設定檔格式錯誤：{exc}") from exc


@app.get("/", response_class=HTMLResponse)
def index_page() -> HTMLResponse:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    cfg = active_llm_config()
    return {
        "status": "ok",
        "tool": "Intake Guard",
        "profiles_count": len(list_profiles()),
        "llm_configured": cfg is not None,
        "engine_label": f"LLM＋規則裁判（{cfg['model']}）" if cfg else "離線規則引擎",
        "model_name": cfg["model"] if cfg else None,
    }


@app.get("/api/profiles")
def api_list_profiles() -> dict[str, Any]:
    specs = list_profiles()
    return {"profiles": [s.model_dump() for s in specs]}


@app.get("/api/profiles/{profile_id}")
def api_get_profile(profile_id: str) -> dict[str, Any]:
    spec = _resolve_profile(profile_id, None)
    return spec.model_dump()


@app.post("/api/parse")
def api_parse(body: ParseRequestBody) -> dict[str, Any]:
    profile = _resolve_profile(body.profile_id, body.custom_profile)
    try:
        result = parse_intake(body.text, profile, force_offline=body.force_offline)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result.model_dump()


@app.post("/api/revalidate")
def api_revalidate(body: RevalidateRequestBody) -> dict[str, Any]:
    profile = _resolve_profile(body.profile_id, body.custom_profile)
    # 欄位被使用者清空時自動移出已確認清單，避免空值誤標為已確認
    active_confirmed = {
        key for key in body.confirmed_fields
        if body.result.fields.get(key) not in (None, "", [])
    }
    updated = validate_result(body.result, profile, confirmed_fields=active_confirmed)
    return updated.model_dump()


@app.post("/api/export")
def api_export(body: ExportRequestBody) -> Response:
    profile = _resolve_profile(body.profile_id, body.custom_profile)
    if not body.confirmed:
        raise HTTPException(status_code=403, detail="尚未完成人工確認，禁止匯出正式資料")
    if body.format == "csv":
        csv_text = build_export_csv(body.result, profile, confirmed=True)
        headers = {"Content-Disposition": f'attachment; filename="intake-{profile.id}.csv"'}
        return Response(content=csv_text.encode("utf-8"), media_type="text/csv; charset=utf-8", headers=headers)
    payload = build_export_payload(body.result, confirmed=True)
    return JSONResponse(content=payload)
