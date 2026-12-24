"""設定檔載入與安全驗證器。
用途：從 profiles/*.json 讀取行業設定檔，或即時驗證前端傳入的自訂 Profile JSON。
呼叫者：server.py、engine/parser.py、tests/*。
修改點：若需變更預設設定檔目錄，可調整 DEFAULT_PROFILES_DIR。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from engine.models import ProfileSpec

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"
SAFE_ID_RE = re.compile(r"^[a-z0-9_-]{1,48}$")


def list_profiles(profiles_dir: Path = DEFAULT_PROFILES_DIR) -> list[ProfileSpec]:
    """掃描目錄內所有合法的 *.json 設定檔；若含 packaging 則置於首位以便示範。"""
    if not profiles_dir.exists():
        return []
    specs: list[ProfileSpec] = []
    for path in sorted(profiles_dir.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        specs.append(ProfileSpec.model_validate(raw))
    specs.sort(key=lambda s: (0 if s.id == "packaging" else 1, s.id))
    return specs


def load_profile(profile_id: str, profiles_dir: Path = DEFAULT_PROFILES_DIR) -> ProfileSpec:
    """依安全 ID 載入單一設定檔，防止路徑遍歷。"""
    if not SAFE_ID_RE.fullmatch(profile_id):
        raise ValueError(f"不合法的設定檔 ID：{profile_id}")
    path = profiles_dir / f"{profile_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"找不到設定檔：{profile_id}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return ProfileSpec.model_validate(raw)


def parse_custom_profile(payload: dict[str, Any]) -> ProfileSpec:
    """驗證前端即時編輯或 API 傳入的自訂 Profile，不寫入硬碟。"""
    spec = ProfileSpec.model_validate(payload)
    if not spec.fields:
        raise ValueError("Profile 至少必須定義 1 個欄位")
    return spec
