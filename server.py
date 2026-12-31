"""Intake Guard FastAPI 伺服器入口（v2.0）。
用途：提供單頁工作台、單次／多則碎句解析、SQLite 硬狀態機 Session API（404/409/422/200）、真 LINE Webhook HMAC-SHA256 驗簽與安全匯出 API。
呼叫者：uvicorn server:app --reload（或 tests/*）。
修改點：資料庫預設路徑由 INTAKE_GUARD_DB_PATH 控制，LINE 密鑰由 LINE_CHANNEL_SECRET / LINE_CHANNEL_ACCESS_TOKEN 控制。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.line_webhook import process_line_webhook_payload, verify_line_signature
from engine.llm_adapter import active_llm_config, get_budget_limits, parse_intake, parse_intake_messages
from engine.models import IntakeMessage, ParseResult, ProfileSpec
from engine.parser import build_export_csv, build_export_payload, validate_result
from engine.profile_loader import list_profiles, load_profile, parse_custom_profile
from engine.store import IntakeStore, StoreError

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = BASE_DIR / "data" / "intake_guard.db"


class ParseRequestBody(BaseModel):
    profile_id: str = "packaging"
    text: Optional[str] = None
    messages: Optional[list[IntakeMessage]] = None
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


class CreateSessionBody(BaseModel):
    profile_id: str = "packaging"
    channel: str = "api"
    text: Optional[str] = None
    messages: Optional[list[IntakeMessage]] = None
    force_offline: bool = False


class AppendMessagesBody(BaseModel):
    text: Optional[str] = None
    messages: Optional[list[IntakeMessage]] = None
    force_offline: bool = False


class ConflictResolutionInput(BaseModel):
    value: Any
    reason: str = ""


class MissingAcceptanceInput(BaseModel):
    reason: str = ""


class ConfirmSessionBody(BaseModel):
    reviewer: str = ""
    resolutions: dict[str, ConflictResolutionInput] = Field(default_factory=dict)
    accepted_missing: dict[str, MissingAcceptanceInput] = Field(default_factory=dict)
    field_overrides: dict[str, Any] = Field(default_factory=dict)
    # 即使前端誤送 confirmed=true，伺服器端亦完全忽略並執行真實狀態機檢查
    confirmed: Optional[bool] = None


def create_app(
    db_path: str | Path | None = None,
    line_reply_sender=None,
) -> FastAPI:
    """建立可注入資料庫與 LINE 傳輸層的 FastAPI 實例（便於生產部署與隔離測試）。"""
    resolved_db = Path(db_path or os.environ.get("INTAKE_GUARD_DB_PATH", str(DEFAULT_DB_PATH)))
    store = IntakeStore(resolved_db)

    application = FastAPI(
        title="Intake Guard",
        description="Production-grade anti-hallucination B2B inquiry parser, SQLite confirmation state machine, and LINE Messaging API webhook.",
        version="2.0.0",
    )
    application.state.store = store
    application.state.line_reply_sender = line_reply_sender
    application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _resolve_profile(profile_id: str, custom_profile: dict[str, Any] | None = None) -> ProfileSpec:
        try:
            if custom_profile is not None:
                return parse_custom_profile(custom_profile)
            return load_profile(profile_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"設定檔格式錯誤：{exc}") from exc

    def _make_parse_fn(force_offline: bool = False):
        # 避免與 store.append_messages 重複計帳：由 store 寫入帶 session_id 之 llm_usage_log
        return lambda msgs, prof: parse_intake_messages(
            msgs,
            prof,
            force_offline=force_offline,
            daily_spend_getter=store.get_daily_llm_spend,
            spend_recorder=lambda _usage: None,
        )

    def _normalize_input_messages(text: str | None, messages: list[IntakeMessage] | None) -> list[IntakeMessage]:
        if messages is not None:
            return messages
        if text is not None and text.strip():
            return [IntakeMessage(id="", text=text, msg_type="text")]
        return []

    @application.get("/", response_class=HTMLResponse)
    def index_page() -> HTMLResponse:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(content=html)

    @application.get("/api/health")
    def api_health() -> dict[str, Any]:
        cfg = active_llm_config()
        _, daily_cap = get_budget_limits()
        return {
            "status": "ok",
            "version": "2.0.0",
            "tool": "Intake Guard",
            "profiles_count": len(list_profiles()),
            "sqlite_ok": store.health_check(),
            "line_webhook_configured": bool(os.environ.get("LINE_CHANNEL_SECRET")),
            "llm_configured": cfg is not None,
            "engine_label": f"LLM＋規則裁判（{cfg['model']}）" if cfg else "離線規則引擎",
            "model_name": cfg["model"] if cfg else None,
            "daily_llm_spend_usd": store.get_daily_llm_spend(),
            "daily_llm_budget_usd": daily_cap,
        }

    @application.get("/api/profiles")
    def api_list_profiles() -> dict[str, Any]:
        specs = list_profiles()
        return {"profiles": [s.model_dump() for s in specs]}

    @application.get("/api/profiles/{profile_id}")
    def api_get_profile(profile_id: str) -> dict[str, Any]:
        spec = _resolve_profile(profile_id, None)
        return spec.model_dump()

    @application.post("/api/parse")
    def api_parse(body: ParseRequestBody) -> dict[str, Any]:
        profile = _resolve_profile(body.profile_id, body.custom_profile)
        try:
            if body.messages is not None:
                result = parse_intake_messages(
                    body.messages,
                    profile,
                    force_offline=body.force_offline,
                    daily_spend_getter=store.get_daily_llm_spend,
                    spend_recorder=lambda usage: store.record_llm_usage(None, usage),
                )
            else:
                result = parse_intake(body.text or "", profile, force_offline=body.force_offline)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return result.model_dump()

    @application.post("/api/revalidate")
    def api_revalidate(body: RevalidateRequestBody) -> dict[str, Any]:
        profile = _resolve_profile(body.profile_id, body.custom_profile)
        active_confirmed = {
            key for key in body.confirmed_fields
            if body.result.fields.get(key) not in (None, "", [])
        }
        updated = validate_result(body.result, profile, confirmed_fields=active_confirmed)
        return updated.model_dump()

    @application.post("/api/export")
    def api_export(body: ExportRequestBody) -> Response:
        profile = _resolve_profile(body.profile_id, body.custom_profile)
        if not body.confirmed:
            raise HTTPException(status_code=403, detail="尚未完成人工確認，禁止匯出正式資料")
        # 真實伺服器端衝突硬阻擋：就算前端送 confirmed=true，仍有未解衝突一律回 409
        if body.result.system.conflicts:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "UNRESOLVED_CONFLICTS",
                    "detail": "存在未解決的規格衝突，禁止匯出正式資料（即使 confirmed=true 亦阻擋）",
                    "unresolved_conflicts": [c.model_dump() for c in body.result.system.conflicts],
                },
            )
        if body.format == "csv":
            csv_text = build_export_csv(body.result, profile, confirmed=True)
            headers = {"Content-Disposition": f'attachment; filename="intake-{profile.id}.csv"'}
            return Response(content=csv_text.encode("utf-8"), media_type="text/csv; charset=utf-8", headers=headers)
        payload = build_export_payload(body.result, confirmed=True)
        return JSONResponse(content=payload)

    @application.post("/api/sessions")
    def api_create_session(body: CreateSessionBody) -> dict[str, Any]:
        profile = _resolve_profile(body.profile_id)
        msgs = _normalize_input_messages(body.text, body.messages)
        try:
            return store.create_session(
                profile=profile,
                channel=body.channel,
                initial_messages=msgs or None,
                parse_fn=_make_parse_fn(body.force_offline),
                actor="api",
            )
        except StoreError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.to_payload()) from exc

    @application.get("/api/sessions")
    def api_list_sessions(
        limit: int = 50,
        channel: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        return {"sessions": store.list_sessions(limit=limit, channel=channel, status=status)}

    @application.get("/api/sessions/{session_id}")
    def api_get_session(session_id: str) -> dict[str, Any]:
        sess = store.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail={"code": "SESSION_NOT_FOUND", "detail": f"找不到進件 Session：{session_id}"})
        return sess

    @application.post("/api/sessions/{session_id}/messages")
    def api_append_session_messages(session_id: str, body: AppendMessagesBody) -> dict[str, Any]:
        existing = store.get_session(session_id)
        if existing is None:
            raise HTTPException(status_code=404, detail={"code": "SESSION_NOT_FOUND", "detail": f"找不到進件 Session：{session_id}"})
        profile = _resolve_profile(existing["profile_id"])
        msgs = _normalize_input_messages(body.text, body.messages)
        if not msgs:
            raise HTTPException(status_code=400, detail={"code": "EMPTY_MESSAGES", "detail": "請提供 text 或 messages"})
        try:
            return store.append_messages(
                session_id=session_id,
                messages=msgs,
                profile=profile,
                parse_fn=_make_parse_fn(body.force_offline),
                actor="api",
            )
        except StoreError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.to_payload()) from exc

    @application.post("/api/sessions/{session_id}/confirm")
    def api_confirm_session(session_id: str, body: ConfirmSessionBody) -> dict[str, Any]:
        existing = store.get_session(session_id)
        if existing is None:
            raise HTTPException(status_code=404, detail={"code": "SESSION_NOT_FOUND", "detail": f"找不到進件 Session：{session_id}"})
        profile = _resolve_profile(existing["profile_id"])
        resolutions_dict = {k: v.model_dump() for k, v in body.resolutions.items()}
        missing_dict = {k: v.model_dump() for k, v in body.accepted_missing.items()}
        try:
            return store.confirm_session(
                session_id=session_id,
                profile=profile,
                reviewer=body.reviewer,
                resolutions=resolutions_dict,
                accepted_missing=missing_dict,
                field_overrides=body.field_overrides,
                parse_fn=_make_parse_fn(force_offline=True),
            )
        except StoreError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.to_payload()) from exc

    @application.post("/api/line/webhook")
    async def api_line_webhook(
        request: Request,
        x_line_signature: Optional[str] = Header(default=None, alias="X-Line-Signature"),
    ) -> dict[str, Any]:
        raw_body = await request.body()
        channel_secret = os.environ.get("LINE_CHANNEL_SECRET", "")
        if not verify_line_signature(raw_body, x_line_signature, channel_secret):
            raise HTTPException(
                status_code=401,
                detail={"code": "INVALID_LINE_SIGNATURE", "detail": "X-Line-Signature 驗簽失敗或未設定 LINE_CHANNEL_SECRET"},
            )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JSON", "detail": f"無效 JSON：{exc}"}) from exc

        profile_id = os.environ.get("LINE_DEFAULT_PROFILE_ID", "packaging")
        profile = _resolve_profile(profile_id)
        access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
        dry_run = os.environ.get("LINE_REPLY_DRY_RUN", "").lower() in ("1", "true", "yes")
        salt = os.environ.get("LINE_USER_HASH_SALT", "")

        try:
            return process_line_webhook_payload(
                payload=payload,
                store=store,
                profile=profile,
                parse_fn=_make_parse_fn(force_offline=False),
                access_token=access_token,
                dry_run=dry_run,
                user_hash_salt=salt,
                reply_sender=application.state.line_reply_sender,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_WEBHOOK_PAYLOAD", "detail": str(exc)}) from exc

    return application


app = create_app()
