# Intake Guard

把來自 LINE、Email 或電話紀錄的碎句詢價整理成乾淨欄位：沒寫的一律留 `null`，前後矛盾絕不代選，原文夾帶提示注入直接隔離，缺漏自動組好一段可以貼回給客戶的追問。

> Offline-first B2B inquiry parser and follow-up workbench — deterministic rules hold veto power over LLM output, conflicts stay unresolved for humans, and switching industries only takes one JSON profile.

**先講清楚：** 如果你要會自動算價錢、直寫 ERP／CRM、或自動幫你回客戶 LINE 的系統，直接關掉這頁就好。這支只擋在報價單前面把散亂需求理乾淨，人工確認前會鎖死 JSON / CSV 匯出。

---

## 跑起來看

需要 Python 3.10+（無 API Key 即可跑完整離線規則底座）：

```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe fastapi uvicorn pydantic httpx pytest
.\.venv\Scripts\python.exe -m uvicorn server:app --port 8000
```

打開 `http://127.0.0.1:8000`，畫面內建兩套行業範例（包裝印刷／活動場地）與 4 筆測資——包含「LINE 碎句缺漏」、「規格衝突不代猜」與「提示注入攻擊被隔離」。改動原文會立刻作廢舊解析；改任何欄位都會撤銷人工確認鎖。

### 可選：接上 LLM（規則層仍握最終否決權）

設定環境變數後會自動切換為「LLM 讀懂＋規則裁判」；未設金鑰或設 `INTAKE_GUARD_FORCE_OFFLINE=1` 則全離線運作：

```powershell
$env:OPENAI_API_KEY="sk-..."
$env:OPENAI_BASE_URL="https://api.openai.com/v1"   # 可改 DeepSeek 或本機 Ollama
$env:OPENAI_MODEL="gpt-4o-mini"
```

---

## 換成你的行業

不用改 Python 程式碼：

- **現場試改**：點右上 `規則設定 JSON` 直接改欄位或同義詞，按「套用並重跑解析」看結果（不覆寫原檔）。
- **新增行業**：在 [`profiles/`](./profiles/) 放一份新的 `.json`（參考 [`packaging.json`](./profiles/packaging.json) 或 [`event_venue.json`](./profiles/event_venue.json)），重整頁面就會出現在頂部切換列。

支援的欄位類型（`kind`）：`alias_single`、`alias_multi`、`quantity`（含中文數字與衝突偵測）、`dimensions`（mm/cm/m 換算與內容物／外盒分流）、`number_range`、`date`（嚴格 ISO 檢查）、`location`、`budget`、`keywords_multi`、`regex_flag`。

---

## 測試

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

[MIT License](./LICENSE)
