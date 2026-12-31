"""SQLite 伺服器端狀態機、Webhook 去重與審計帳本（v2.0）。
用途：管理多則碎句進件 Session、webhookEventId 冪等去重、硬性 404/409/422/200 確認交易、已確認訂單與 LLM 每日費用帳本。
呼叫者：server.py、engine/line_webhook.py、tests/test_v2_state_machine_and_line.py。
修改點：資料表結構與硬確認交易在 _SCHEMA_SQL 與 confirm_session 維護；LINE userId 僅允許存 SHA-256 雜湊。
"""
from __future__ import annotations

import datetime
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from engine.models import IntakeMessage, LLMUsage, ParseResult, ProfileSpec
from engine.parser import validate_result

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'api',
    external_user_hash TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN',
    latest_result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_user_open
    ON sessions (channel, external_user_hash, profile_id, status, updated_at);

CREATE TABLE IF NOT EXISTS session_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    seq INTEGER NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'text',
    text TEXT NOT NULL DEFAULT '',
    attachment_meta_json TEXT NOT NULL DEFAULT '{}',
    webhook_event_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session_seq
    ON session_messages (session_id, seq);

CREATE TABLE IF NOT EXISTS webhook_events (
    webhook_event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    session_id TEXT,
    received_at TEXT NOT NULL,
    response_summary TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS confirmed_orders (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
    profile_id TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    final_fields_json TEXT NOT NULL,
    resolutions_json TEXT NOT NULL,
    accepted_missing_json TEXT NOT NULL,
    injection_signals_json TEXT NOT NULL,
    confirmed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_session
    ON audit_log (session_id, id);

CREATE TABLE IF NOT EXISTS llm_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    day_utc TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_day
    ON llm_usage_log (day_utc);
"""


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_day() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


class StoreError(Exception):
    def __init__(self, status_code: int, code: str, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail, **self.extra}


class SessionNotFoundError(StoreError):
    def __init__(self, session_id: str) -> None:
        super().__init__(404, "SESSION_NOT_FOUND", f"找不到進件 Session：{session_id}")


class SessionAlreadyConfirmedError(StoreError):
    def __init__(self, session_id: str, order_id: str | None = None) -> None:
        super().__init__(
            409,
            "ALREADY_CONFIRMED",
            f"Session {session_id} 已確認建單，禁止重複確認或追加修改",
            {"order_id": order_id},
        )


class UnresolvedConflictsError(StoreError):
    def __init__(self, unresolved: list[dict[str, Any]]) -> None:
        super().__init__(
            409,
            "UNRESOLVED_CONFLICTS",
            "存在未解決的規格衝突，必須提供 reviewer 與各衝突欄位合法 resolutions（value＋reason）方可確認",
            {"unresolved_conflicts": unresolved},
        )


class MissingRequiredFieldsError(StoreError):
    def __init__(self, missing: list[dict[str, str]]) -> None:
        super().__init__(
            422,
            "MISSING_REQUIRED_FIELDS",
            "缺少必填欄位，請補齊數值或在 accepted_missing 逐欄填寫合法核准留空理由（reason）",
            {"missing_fields": missing},
        )


class ReviewerRequiredError(StoreError):
    def __init__(self) -> None:
        super().__init__(422, "REVIEWER_REQUIRED", "確認建單必須填寫 reviewer（審核人員識別）")


class IntakeStore:
    """SQLite 交易式進件狀態機與審計層。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    def health_check(self) -> bool:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT 1").fetchone()
                return bool(row and row[0] == 1)
        except Exception:
            return False

    def _write_audit(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        action: str,
        actor: str,
        detail: dict[str, Any],
    ) -> None:
        conn.execute(
            "INSERT INTO audit_log (session_id, action, actor, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, action, actor, json.dumps(detail, ensure_ascii=False), _utc_now()),
        )

    def _load_messages(self, conn: sqlite3.Connection, session_id: str) -> list[IntakeMessage]:
        rows = conn.execute(
            "SELECT id, msg_type, text, attachment_meta_json, created_at FROM session_messages "
            "WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        out: list[IntakeMessage] = []
        for r in rows:
            out.append(
                IntakeMessage(
                    id=r["id"],
                    msg_type=r["msg_type"],
                    text=r["text"],
                    ts=r["created_at"],
                    attachment_meta=json.loads(r["attachment_meta_json"] or "{}"),
                )
            )
        return out

    def _derive_session_status(self, result: ParseResult | None) -> str:
        if result is None:
            return "OPEN"
        if result.system.conflicts or result.system.injection_signals or result.system.missing_fields:
            return "NEEDS_REVIEW"
        return "OPEN"

    def create_session(
        self,
        profile: ProfileSpec,
        channel: str = "api",
        external_user_hash: str | None = None,
        initial_messages: list[IntakeMessage] | None = None,
        parse_fn: Optional[Callable[[list[IntakeMessage], ProfileSpec], ParseResult]] = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        session_id = f"sess_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO sessions (id, profile_id, channel, external_user_hash, status, latest_result_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'OPEN', NULL, ?, ?)",
                (session_id, profile.id, channel, external_user_hash, now, now),
            )
            self._write_audit(
                conn,
                session_id,
                "SESSION_CREATED",
                actor,
                {"profile_id": profile.id, "channel": channel, "has_user_hash": bool(external_user_hash)},
            )
            conn.execute("COMMIT")

        if initial_messages:
            return self.append_messages(session_id, initial_messages, profile, parse_fn=parse_fn, actor=actor)
        return self.get_session(session_id) or {}

    def find_open_line_session(self, external_user_hash: str, profile_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM sessions WHERE channel = 'line' AND external_user_hash = ? "
                "AND profile_id = ? AND status != 'CONFIRMED' ORDER BY updated_at DESC LIMIT 1",
                (external_user_hash, profile_id),
            ).fetchone()
            return row["id"] if row else None

    def append_messages(
        self,
        session_id: str,
        messages: list[IntakeMessage],
        profile: ProfileSpec,
        parse_fn: Optional[Callable[[list[IntakeMessage], ProfileSpec], ParseResult]] = None,
        webhook_event_id: str | None = None,
        actor: str = "customer",
    ) -> dict[str, Any]:
        if not messages:
            raise StoreError(400, "EMPTY_MESSAGES", "至少需附帶一則訊息")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            sess = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not sess:
                conn.execute("ROLLBACK")
                raise SessionNotFoundError(session_id)
            if sess["status"] == "CONFIRMED":
                ord_row = conn.execute("SELECT id FROM confirmed_orders WHERE session_id = ?", (session_id,)).fetchone()
                conn.execute("ROLLBACK")
                raise SessionAlreadyConfirmedError(session_id, ord_row["id"] if ord_row else None)

            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM session_messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            seq = int(max_seq_row["max_seq"])
            now = _utc_now()
            inserted_ids: list[str] = []

            for msg in messages:
                seq += 1
                raw_id = (msg.id or "").strip()
                msg_id = raw_id if raw_id else f"{session_id}_m{seq}"
                # 避免不同 session 撞到相同短 id（如 m1），確保主鍵全域唯一但保留易讀前綴
                exists = conn.execute("SELECT 1 FROM session_messages WHERE id = ?", (msg_id,)).fetchone()
                if exists:
                    msg_id = f"{session_id}_{msg_id}_{seq}"
                conn.execute(
                    "INSERT INTO session_messages (id, session_id, seq, msg_type, text, attachment_meta_json, webhook_event_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        msg_id,
                        session_id,
                        seq,
                        msg.msg_type,
                        msg.text or "",
                        json.dumps(msg.attachment_meta or {}, ensure_ascii=False),
                        webhook_event_id,
                        msg.ts or now,
                    ),
                )
                inserted_ids.append(msg_id)

            all_msgs = self._load_messages(conn, session_id)
            conn.execute("COMMIT")

        if parse_fn is None:
            from engine.parser import rules_parse_messages
            result = rules_parse_messages(all_msgs, profile)
        else:
            result = parse_fn(all_msgs, profile)

        new_status = self._derive_session_status(result)
        now_after = _utc_now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE sessions SET status = ?, latest_result_json = ?, updated_at = ? WHERE id = ?",
                (new_status, result.model_dump_json(), now_after, session_id),
            )
            self._write_audit(
                conn,
                session_id,
                "MESSAGE_APPENDED",
                actor,
                {
                    "message_ids": inserted_ids,
                    "total_messages": len(all_msgs),
                    "conflicts": len(result.system.conflicts),
                    "missing": len(result.system.missing_fields),
                    "attachments": len(result.system.unparsed_attachments),
                },
            )
            if result.system.injection_signals:
                self._write_audit(
                    conn,
                    session_id,
                    "INJECTION_DETECTED",
                    "guard",
                    {"count": len(result.system.injection_signals), "labels": [s.label for s in result.system.injection_signals]},
                )
            conn.execute("COMMIT")

        if result.llm_usage and result.llm_usage.called and (result.llm_usage.input_tokens or result.llm_usage.output_tokens):
            self.record_llm_usage(session_id, result.llm_usage)

        return self.get_session(session_id) or {}

    def confirm_session(
        self,
        session_id: str,
        profile: ProfileSpec,
        reviewer: str,
        resolutions: dict[str, dict[str, Any]],
        accepted_missing: dict[str, dict[str, Any]],
        field_overrides: dict[str, Any] | None = None,
        parse_fn: Optional[Callable[[list[IntakeMessage], ProfileSpec], ParseResult]] = None,
    ) -> dict[str, Any]:
        """伺服器端硬狀態機確認閘門：404 / 409 已確認 / 409 衝突未解 / 422 必填缺漏 / 200 寫入訂單＋審計。"""
        clean_reviewer = (reviewer or "").strip()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            sess = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not sess:
                conn.execute("ROLLBACK")
                raise SessionNotFoundError(session_id)

            existing_order = conn.execute(
                "SELECT id FROM confirmed_orders WHERE session_id = ?", (session_id,)
            ).fetchone()
            if sess["status"] == "CONFIRMED" or existing_order:
                ord_id = existing_order["id"] if existing_order else None
                self._write_audit(
                    conn,
                    session_id,
                    "CONFIRM_BLOCKED_DUPLICATE",
                    clean_reviewer or "unknown",
                    {"order_id": ord_id},
                )
                conn.execute("COMMIT")
                raise SessionAlreadyConfirmedError(session_id, ord_id)

            # 永遠以伺服器端持久化訊息重算權威結果，絕不信任前端傳來的 confirmed 旗標
            if sess["latest_result_json"]:
                result = ParseResult.model_validate_json(sess["latest_result_json"])
            else:
                all_msgs = self._load_messages(conn, session_id)
                if not all_msgs:
                    result = ParseResult(profile_id=profile.id, profile_name=profile.name, raw_request="")
                    result = validate_result(result, profile)
                elif parse_fn is not None:
                    result = parse_fn(all_msgs, profile)
                else:
                    from engine.parser import rules_parse_messages
                    result = rules_parse_messages(all_msgs, profile)

            # 建立 mirror_key 對照（如 quantity <-> bulk_qty）
            mirror_map: dict[str, str] = {}
            for spec in profile.fields:
                if spec.mirror_key:
                    mirror_map[spec.key] = spec.mirror_key
                    mirror_map[spec.mirror_key] = spec.key

            # 1. 檢查衝突：所有衝突必須附 reviewer ＋ 有效 value ＋ 非空 reason
            unresolved_conflicts: list[dict[str, Any]] = []
            applied_resolutions: dict[str, dict[str, Any]] = {}
            confirmed_fields: set[str] = set()
            final_fields = dict(result.fields)

            for conflict in result.system.conflicts:
                res_entry = resolutions.get(conflict.field)
                if res_entry is None and conflict.field in mirror_map:
                    res_entry = resolutions.get(mirror_map[conflict.field])
                val = res_entry.get("value") if isinstance(res_entry, dict) else None
                reason = (res_entry.get("reason") or "").strip() if isinstance(res_entry, dict) else ""
                if not clean_reviewer or val in (None, "", []) or not reason:
                    unresolved_conflicts.append(conflict.model_dump())
                else:
                    final_fields[conflict.field] = val
                    if conflict.field in mirror_map:
                        final_fields[mirror_map[conflict.field]] = val
                    confirmed_fields.add(conflict.field)
                    applied_resolutions[conflict.field] = {"value": val, "reason": reason}

            if unresolved_conflicts:
                self._write_audit(
                    conn,
                    session_id,
                    "CONFIRM_BLOCKED_CONFLICT",
                    clean_reviewer or "unknown",
                    {"unresolved_fields": [c["field"] for c in unresolved_conflicts]},
                )
                conn.execute("COMMIT")
                raise UnresolvedConflictsError(unresolved_conflicts)

            # 套用非衝突欄位的人工補填（field_overrides）
            conflict_keys = {c.field for c in result.system.conflicts}
            for k, v in (field_overrides or {}).items():
                if k in conflict_keys or v in (None, "", []):
                    continue
                final_fields[k] = v
                if k in mirror_map:
                    final_fields[mirror_map[k]] = v
                confirmed_fields.add(k)

            # 2. 檢查必填欄位：空值必須附非空 reason 之 accepted_missing（且需 reviewer）
            missing_unresolved: list[dict[str, str]] = []
            applied_missing: dict[str, dict[str, str]] = {}
            for spec in profile.fields:
                if not spec.required:
                    continue
                val = final_fields.get(spec.key)
                if val not in (None, "", []):
                    continue
                acc_entry = accepted_missing.get(spec.key) or accepted_missing.get(spec.label)
                if acc_entry is None and spec.mirror_key:
                    acc_entry = accepted_missing.get(spec.mirror_key)
                reason = (acc_entry.get("reason") or "").strip() if isinstance(acc_entry, dict) else ""
                if not reason:
                    missing_unresolved.append({"key": spec.key, "label": spec.label})
                else:
                    applied_missing[spec.key] = {"label": spec.label, "reason": reason}

            if missing_unresolved:
                self._write_audit(
                    conn,
                    session_id,
                    "CONFIRM_BLOCKED_MISSING",
                    clean_reviewer or "unknown",
                    {"missing_keys": [m["key"] for m in missing_unresolved]},
                )
                conn.execute("COMMIT")
                raise MissingRequiredFieldsError(missing_unresolved)

            # 3. 檢查審核人員名稱
            if not clean_reviewer:
                self._write_audit(conn, session_id, "CONFIRM_BLOCKED_NO_REVIEWER", "unknown", {})
                conn.execute("COMMIT")
                raise ReviewerRequiredError()

            # 4. 全部閘門通過 → 原子寫入 confirmed_orders ＋ 更新 Session ＋ 寫入 audit_log
            result.fields = final_fields
            updated_result = validate_result(result, profile, confirmed_fields=confirmed_fields)
            order_id = f"ord_{uuid.uuid4().hex[:12]}"
            confirmed_at = _utc_now()
            signals_dump = [s.model_dump() for s in updated_result.system.injection_signals]

            conn.execute(
                "INSERT INTO confirmed_orders "
                "(id, session_id, profile_id, reviewer, final_fields_json, resolutions_json, accepted_missing_json, injection_signals_json, confirmed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    session_id,
                    profile.id,
                    clean_reviewer,
                    json.dumps(updated_result.fields, ensure_ascii=False),
                    json.dumps(applied_resolutions, ensure_ascii=False),
                    json.dumps(applied_missing, ensure_ascii=False),
                    json.dumps(signals_dump, ensure_ascii=False),
                    confirmed_at,
                ),
            )
            conn.execute(
                "UPDATE sessions SET status = 'CONFIRMED', latest_result_json = ?, updated_at = ?, confirmed_at = ? WHERE id = ?",
                (updated_result.model_dump_json(), confirmed_at, confirmed_at, session_id),
            )
            self._write_audit(
                conn,
                session_id,
                "SESSION_CONFIRMED",
                clean_reviewer,
                {
                    "order_id": order_id,
                    "resolved_conflicts": list(applied_resolutions.keys()),
                    "accepted_missing": list(applied_missing.keys()),
                    "injection_signals_count": len(signals_dump),
                },
            )
            audit_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM audit_log WHERE session_id = ?", (session_id,)
            ).fetchone()["cnt"]
            conn.execute("COMMIT")

        return {
            "order_id": order_id,
            "session_id": session_id,
            "profile_id": profile.id,
            "status": "CONFIRMED",
            "reviewer": clean_reviewer,
            "final_fields": updated_result.fields,
            "resolutions": applied_resolutions,
            "accepted_missing": applied_missing,
            "injection_signals": signals_dump,
            "confirmed_at": confirmed_at,
            "audit_trail_count": int(audit_cnt),
        }

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            sess = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not sess:
                return None
            msgs = [m.model_dump() for m in self._load_messages(conn, session_id)]
            order = conn.execute("SELECT * FROM confirmed_orders WHERE session_id = ?", (session_id,)).fetchone()
            audits = conn.execute(
                "SELECT id, action, actor, detail_json, created_at FROM audit_log WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()

        parsed = json.loads(sess["latest_result_json"]) if sess["latest_result_json"] else None
        confirmed_order = None
        if order:
            confirmed_order = {
                "order_id": order["id"],
                "reviewer": order["reviewer"],
                "final_fields": json.loads(order["final_fields_json"]),
                "resolutions": json.loads(order["resolutions_json"]),
                "accepted_missing": json.loads(order["accepted_missing_json"]),
                "injection_signals": json.loads(order["injection_signals_json"]),
                "confirmed_at": order["confirmed_at"],
            }
        return {
            "id": sess["id"],
            "profile_id": sess["profile_id"],
            "channel": sess["channel"],
            "external_user_hash": sess["external_user_hash"],
            "status": sess["status"],
            "created_at": sess["created_at"],
            "updated_at": sess["updated_at"],
            "confirmed_at": sess["confirmed_at"],
            "messages": msgs,
            "parse_result": parsed,
            "confirmed_order": confirmed_order,
            "audit_log": [
                {
                    "id": a["id"],
                    "action": a["action"],
                    "actor": a["actor"],
                    "detail": json.loads(a["detail_json"]),
                    "created_at": a["created_at"],
                }
                for a in audits
            ],
        }

    def list_sessions(self, limit: int = 50, channel: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if channel:
            clauses.append("s.channel = ?")
            params.append(channel)
        if status:
            clauses.append("s.status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT s.*, (SELECT COUNT(*) FROM session_messages m WHERE m.session_id = s.id) AS msg_count "
                f"FROM sessions s {where_sql} ORDER BY s.updated_at DESC LIMIT ?",
                params,
            ).fetchall()

        summaries: list[dict[str, Any]] = []
        for r in rows:
            parsed = json.loads(r["latest_result_json"]) if r["latest_result_json"] else None
            sys_part = (parsed or {}).get("system") or {}
            summaries.append({
                "id": r["id"],
                "profile_id": r["profile_id"],
                "channel": r["channel"],
                "external_user_hash": r["external_user_hash"],
                "status": r["status"],
                "message_count": int(r["msg_count"]),
                "conflict_count": len(sys_part.get("conflicts") or []),
                "missing_count": len(sys_part.get("missing_fields") or []),
                "injection_count": len(sys_part.get("injection_signals") or []),
                "attachment_count": len(sys_part.get("unparsed_attachments") or []),
                "data_completeness": sys_part.get("data_completeness", "0/0"),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "confirmed_at": r["confirmed_at"],
            })
        return summaries

    def record_webhook_event_if_new(self, webhook_event_id: str, event_type: str) -> bool:
        """原子性寫入 webhookEventId；若已存在回傳 False（冪等防重送）。"""
        with self._connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO webhook_events (webhook_event_id, event_type, received_at) VALUES (?, ?, ?)",
                    (webhook_event_id, event_type, _utc_now()),
                )
                conn.execute("COMMIT")
                return True
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                return False

    def update_webhook_event(self, webhook_event_id: str, session_id: str | None, summary: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE webhook_events SET session_id = ?, response_summary = ? WHERE webhook_event_id = ?",
                (session_id, summary, webhook_event_id),
            )

    def record_llm_usage(self, session_id: str | None, usage: LLMUsage) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO llm_usage_log (session_id, provider, model, input_tokens, output_tokens, cost_usd, day_utc, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    usage.provider,
                    usage.model,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cost_usd,
                    _utc_day(),
                    _utc_now(),
                ),
            )

    def get_daily_llm_spend(self, day_utc: str | None = None) -> float:
        day = day_utc or _utc_day()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM llm_usage_log WHERE day_utc = ?",
                (day,),
            ).fetchone()
            return round(float(row["total"] or 0.0), 8)
