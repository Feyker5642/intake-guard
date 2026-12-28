"""n8n 跨系統工作流匯入檔與商用交付文件契約測試。"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_FILE = ROOT / "n8n" / "workflows" / "intake-guard-line-sheets.json"
COMPOSE_FILE = ROOT / "compose.yaml"


def test_n8n_workflow_json_structure_and_error_fallback():
    data = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
    nodes = data.get("nodes", [])
    conns = data.get("connections", {})
    assert len(nodes) >= 6, "工作流節點數異常偏少"

    names = {n["name"] for n in nodes}
    assert len(names) == len(nodes), "n8n 節點名稱不得重複"

    # 驗證每條連線目標皆存在於節點清單
    for src, channels in conns.items():
        assert src in names, f"連線起點不存在：{src}"
        for branch_list in channels.get("main", []):
            for edge in branch_list:
                assert edge["node"] in names, f"連線目標不存在：{edge['node']}"

    # 必備防呆：HTTP Request 必須開啟失敗分支（continueErrorOutput）防靜默丟單
    http_nodes = [n for n in nodes if n.get("type") == "n8n-nodes-base.httpRequest"]
    assert len(http_nodes) == 1
    assert http_nodes[0].get("onError") == "continueErrorOutput"
    http_outputs = conns[http_nodes[0]["name"]]["main"]
    assert len(http_outputs) == 2 and http_outputs[1], "HTTP 節點必須接上降級告警錯誤分支"

    # 零機密洩漏檢核
    raw = WORKFLOW_FILE.read_text(encoding="utf-8")
    assert not re.search(r"sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}", raw), "不得硬寫 API 金鑰"
    assert "pinData" in data and data["pinData"], "應內建免憑證虛構 pinData 供一鍵測試"


def test_compose_and_commercial_docs_present():
    compose = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "intake-guard:" in compose and "n8n:" in compose
    assert "INTAKE_GUARD_FORCE_OFFLINE" in compose

    for rel in ("n8n/README.md", "docs/sample-sow.md", "docs/ai-economics-and-roi.md", "Dockerfile"):
        p = ROOT / rel
        assert p.exists() and p.stat().st_size > 200, f"缺少或內容過短：{rel}"
