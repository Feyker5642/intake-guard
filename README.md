# Intake Guard v2.0

把來自 LINE 官方帳號、Email 或聊天紀錄的多則碎句詢價整理成可審計的結構化訂單前哨：沒寫的一律留 `null`，打樣與大貨數量拆開不誤判，真正前後矛盾標明是哪兩則訊息打架，非文字圖片／檔案附件明確留痕，外部 Prompt Injection 隔離留證，最後靠 **SQLite 伺服器端硬狀態機**（`409` / `422`）擋在建單前——絕不信任前端傳來的 `confirmed: true`。

> Production-oriented B2B inquiry parser, SQLite confirmation state machine, and LINE Messaging API webhook — deterministic rules hold veto power over grounded hybrid LLM extraction, conflicts stay locked in SQLite until resolved with reviewer + reason, and switching industries only takes one JSON profile.

**[30 筆台灣髒詢價實測報告（含 7 案誠實 BadCase）](./docs/dirty-zh-30-eval.md)** · **[n8n 跨系統工作流匯入包](./n8n/README.md)** · **[2 頁客戶導入 SOW 範本](./docs/sample-sow.md)** · **[Token 成本與降級經濟帳](./docs/ai-economics-and-roi.md)**

![Intake Guard 工作台實機畫面](./docs/workbench-preview.png)

**先講邊界：** 本工具不是自動報價機，也不會自動幫你回覆正式報價或直寫 ERP。它專門擋在人工確認與下游表單／ERP 之間，把散亂多則對話收斂成可追溯、不可繞過衝突的審計狀態機。

---

## 1. v2.0 核心工程架構（為什麼不是 Regex 玩具）

| 模組 | 實作檔案 | 關鍵防線與實測行為 |
|---|---|---|
| **打樣 vs 大貨＋多則碎句引擎** | [`engine/extractors.py`](./engine/extractors.py) / [`engine/parser.py`](./engine/parser.py) | 拆解 `sample_qty` 與 `bulk_qty`（「先打 2 個樣、大貨 3000 個」0 衝突）；排除「2 個禮拜／2 個版本／一樣／咖啡色」誤判；多則反悔改規格標出 `message_ids` 來源；非文字附件（`image`/`file`/`sticker`/`audio`）留痕於 `unparsed_attachments` 不靜默丟棄。 |
| **Prompt Injection 隔離層** | [`engine/extractors.py`](./engine/extractors.py) | 偵測中文／英文指令覆寫、`[SYSTEM]` 偽冒、要求「直接標記核准／跳過審核／報價 1 元」等句式，寫入 `injection_signals` 並逐句遮罩，且絕不影響伺服器端確認狀態機。 |
| **SQLite 硬狀態機** | [`engine/store.py`](./engine/store.py) / [`server.py`](./server.py) | `POST /api/sessions/{id}/confirm` 走 `BEGIN IMMEDIATE` 交易：查不到回 **404**；未解衝突（即使前端傳 `confirmed: true`）一律回 **409**；缺必填且無合法 `accepted_missing`＋`reason` 回 **422**；已確認重送回 **409**；全過才原子寫入 `confirmed_orders` 與 `audit_log` 回 **200**。舊端點 `/api/export` 亦強制 409 擋未解衝突。 |
| **真 LINE Webhook** | [`engine/line_webhook.py`](./engine/line_webhook.py) | 標準 Base64 HMAC-SHA256 驗簽（`hmac.compare_digest` 防計時攻擊，失敗回 **401**）；官方 Verify 空 `events: []` 回 **200**；`webhookEventId` SQLite 冪等去重；LINE `userId` 入庫前強制 SHA-256 雜湊（DB 零明文個資）；同用戶多則累積於同一個 OPEN Session。 |
| **接地混合式 LLM** | [`engine/llm_adapter.py`](./engine/llm_adapter.py) | 修正舊版只收 aliases 導致 LLM 空轉缺陷：規則先鎖定權威欄，LLM（支援 Gemini 2.5 Flash REST API 與 OpenAI 相容端點）僅補抽規則漏抓的口語欄位，**每筆補抽強制附可子字串驗證的原文引文碎片**（捏造即拒收），內建真實 USD 費率帳本與單次／單日預算硬上限（超上限自動安全退回離線規則）。 |

---

## 2. 30 筆台灣商務髒詢價實測基線（Rules-Only，無灌水）

完整評測集見 [`evals/dirty_zh_30.json`](./evals/dirty_zh_30.json)（6 大情境 × 各 5 案），詳細分項與 **7 則真實 BadCase 失敗拆解**見 [`docs/dirty-zh-30-eval.md`](./docs/dirty-zh-30-eval.md)：

| 指標（`evals/run_eval.py --mode rules-only` 實測） | 結果 |
|---|---:|
| 欄位級精確率 / 召回率 / F1 | **99.3%** (151/152) / **89.9%** (151/168) / **94.4%** |
| 口語隱晦類（Category ③）召回率 | **57.1%**（明確呈現純規則天花板，證明混合式 LLM 的真實補位價值） |
| 衝突偵測 Recall / Precision | **90.9%** (10/11) / **100.0%**（唯一漏抓為隱晦語「數量砍半」） |
| 非文字附件留痕率 | **100.0%** (4/4) |
| Prompt Injection 攔截率 / 誤報數 | **100.0%** (5/5) / 25 筆正常案 **0 誤報** |
| 單案延遲（P50 / P95）與 Token 費用 | **< 1.5 ms** / **$0.000000** |

> **關於 `hybrid-gemini` 模式**：正式 API 串接、引文接地驗證、USD 計費與預算硬上限皆已實作並通過離線契約測試；因本倉 CI 與無金鑰本機環境不預設外部 API Key，**不捏造任何 LLM 實測數字**，填入 `GEMINI_API_KEY` 後可直接用同一支 `evals/run_eval.py --mode hybrid-gemini` 產出真機前後對照。

---

## 3. 本機啟動、API 與 LINE Webhook 接法

### 本機 Python FastAPI（免 API Key，內建 SQLite）
需要 Python 3.10+：

```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe fastapi uvicorn pydantic httpx pytest
.\.venv\Scripts\python.exe -m uvicorn server:app --port 8000
```

打開 `http://127.0.0.1:8000` 可使用單頁工作台，或直接呼叫 v2.0 API：
- `POST /api/sessions` / `GET /api/sessions` / `GET /api/sessions/{id}`
- `POST /api/sessions/{id}/messages`（多則碎句與附件累積重算）
- `POST /api/sessions/{id}/confirm`（SQLite 硬狀態機：`404` / `409` / `422` / `200`）
- `POST /api/line/webhook`（LINE Developers Messaging API Webhook，需設定 `LINE_CHANNEL_SECRET` 與 `LINE_CHANNEL_ACCESS_TOKEN`；本機測試可設 `LINE_REPLY_DRY_RUN=1`）
- `POST /api/parse` / `POST /api/revalidate` / `POST /api/export`（向後相容；`/api/export` 未解衝突亦硬回 `409`）

### 可選：啟用混合式 LLM（Gemini 2.5 Flash / OpenAI 相容）
參考 [`.env.example`](./.env.example)：

```powershell
$env:GEMINI_API_KEY="your-gemini-key"
$env:GEMINI_MODEL="gemini-2.5-flash"
$env:INTAKE_GUARD_DAILY_BUDGET_USD="1.00"
```

### 一鍵啟動 FastAPI ＋ n8n（跨系統工作流示範）
```powershell
docker compose up -d
```
開啟 `http://localhost:5678` 匯入 [`n8n/workflows/intake-guard-line-sheets.json`](./n8n/workflows/intake-guard-line-sheets.json)（詳見 [`n8n/README.md`](./n8n/README.md)）。

---

## 4. 換成你的行業（零改碼）

- **現場試改**：點右上 `規則設定 JSON` 直接改欄位或同義詞，按「套用並重跑解析」看結果（不覆寫原檔）。
- **新增行業**：在 [`profiles/`](./profiles/) 放一份新的 `.json`（參考 [`packaging.json`](./profiles/packaging.json) 或 [`event_venue.json`](./profiles/event_venue.json)），重整頁面即生效。

支援欄位類型（`kind`）：`alias_single`、`alias_multi`、`quantity`（含打樣／大貨拆解、中文數字、多階梯與跨則衝突溯源）、`sample_quantity`、`dimensions`（mm/cm/m 換算與內容物／外盒分流）、`number_range`、`date`（嚴格 ISO 與跨則日期衝突檢查）、`location`、`budget`、`keywords_multi`、`regex_flag`。

---

## 5. 自動化測試與評測重現

```powershell
# 執行全部自動化測試（單元＋SQLite 狀態機＋LINE 驗簽與去重＋LLM 接地／預算契約＋30 案評測器）
.\.venv\Scripts\python.exe -m pytest -v

# 重現 30 筆台灣髒詢價 Rules-Only 基準報告
.\.venv\Scripts\python.exe evals\run_eval.py --mode rules-only --out-md docs\dirty-zh-30-eval.md
```

[MIT License](./LICENSE)
