# Intake Guard × n8n 跨系統工作流接法

這份目錄示範如何把 `Intake Guard` 接進 **n8n**，處理來自 LINE OA、表單或 Email 的進件，同時守住三條防呆底線：

1. **API 掛掉或逾時絕不靜默丟單**：`HTTP Request` 節點開啟 `continueErrorOutput`，失敗直接走降級告警分支保留原文。
2. **缺漏／衝突／注入絕不代答**：不齊全時只產出「給業務貼回客戶的禮貌追問草稿」，**絕不自動回覆客戶**。
3. **資料齊全仍要人工核對**：寫進審核佇列時狀態固定標為 `PENDING_HUMAN_CONFIRM`，不直接報價、不直寫 ERP。

---

## 流程架構圖

```mermaid
flowchart LR
  IN["Webhook 收件<br/>(LINE OA / 表單)"] --> NORM["正規化來件欄位"]
  NORM --> API["呼叫 Intake Guard<br/>POST /api/parse"]
  API -- "HTTP 錯誤 / 逾時" --> FALLBACK["降級防丟單告警<br/>保留原文通知業務"]
  API -- "200 OK" --> CHECK{"必填齊全且<br/>0 衝突 / 0 注入？"}
  CHECK -- "是" --> OK["組裝待審核寫表列<br/>(接 Google Sheets + 內部 LINE/Slack)"]
  CHECK -- "否" --> FOLLOW["組裝追問草稿與內部提醒<br/>(人工確認後再貼給客戶)"]
```

---

## 5 步驟本機啟用（免付費 API Key）

1. 在專案根目錄啟動 Intake Guard 與 n8n：
   ```powershell
   docker compose up -d
   ```
2. 瀏覽器開啟 `http://localhost:5678` 完成本機 n8n 初始化。
3. 點右上角 `... → Import from File`，匯入 [`workflows/intake-guard-line-sheets.json`](./workflows/intake-guard-line-sheets.json)。
4. 流程已內建 `pinData` 虛構測試訊息，不須設定任何外部憑證即可點 **Test workflow** 跑完「呼叫 Intake Guard → 判定缺漏 → 產出追問草稿」整條路徑。
5. 若要接上公司實際工具，只要在末端兩個節點後接上官方的 **Google Sheets（Append Row）** 與 **LINE Messaging API / Slack（只發內部業務群組）** 節點並填入自家憑證即可。

---

## 邊界與未驗證項

- 本流程檔採 **零憑證預設**，不含任何真實 LINE Channel Token 或 Google Sheets ID。
- 若改開 LLM 輔助模式（在 `.env` 設定 `OPENAI_API_KEY`），當外部模型超時或額度耗盡時，`Intake Guard` 後端本身會自動退回離線規則引擎，n8n 外層則再加一層 HTTP 異常防丟單告警。
- 尚未經高併發壓測；高流量場景建議在 Webhook 與 API 之間加佇列（Queue）與重複訊息去重鍵（Idempotency Key）。
