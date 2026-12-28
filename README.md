# Intake Guard

把來自 LINE、Email 或電話紀錄的碎句詢價整理成乾淨欄位：沒寫的一律留 `null`，前後矛盾絕不代選，原文夾帶提示注入直接隔離，缺漏自動組好一段可以貼回給客戶的追問。

> Offline-first B2B inquiry parser and follow-up workbench — deterministic rules hold veto power over LLM output, conflicts stay unresolved for humans, and switching industries only takes one JSON profile.

**[免安裝線上試玩（純瀏覽器 0 上傳）](https://feyker.dev/tools/intake-guard/)** · **[n8n 跨系統工作流匯入包](./n8n/README.md)** · **[2 頁客戶導入 SOW 範本](./docs/sample-sow.md)** · **[Token 成本與降級經濟帳](./docs/ai-economics-and-roi.md)**

![Intake Guard 工作台實機畫面](./docs/workbench-preview.png)

**先講清楚：** 如果你要會自動算價錢、直寫 ERP／CRM、或自動幫你回客戶 LINE 的系統，直接關掉這頁就好。這支只擋在報價單前面把散亂需求理乾淨，人工確認前會以 `HTTP 403` 鎖死 JSON / CSV 匯出。

---

## 1. 直接在瀏覽器玩，或本機跑 FastAPI＋n8n

### 免安裝試玩
直接開啟 **[feyker.dev/tools/intake-guard/](https://feyker.dev/tools/intake-guard/)**（純瀏覽器確定性規則引擎，0 bytes 上傳，內建包裝印刷／活動場地兩套設定檔與 8 筆示範測資；沒勾確認直接點匯出即可實測 403 攔截）。

### 本機 Python FastAPI（免 API Key）
需要 Python 3.10+：

```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe fastapi uvicorn pydantic httpx pytest
.\.venv\Scripts\python.exe -m uvicorn server:app --port 8000
```

打開 `http://127.0.0.1:8000`。改動原文會立刻作廢舊解析；改任何欄位都會撤銷人工確認鎖。

### 一鍵啟動 FastAPI ＋ n8n（跨系統工作流示範）
```powershell
docker compose up -d
```
開啟 `http://localhost:5678` 匯入 [`n8n/workflows/intake-guard-line-sheets.json`](./n8n/workflows/intake-guard-line-sheets.json)（內建免憑證 `pinData` 測試來件，API 異常自動走降級告警防丟單，詳見 [`n8n/README.md`](./n8n/README.md)）。

### 可選：接上 LLM（規則層仍握最終否決權）
設定環境變數後會自動切換為「LLM 讀懂＋規則裁判」；未設金鑰、API 逾時或設 `INTAKE_GUARD_FORCE_OFFLINE=1` 則全離線運作（成本與降級條件見 [`docs/ai-economics-and-roi.md`](./docs/ai-economics-and-roi.md)）：

```powershell
$env:OPENAI_API_KEY="sk-..."
$env:OPENAI_BASE_URL="https://api.openai.com/v1"   # 可改 DeepSeek 或地端 Ollama
$env:OPENAI_MODEL="gpt-4o-mini"
```

---

## 2. 換成你的行業（零改碼）

- **現場試改**：點右上 `規則設定 JSON` 直接改欄位或同義詞，按「套用並重跑解析」看結果（不覆寫原檔）。
- **新增行業**：在 [`profiles/`](./profiles/) 放一份新的 `.json`（參考 [`packaging.json`](./profiles/packaging.json) 或 [`event_venue.json`](./profiles/event_venue.json)），重整頁面就會出現在頂部切換列。

支援欄位類型（`kind`）：`alias_single`、`alias_multi`、`quantity`（含中文數字與衝突偵測）、`dimensions`（mm/cm/m 換算與內容物／外盒分流）、`number_range`、`date`（嚴格 ISO 檢查）、`location`、`budget`、`keywords_multi`、`regex_flag`。

---

## 3. 商業導入文件與測試

- **導入規格與驗收邊界**：[`docs/sample-sow.md`](./docs/sample-sow.md)（2 頁 SOW、In/Out of Scope、WBS、5 條驗收標準與 PoC 停損條件）
- **Token 經濟帳與降級策略**：[`docs/ai-economics-and-roi.md`](./docs/ai-economics-and-roi.md)（純規則 `$0` vs. 輕量 LLM 月費試算與「何時不該開 LLM」矩陣）
- **自動化回歸測試（CI 綠燈）**：

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

[MIT License](./LICENSE)
