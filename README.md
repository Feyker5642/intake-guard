# Intake Guard

**B2B 散亂詢價／需求文字的「防腦補」結構化整理與一鍵追問層。**  
*An offline-first, anti-hallucination structured intake parser and customer follow-up layer for messy B2B inquiries.*

---

## 它解決什麼問題

業務與接單窗口每天都會收到來自 LINE、Email、電話紀錄的碎句需求——資訊缺漏、前後矛盾、單位混雜，甚至夾帶不合理的要求。直接丟給一般 LLM 自動整理，最常踩到四種坑：把沒寫的規格自己腦補、遇到兩個矛盾數字偷選第一個、把內容物尺寸誤填成外盒尺寸、或被原文裡的惡意指令帶偏。

**Intake Guard** 站在 ERP／報價單前面，提供一層透明可核對的防呆關卡：

- **設定檔驅動（Profile-Driven）**：把行業欄位、同義詞、否定句過濾與追問句型抽成 `profiles/*.json`。內建 `包裝印刷詢價` 與 `活動場地詢價` 兩套完整範例，換 1 份 JSON 就能切到別的行業。
- **100% 離線免金鑰必通**：底座是確定性規則引擎（中文數字、mm/cm/m 單位換算、矛盾不代選、ISO 日期驗證、提示注入隔離）。設定 `OPENAI_API_KEY`（支援相容 `OPENAI_BASE_URL`）後自動升級為「LLM 讀懂＋規則否決裁判」。
- **硬把關與人工確認鎖**：沒寫一律 `null`、改原文立即作廢舊結果、改任何欄位立即撤銷人工總確認、未經人工確認前後端雙重鎖死 JSON / CSV 匯出。
- **一鍵複製禮貌追問訊息**：自動將缺漏與衝突項目組裝成可直接貼回 LINE／Email 的追問句。

## 為什麼比企業級 RFQ SaaS 更輕便、更安全

| 比較項目 | 大型 RFQ / AI 接單 SaaS | Intake Guard |
|---|---|---|
| 執行環境與資料邊界 | 客戶詢價原文送往第三方雲端 | **本機單機即可離線執行**，無須外部金鑰與網路 |
| 幻覺與衝突風險 | 依賴黑盒提示詞，難以阻止腦補 | **確定性規則握有最終否決權**，衝突一律清空不代選 |
| 導入與客製成本 | 綁定特定表單或專有後台 | **改 1 份 JSON 設定檔即可換行業**，抽屜內 30 秒試跑 |
| 依賴與維護稅 | 龐大微服務與外部 CDN | 僅 `FastAPI + Uvicorn + Pydantic + httpx`，**零外部 CDN** |

## 故意不做什麼（邊界宣告）

- **不做自動報價與金額試算**：輸出一律標註「非正式報價」。
- **不直連寫入 ERP / CRM**：僅負責在人工審核後產出乾淨的 JSON / CSV 交接檔。
- **不自動對外發信／自動回 LINE**：追問訊息採「一鍵複製」，由真人看過再送出。

---

## 30 秒本機啟動

需要 Python 3.10+（推薦使用 [`uv`](https://docs.astral.sh/uv/)）：

```powershell
cd intake-guard
uv venv .venv
uv pip install --python .venv\Scripts\python.exe fastapi uvicorn pydantic httpx pytest
.\.venv\Scripts\python.exe -m uvicorn server:app --port 8000
```

打開瀏覽器前往 `http://127.0.0.1:8000`，即可直接點選 4 顆示範案例（碎句缺漏、規格衝突不代猜、混合單位＋中文數字、提示注入攻擊攔截）與頂部行業切換。

### 可選：啟用 LLM 加強層（仍受規則層否決裁判）

將 `.env.example` 複製為 `.env` 或設定環境變數（勿將金鑰提交至版本庫）：

```powershell
$env:OPENAI_API_KEY="sk-..."
$env:OPENAI_BASE_URL="https://api.openai.com/v1"   # 可改為 DeepSeek 或本機 Ollama
$env:OPENAI_MODEL="gpt-4o-mini"
```

未設定金鑰、或設定 `INTAKE_GUARD_FORCE_OFFLINE=1` 時，系統一律純離線運作。

---

## 如何自訂自己的行業規則（30 秒上手）

1. **在瀏覽器即時試跑**：點擊右上角 `規則設定 JSON`，直接修改或新增一個欄位後按 `套用並重跑解析`（不會寫壞伺服器檔案）。
2. **長期新增行業**：在 `profiles/` 目錄新增 `<industry_id>.json`（參考 `profiles/packaging.json` 與 `profiles/event_venue.json`），重新整理頁面即自動出現在頂部切換列。

支援的宣告式欄位類型（`kind`）：
`alias_single`（單選同義詞＋互斥衝突）、`alias_multi`（多選＋未決排除）、`quantity`（數字＋中文數字＋衝突）、`dimensions`（多單位換算 mm＋主副歸屬分流）、`number_range`、`date`（嚴格 ISO 驗證）、`location`、`budget`、`keywords_multi`、`regex_flag`。

## 執行自動化測試

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## License

MIT — 詳見 [LICENSE](LICENSE)。
