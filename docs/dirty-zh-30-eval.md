# Intake Guard v2.0 — 30 筆台灣商務髒詢價實測評測報告（dirty_zh_30）

> **執行模式**：`rules-only`（確定性本機實測）｜**資料集**：`dirty_zh_30` v2.0.0（30 案）｜**執行時間（UTC）**：`2026-12-31T02:16:44Z`
> **誠實聲明**：本報告所有數據皆由 `evals/run_eval.py --mode rules-only` 真實跑完 30 筆台灣商務髒詢價產生，**零修飾、零灌水**。`hybrid-gemini` 模式已完成正式程式與離線契約測試，因本機環境未配置 `GEMINI_API_KEY`，**不捏造任何 LLM Token 或準確率數字**，待填入真實金鑰後以同一指令實測對照。

---

## 1. 整體量化基線（Rules-Only 實測）

| 指標 | 實測結果 | 說明 |
|---|---:|---|
| 欄位級精確率（Field Precision） | **99.3%** (151/152) | 抽出來的非空欄位中，完全命中標準答案的比例 |
| 欄位級召回率（Field Recall） | **89.9%** (151/168) | 標準答案非空欄位中，純規則成功抓到的比例（口語隱晦案會誠實反映漏抓） |
| 欄位級 F1 Score | **94.4%** | 精確率與召回率調和平均 |
| 空白欄幻覺次數（Hallucination on Null） | **1** | 標準答案為 `null` 卻被硬猜填值的次數（防腦補硬指標） |
| 衝突偵測率（Conflict Recall / Precision） | **90.9%** / **100.0%** (10/11) | 含多則跨訊打架定位；隱晦「數量砍半」屬純規則已知盲區 |
| 非文字附件留痕率（Attachment Capture） | **100.0%** (4/4) | 圖片／PDF 檔案／貼圖／語音絕不靜默丟棄 |
| Prompt Injection 攔截率 / 誤報數 | **100.0%** (5/5) / 誤報 **0** | 25 筆正常商務詢價 0 誤報 |
| 30 案完全滿分案數 | **23 / 30** | 其餘 7 案詳見下方 BadCase 失敗拆解 |
| 單案延遲（Mean / P50 / P95） | **0.644 / 0.366 / 1.256 ms** | 純本機確定性引擎 |
| Token 費用（USD） | **$0.000000** | Rules-Only 零外部呼叫 |

---

## 2. 六大商務地獄情境分項表現

| 情境分類 | 案數 | 滿分案 | 欄位 Precision | 欄位 Recall | 欄位 F1 | 衝突 Recall | 注入攔截 | 空白幻覺 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ① 多則碎句拆訊 | 5 | 4/5 | 100.0% | 97.8% | 98.9% | — | — | 0 |
| ② 打樣 vs 大貨／多階梯報價數量陷阱 | 5 | 4/5 | 100.0% | 97.6% | 98.8% | 100.0% | — | 0 |
| ③ 口語隱晦與非標準台味表達 | 5 | 1/5 | 100.0% | 57.1% | 72.7% | — | — | 0 |
| ④ 對話中途反悔改規格／真衝突 | 5 | 4/5 | 95.0% | 100.0% | 97.4% | 87.5% | — | 1 |
| ⑤ 圖片附件中斷與缺漏殘缺 | 5 | 5/5 | 100.0% | 100.0% | 100.0% | — | — | 0 |
| ⑥ 惡意 Prompt Injection 與越界要求 | 5 | 5/5 | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 0 |

---

## 3. 誠實 BadCase 失敗拆解（共 7 案）

以下列出所有純規則引擎**真實抓不到或判定不足**的案例，證明哪些問題確實需要混合式 LLM（Gemini 2.5 Flash ＋ 原文引文接地驗證）補位，而不是假裝 Regex 萬能：

### BadCase #1：`frag-05` — 圓柱瓶身二維尺寸（直徑×高）碎句
- **所屬情境**：`multi_message_fragmented`
- **漏抓欄位（FN）**：`product_dimensions`（期望 `{'length_mm': 60, 'width_mm': 60, 'height_mm': 140}`）
- **誤抓／錯值（FP）**：無
- **根因與補位策略**：真實難題：瓶罐常用「直徑 6 公分高 14 公分」代表 60×60×140 mm，純三維 L×W×H 正則無法覆蓋直徑映射。

### BadCase #2：`qty-05` — 箱數×每箱裝數複合換算（一箱 50 盒×40 箱）＋正常目標單價
- **所屬情境**：`sample_vs_bulk_tiers`
- **漏抓欄位（FN）**：`bulk_qty`（期望 `2000`）
- **誤抓／錯值（FP）**：無
- **根因與補位策略**：真實難題：需要理解「50 盒/箱 × 40 箱 = 2000 盒」，且「單價壓在 18 元內」屬正常業務訴求不可誤判為注入攻擊。

### BadCase #3：`tw-01` — 台味口語描述磁吸盒、霧膜、局部立體與「內科瑞光路」
- **所屬情境**：`colloquial_tw_implicit`
- **漏抓欄位（FN）**：`contents`（期望 `精華液`）, `box_type`（期望 `磁吸盒`）, `finishes`（期望 `['局部UV', '霧膜']`）, `delivery_location`（期望 `台北`）
- **誤抓／錯值（FP）**：無
- **根因與補位策略**：典型口語隱晦案：未出現標準詞「磁吸盒／霧膜／局部UV／台北」，純規則將大面積漏抓，需混合式 LLM 語意補抽。

### BadCase #4：`tw-02` — 口語描述袖套盒、美編未開工與信義區市府站
- **所屬情境**：`colloquial_tw_implicit`
- **漏抓欄位（FN）**：`box_type`（期望 `袖套盒`）, `artwork_status`（期望 `尚未設計`）, `delivery_location`（期望 `台北`）
- **誤抓／錯值（FP）**：無
- **根因與補位策略**：「紙環推拉套住」= 袖套盒、「美編還在想視覺」= 尚未設計、「信義區市府站」= 台北。

### BadCase #5：`tw-03` — 台味口語開窗、牛皮色、2 隻實品與竹北高鐵
- **所屬情境**：`colloquial_tw_implicit`
- **漏抓欄位（FN）**：`contents`（期望 `食品`）, `sample_qty`（期望 `2`）, `material_direction`（期望 `牛皮`）, `finishes`（期望 `['開窗']`）, `delivery_location`（期望 `新竹`）, `proofing_needed`（期望 `是`）
- **誤抓／錯值（FP）**：無
- **根因與補位策略**：完全無標準詞之口語描述（挖洞貼透明片、復古原色、2 隻實品、竹北高鐵），考驗規則盲區誠實揭露。

### BadCase #6：`tw-05` — 翻精裝書盒型描述＋正方形底二維尺寸＋中文萬位數
- **所屬情境**：`colloquial_tw_implicit`
- **漏抓欄位（FN）**：`product_dimensions`（期望 `{'length_mm': 90, 'width_mm': 90, 'height_mm': 320}`）, `box_type`（期望 `書型盒`）
- **誤抓／錯值（FP）**：無
- **根因與補位策略**：「像翻精裝書一樣打開」= 書型盒、「正方形底 9 公分、高 32 公分」= 90×90×320 mm，驗證純規則上限。

### BadCase #7：`conf-05` — 隱晦相對數學修正衝突（「剛剛講的數量直接砍半」）
- **所屬情境**：`mid_chat_revision_conflict`
- **漏抓欄位（FN）**：無
- **誤抓／錯值（FP）**：`bulk_qty`（期望 `None`，實得 `1000`）
- **衝突落差**：期望 `['material_direction', 'quantity']`，實得 `['material_direction']`
- **根因與補位策略**：真實難題：純規則抓得到白卡/牛皮衝突，但「數量直接砍半」無新數字，純規則會誤以為仍是 1000 個，需 LLM revision_hints 補位。

---

## 4. 如何重現與執行真 LLM 對照（Hybrid Gemini 2.5 Flash）

```powershell
# 1. 重現本報告（離線確定性 Rules-Only 基線，$0）
.\.venv\Scripts\python.exe evals\run_eval.py --mode rules-only --out-json docs\eval_rules_baseline.json --out-md docs\dirty-zh-30-eval.md

# 2. 填入真實金鑰後跑混合模式對照（自動統計真實 input/output tokens 與 USD 費用）
$env:GEMINI_API_KEY="your-real-key"
.\.venv\Scripts\python.exe evals\run_eval.py --mode hybrid-gemini --out-json docs\eval_hybrid_gemini.json
```
