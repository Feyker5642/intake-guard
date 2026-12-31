"""LINE Messaging API 真實 Webhook 驗簽、去重與多則碎句彙整（v2.0）。
用途：實作標準 Base64 HMAC-SHA256 驗簽（防計時攻擊）、SHA-256 去識別 userId、webhookEventId 冪等去重、多則訊息 Session 累積與精簡 Reply API 回覆。
呼叫者：server.py（POST /api/line/webhook）、tests/test_v2_state_machine_and_line.py。
修改點：LINE Reply API URL 與訊息長度上限維護於此。
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
from typing import Any, Callable, Optional

import httpx

from engine.models import IntakeMessage, ParseResult, ProfileSpec
from engine.store import IntakeStore

LINE_REPLY_API_URL = "https://api.line.me/v2/bot/message/reply"
LINE_VERIFY_DUMMY_TOKENS = {
    "00000000000000000000000000000000",
    "ffffffffffffffffffffffffffffffff",
}


def compute_line_signature(raw_body: bytes, channel_secret: str) -> str:
    """依 LINE Messaging API 官方規範計算 Base64 HMAC-SHA256 簽章。"""
    digest = hmac.new(channel_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_line_signature(
    raw_body: bytes,
    signature_header: str | None,
    channel_secret: str | None,
) -> bool:
    """嚴格驗證 X-Line-Signature，使用 hmac.compare_digest 防止計時側信道攻擊。"""
    if not channel_secret or not signature_header:
        return False
    expected = compute_line_signature(raw_body, channel_secret)
    return hmac.compare_digest(expected, signature_header.strip())


def hash_line_user_id(user_id: str, salt: str = "") -> str:
    """LINE userId 入庫前一律以 SHA-256 去識別雜湊，絕不儲存明文個資。"""
    payload = f"{salt}:{user_id}".encode("utf-8") if salt else user_id.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _line_event_to_message(event: dict[str, Any]) -> IntakeMessage | None:
    msg = event.get("message")
    if not isinstance(msg, dict):
        return None
    raw_type = str(msg.get("type") or "unknown")
    known_types = {"text", "image", "file", "sticker", "audio", "video", "location"}
    msg_type = raw_type if raw_type in known_types else "unknown"

    ts_ms = event.get("timestamp")
    ts_iso = None
    if isinstance(ts_ms, (int, float)) and ts_ms > 0:
        ts_iso = (
            datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

    meta: dict[str, Any] = {}
    if msg_type == "file":
        for key in ("fileName", "fileSize"):
            if key in msg:
                meta[key] = msg[key]
    elif msg_type == "sticker":
        for key in ("packageId", "stickerId"):
            if key in msg:
                meta[key] = msg[key]
    elif msg_type == "image":
        if "contentProvider" in msg and isinstance(msg["contentProvider"], dict):
            meta["provider_type"] = msg["contentProvider"].get("type", "line")
    elif msg_type == "location":
        for key in ("title", "address"):
            if key in msg:
                meta[key] = msg[key]

    return IntakeMessage(
        id=str(msg.get("id") or ""),
        msg_type=msg_type,  # type: ignore[arg-type]
        text=str(msg.get("text") or "") if msg_type == "text" else "",
        ts=ts_iso,
        attachment_meta=meta,
    )


def format_line_reply(result: ParseResult, session_id: str) -> str:
    """整理適合 LINE 聊天室的精簡回覆（絕不外洩內部注入規則，也不代客確認訂單）。"""
    lines = [f"【詢價整理進度 {result.system.data_completeness}】"]
    if result.system.conflicts:
        conflict_desc = "、".join(f"{c.label}（{' / '.join(c.values)}）" for c in result.system.conflicts[:3])
        lines.append(f"偵測到規格前後不一致：{conflict_desc}，請確認以哪一項為準。")
    if result.system.missing_fields:
        missing_str = "、".join(result.system.missing_fields[:5])
        suffix = f" 等 {len(result.system.missing_fields)} 項" if len(result.system.missing_fields) > 5 else ""
        lines.append(f"尚缺項目：{missing_str}{suffix}，可直接分則補傳。")
    if result.system.unparsed_attachments:
        lines.append(f"已收到 {len(result.system.unparsed_attachments)} 則圖片／檔案，將由專員人工檢視。")
    if not result.system.conflicts and not result.system.missing_fields:
        lines.append("必要規格已齊全，已轉入專員人工覆核佇列，稍後由專員與您確認報價。")
    lines.append(f"單號參考：{session_id}")
    text = "\n".join(lines)
    return text[:490]


def send_line_reply(
    reply_token: str | None,
    reply_text: str,
    access_token: str | None,
    dry_run: bool = False,
    http_post: Callable[..., Any] = httpx.post,
) -> dict[str, Any]:
    """呼叫 LINE Reply API；若為官方驗證 dummy token、未設 token 或 dry_run 則安全跳過網路請求。"""
    if not reply_token or reply_token in LINE_VERIFY_DUMMY_TOKENS:
        return {"sent": False, "mode": "skipped_dummy_token", "text": reply_text}
    if dry_run or not access_token:
        return {"sent": False, "mode": "dry_run", "reply_token": reply_token, "text": reply_text}

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": reply_text}],
    }
    resp = http_post(LINE_REPLY_API_URL, headers=headers, json=payload, timeout=10.0)
    resp.raise_for_status()
    return {"sent": True, "mode": "live", "status_code": resp.status_code, "text": reply_text}


def process_line_webhook_payload(
    payload: dict[str, Any],
    store: IntakeStore,
    profile: ProfileSpec,
    parse_fn: Callable[[list[IntakeMessage], ProfileSpec], ParseResult],
    access_token: str | None = None,
    dry_run: bool = False,
    user_hash_salt: str = "",
    reply_sender: Optional[Callable[[str | None, str], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """處理已通過 HMAC 驗簽的 LINE Webhook payload。"""
    events = payload.get("events")
    if not isinstance(events, list):
        raise ValueError("Webhook payload 缺少 events 陣列")

    # 官方 LINE Developers Console Verify 測試會送空 events: []
    if len(events) == 0:
        return {
            "status": "ok",
            "verified": True,
            "processed": 0,
            "deduplicated": 0,
            "session_ids": [],
            "replies": [],
        }

    processed = 0
    deduplicated = 0
    session_ids: list[str] = []
    replies: list[dict[str, Any]] = []

    for idx, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type") or "unknown")
        msg_obj = event.get("message") if isinstance(event.get("message"), dict) else {}
        event_id = str(event.get("webhookEventId") or msg_obj.get("id") or f"evt_{event.get('timestamp', idx)}_{idx}")

        if not store.record_webhook_event_if_new(event_id, event_type):
            deduplicated += 1
            continue

        if event_type != "message":
            store.update_webhook_event(event_id, None, f"ignored:{event_type}")
            continue

        intake_msg = _line_event_to_message(event)
        if intake_msg is None:
            store.update_webhook_event(event_id, None, "ignored:no_message")
            continue

        source = event.get("source") if isinstance(event.get("source"), dict) else {}
        raw_user_id = str(source.get("userId") or source.get("groupId") or source.get("roomId") or "anonymous")
        user_hash = hash_line_user_id(raw_user_id, salt=user_hash_salt)

        sess_id = store.find_open_line_session(user_hash, profile.id)
        if sess_id is None:
            created = store.create_session(
                profile=profile,
                channel="line",
                external_user_hash=user_hash,
                initial_messages=[intake_msg],
                parse_fn=parse_fn,
                actor="line_webhook",
            )
            sess_id = created["id"]
            sess_data = created
        else:
            sess_data = store.append_messages(
                session_id=sess_id,
                messages=[intake_msg],
                profile=profile,
                parse_fn=parse_fn,
                webhook_event_id=event_id,
                actor="line_webhook",
            )

        parse_result = ParseResult.model_validate(sess_data["parse_result"])
        reply_text = format_line_reply(parse_result, sess_id)
        reply_token = event.get("replyToken")

        if reply_sender is not None:
            reply_info = reply_sender(reply_token, reply_text)
        else:
            reply_info = send_line_reply(reply_token, reply_text, access_token=access_token, dry_run=dry_run)

        store.update_webhook_event(event_id, sess_id, f"processed:{reply_info.get('mode', 'ok')}")
        processed += 1
        if sess_id not in session_ids:
            session_ids.append(sess_id)
        replies.append({"session_id": sess_id, "event_id": event_id, **reply_info})

    return {
        "status": "ok",
        "verified": False,
        "processed": processed,
        "deduplicated": deduplicated,
        "session_ids": session_ids,
        "replies": replies,
    }
