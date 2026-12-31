/* Intake Guard 前端工作台控制邏輯
 * 用途：驅動行業設定檔切換、範例載入、防過期作廢、行內修正、原文定位、確認解鎖與匯出。
 * 呼叫者：static/index.html。
 * 修改點：API 路徑對應 server.py（/api/health、/api/profiles、/api/parse、/api/revalidate、/api/export）。
 */
"use strict";

const state = {
  profiles: [],
  activeProfileId: "packaging",
  customProfile: null,
  activeDemoId: null,
  result: null,
  confirmedFields: new Set(),
  isStale: false,
  isConfirmed: false,
  llmConfigured: false,
};

const $ = (id) => document.getElementById(id);
const DRAFT_KEY_PREFIX = "intake_guard_draft_";

function activeProfile() {
  if (state.customProfile) return state.customProfile;
  return state.profiles.find((p) => p.id === state.activeProfileId) || state.profiles[0];
}

function showToast(message) {
  const el = $("toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { el.hidden = true; }, 2200);
}

async function apiJson(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({ detail: resp.statusText }));
    throw new Error(err.detail || "請求失敗");
  }
  return resp.json();
}

function renderProfileSwitcher() {
  const host = $("profileSwitcher");
  host.innerHTML = "";
  for (const p of state.profiles) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "profile-tab";
    btn.textContent = p.name;
    btn.setAttribute("aria-pressed", String(p.id === state.activeProfileId));
    btn.addEventListener("click", () => selectProfile(p.id));
    host.appendChild(btn);
  }
  if (state.customProfile) {
    const tag = document.createElement("span");
    tag.className = "profile-custom-tag";
    tag.textContent = "自訂規則生效中";
    host.appendChild(tag);
  }
}

function renderDemoCases() {
  const profile = activeProfile();
  $("profileSubtitle").textContent = profile.subtitle || "";
  const grid = $("demoGrid");
  grid.innerHTML = "";
  for (const item of profile.demo_cases || []) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `demo-btn${item.tag.includes("攔截") ? " is-danger" : ""}`;
    btn.setAttribute("aria-current", String(state.activeDemoId === item.id));
    btn.innerHTML = `<span class="demo-tag">${escapeHtml(item.tag)}</span><span class="demo-title">${escapeHtml(item.title)}</span>`;
    btn.addEventListener("click", () => {
      state.activeDemoId = item.id;
      $("rawInput").value = item.text;
      saveDraft(item.text);
      renderDemoCases();
      runParse();
    });
    grid.appendChild(btn);
  }
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function saveDraft(text) {
  try { localStorage.setItem(DRAFT_KEY_PREFIX + state.activeProfileId, text); } catch (_) {}
}

function loadDraft(profileId) {
  try { return localStorage.getItem(DRAFT_KEY_PREFIX + profileId); } catch (_) { return null; }
}

function revokeConfirmation() {
  state.isConfirmed = false;
  $("confirmCheckbox").checked = false;
  updateGateState();
}

function markStale(stale) {
  state.isStale = stale;
  $("staleBanner").hidden = !stale;
  $("tableWrap").classList.toggle("is-stale", stale);
  if (stale) revokeConfirmation();
  updateGateState();
}

function updateGateState() {
  const canConfirm = Boolean(state.result && !state.isStale);
  $("confirmCheckbox").disabled = !canConfirm;
  const unlocked = canConfirm && state.isConfirmed;
  $("exportJsonBtn").disabled = !unlocked;
  $("exportCsvBtn").disabled = !unlocked;
  $("gateBar").classList.toggle("is-confirmed", unlocked);
}

async function selectProfile(profileId) {
  state.activeProfileId = profileId;
  state.customProfile = null;
  state.activeDemoId = null;
  state.result = null;
  state.confirmedFields.clear();
  renderProfileSwitcher();
  renderDemoCases();

  const profile = activeProfile();
  const draft = loadDraft(profileId);
  if (draft && draft.trim()) {
    $("rawInput").value = draft;
  } else if (profile.demo_cases && profile.demo_cases.length) {
    state.activeDemoId = profile.demo_cases[0].id;
    $("rawInput").value = profile.demo_cases[0].text;
    renderDemoCases();
  } else {
    $("rawInput").value = "";
  }
  if ($("rawInput").value.trim()) await runParse();
}

async function runParse() {
  const text = $("rawInput").value.trim();
  if (!text) {
    showToast("請先輸入或載入客戶原文");
    return;
  }
  const btn = $("parseBtn");
  btn.disabled = true;
  btn.textContent = "解析中…";
  try {
    const result = await apiJson("/api/parse", {
      method: "POST",
      body: JSON.stringify({
        profile_id: state.activeProfileId,
        text,
        force_offline: $("forceOfflineCheck").checked,
        custom_profile: state.customProfile,
      }),
    });
    state.result = result;
    state.confirmedFields.clear();
    markStale(false);
    revokeConfirmation();
    renderResult();
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "立即解析";
  }
}

function renderResult() {
  const res = state.result;
  const profile = activeProfile();
  if (!res || !profile) return;

  // 提示注入攔截橫幅
  const alerts = res.system.injection_alerts || [];
  $("injectionBanner").hidden = alerts.length === 0;
  if (alerts.length) {
    $("injectionCount").textContent = `${alerts.length} 筆已隔離`;
    $("injectionList").innerHTML = alerts.map((a) =>
      `<li><strong>${escapeHtml(a.label)}</strong>：<span class="injection-snippet">${escapeHtml(a.snippet)}</span> — ${escapeHtml(a.action)}</li>`
    ).join("");
  }

  // 追問訊息與風險條
  $("followupText").textContent = res.followup_message || "";
  const risks = res.system.risk_notes || [];
  const generalAmbig = (res.system.ambiguous_fields || []).filter((a) => a.field === "general");
  const notices = [...risks, ...generalAmbig.map((a) => `${a.reason}（原文：${a.evidence}）`)];
  const riskEl = $("riskStrip");
  riskEl.hidden = notices.length === 0;
  riskEl.innerHTML = notices.map((n) => `<div>${escapeHtml(n)}</div>`).join("");

  // 指標列
  const modeLabel = res.parser_mode.startsWith("llm_") ? `LLM＋規則裁判（${res.model_name || "API"}）` : "離線規則引擎";
  $("engineMode").textContent = modeLabel;
  $("parseMetrics").textContent = `必填完整度 ${res.system.data_completeness} · ${res.elapsed_ms ?? 0} ms`;

  // 結構化欄位表
  const tbody = $("fieldTableBody");
  tbody.innerHTML = "";
  for (const spec of profile.fields) {
    tbody.appendChild(buildFieldRow(spec, res));
  }
  updateGateState();
}

function buildFieldRow(spec, res) {
  const tr = document.createElement("tr");
  const status = res.system.status_by_field[spec.key] || "缺漏";
  const val = res.fields[spec.key];
  const conflict = (res.system.conflicts || []).find((c) => c.field === spec.key);
  const ambig = (res.system.ambiguous_fields || []).find((a) => a.field === spec.key);
  const evidence = res.system.evidence_by_field[spec.key];

  // 欄位名稱
  const tdName = document.createElement("td");
  tdName.innerHTML = `<span class="field-label">${escapeHtml(spec.label)}${spec.required ? '<span class="req-star" title="必填">*</span>' : ""}</span><span class="field-key mono">${escapeHtml(spec.key)}</span>`;
  tr.appendChild(tdName);

  // 狀態
  const tdStatus = document.createElement("td");
  const optClass = !spec.required && status === "缺漏" ? " is-optional" : "";
  tdStatus.innerHTML = `<span class="status-tag status-${escapeHtml(status)}${optClass}">${escapeHtml(status)}</span>`;
  tr.appendChild(tdStatus);

  // 結構化值與行內編輯
  const tdVal = document.createElement("td");
  tdVal.appendChild(buildValueEditor(spec, val, res));
  if (conflict) tdVal.appendChild(buildConflictPicker(spec, conflict));
  if (ambig) {
    const note = document.createElement("div");
    note.className = "field-note";
    note.textContent = `${ambig.reason}（${ambig.evidence}）`;
    tdVal.appendChild(note);
  }
  if (spec.original_field && res.extras[spec.original_field] && !val) {
    const orig = document.createElement("div");
    orig.className = "field-note mono";
    orig.textContent = `原文日期保留：${res.extras[spec.original_field]}`;
    tdVal.appendChild(orig);
  }
  tr.appendChild(tdVal);

  // 原文依據
  const tdEv = document.createElement("td");
  if (state.confirmedFields.has(spec.key)) {
    tdEv.innerHTML = `<span class="evidence-empty">人工修正</span>`;
  } else if (evidence) {
    const evBtn = document.createElement("button");
    evBtn.type = "button";
    evBtn.className = "evidence-btn";
    evBtn.textContent = evidence;
    evBtn.title = "點此在左側原文中高亮定位";
    evBtn.addEventListener("click", () => highlightInSource(evidence));
    tdEv.appendChild(evBtn);
  } else {
    tdEv.innerHTML = `<span class="evidence-empty">—</span>`;
  }
  tr.appendChild(tdEv);
  return tr;
}

function buildValueEditor(spec, val, res) {
  if (spec.kind === "dimensions") {
    const wrap = document.createElement("div");
    wrap.className = "dim-inputs";
    const dims = val || {};
    for (const [subKey, label] of [["length_mm", "長 mm"], ["width_mm", "寬 mm"], ["height_mm", "高 mm"]]) {
      const cell = document.createElement("div");
      cell.className = "dim-cell";
      const inputId = `dim_${spec.key}_${subKey}`;
      cell.innerHTML = `<label for="${inputId}">${label}</label>`;
      const input = document.createElement("input");
      input.id = inputId;
      input.type = "number";
      input.step = "any";
      input.className = "inline-input mono";
      input.placeholder = "null";
      input.value = dims[subKey] ?? "";
      input.addEventListener("change", () => updateDimensionField(spec.key, subKey, input.value));
      cell.appendChild(input);
      wrap.appendChild(cell);
    }
    if (res.extras.dimensions_unclassified && !val) {
      const u = res.extras.dimensions_unclassified;
      const hint = document.createElement("div");
      hint.className = "conflict-choices";
      hint.style.gridColumn = "1 / -1";
      hint.innerHTML = `<span class="field-note mono" style="margin:0">未歸類：${u.length_mm ?? "?"}×${u.width_mm ?? "?"}×${u.height_mm ?? "?"} mm</span>`;
      const applyBtn = document.createElement("button");
      applyBtn.type = "button";
      applyBtn.className = "choice-btn mono";
      applyBtn.textContent = "歸入此欄";
      applyBtn.addEventListener("click", () => applyUnclassifiedDimension(spec.key, u));
      hint.appendChild(applyBtn);
      wrap.appendChild(hint);
    }
    return wrap;
  }

  const input = document.createElement("input");
  input.id = `field_${spec.key}`;
  input.name = spec.key;
  input.className = `inline-input${spec.kind === "quantity" || spec.kind === "sample_quantity" || spec.kind === "number_range" || spec.kind === "date" ? " mono" : ""}`;
  input.type = "text";
  input.setAttribute("aria-label", spec.label);
  if (Array.isArray(val)) {
    input.value = val.join("、");
    input.placeholder = "未提供（多項請用頓號分隔）";
  } else {
    input.value = val ?? "";
    input.placeholder = spec.kind === "date" ? "YYYY-MM-DD（未提供）" : "null（未提供）";
  }
  input.addEventListener("change", () => updateScalarField(spec, input.value));
  return input;
}

function buildConflictPicker(spec, conflict) {
  const box = document.createElement("div");
  box.className = "conflict-choices";
  const hint = document.createElement("span");
  hint.className = "conflict-hint";
  hint.textContent = "衝突候選，請人工拍板：";
  box.appendChild(hint);
  for (const opt of conflict.values) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "choice-btn mono";
    btn.textContent = `採用 ${opt}`;
    btn.addEventListener("click", () => updateScalarField(spec, opt));
    box.appendChild(btn);
  }
  return box;
}

async function updateScalarField(spec, rawText) {
  const trimmed = rawText.trim();
  let parsed = null;
  if (trimmed !== "") {
    if (spec.kind === "alias_multi" || spec.kind === "keywords_multi") {
      parsed = trimmed.split(/[、,，/]+/).map((s) => s.trim()).filter(Boolean);
    } else if (spec.kind === "quantity" || spec.kind === "sample_quantity" || spec.kind === "number_range") {
      const n = Number(trimmed.replace(/,/g, ""));
      parsed = Number.isFinite(n) ? Math.round(n) : trimmed;
    } else {
      parsed = trimmed;
    }
  }
  state.result.fields[spec.key] = parsed;
  if (parsed === null || (Array.isArray(parsed) && parsed.length === 0)) {
    state.confirmedFields.delete(spec.key);
  } else {
    state.confirmedFields.add(spec.key);
  }
  await revalidateAfterEdit();
}

async function applyUnclassifiedDimension(fieldKey, dims) {
  state.result.fields[fieldKey] = { ...dims };
  delete state.result.extras.dimensions_unclassified;
  state.result.system.ambiguous_fields = (state.result.system.ambiguous_fields || []).filter((a) => a.field !== "dimensions");
  state.confirmedFields.add(fieldKey);
  await revalidateAfterEdit();
}

async function updateDimensionField(fieldKey, subKey, rawVal) {
  const current = { ...(state.result.fields[fieldKey] || {}) };
  if (rawVal.trim() === "") {
    delete current[subKey];
  } else {
    current[subKey] = Number(rawVal);
  }
  const hasAny = ["length_mm", "width_mm", "height_mm"].some((k) => current[k] != null);
  state.result.fields[fieldKey] = hasAny ? current : null;
  if (hasAny) state.confirmedFields.add(fieldKey);
  else state.confirmedFields.delete(fieldKey);
  await revalidateAfterEdit();
}

async function revalidateAfterEdit() {
  // 防呆硬底線：改動任何欄位即立即撤銷人工總確認
  revokeConfirmation();
  try {
    const updated = await apiJson("/api/revalidate", {
      method: "POST",
      body: JSON.stringify({
        profile_id: state.activeProfileId,
        result: state.result,
        confirmed_fields: Array.from(state.confirmedFields),
        custom_profile: state.customProfile,
      }),
    });
    state.result = updated;
    renderResult();
    showToast("欄位已更新並重算追問訊息，請重新勾選確認");
  } catch (err) {
    showToast(err.message);
  }
}

function highlightInSource(snippet) {
  const ta = $("rawInput");
  const target = snippet.split("、")[0].trim();
  const idx = ta.value.toLowerCase().indexOf(target.toLowerCase());
  if (idx < 0) return;
  ta.focus();
  ta.setSelectionRange(idx, idx + target.length);
}

async function exportData(format) {
  if (!state.isConfirmed || !state.result || state.isStale) return;
  try {
    const resp = await fetch("/api/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        profile_id: state.activeProfileId,
        result: state.result,
        confirmed: true,
        format,
        custom_profile: state.customProfile,
      }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: "匯出遭攔截" }));
      const msg = typeof err.detail === "string" ? err.detail : (err.detail?.detail || "匯出遭攔截");
      throw new Error(msg);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `intake-${activeProfile().id}.${format}`;
    a.click();
    URL.revokeObjectURL(url);
    showToast(`已匯出 ${a.download}`);
  } catch (err) {
    showToast(err.message);
  }
}

function openDrawer() {
  $("profileJsonEditor").value = JSON.stringify(activeProfile(), null, 2);
  $("profileJsonError").hidden = true;
  $("drawerBackdrop").hidden = false;
  $("profileDrawer").hidden = false;
}

function closeDrawer() {
  $("drawerBackdrop").hidden = true;
  $("profileDrawer").hidden = true;
}

async function applyCustomProfile() {
  const errEl = $("profileJsonError");
  let parsed;
  try {
    parsed = JSON.parse($("profileJsonEditor").value);
  } catch (err) {
    errEl.textContent = `JSON 語法有誤：${err.message}`;
    errEl.hidden = false;
    return;
  }
  const text = $("rawInput").value.trim() || (parsed.demo_cases?.[0]?.text || "測試輸入");
  try {
    const result = await apiJson("/api/parse", {
      method: "POST",
      body: JSON.stringify({
        profile_id: state.activeProfileId,
        text,
        force_offline: $("forceOfflineCheck").checked,
        custom_profile: parsed,
      }),
    });
    state.customProfile = parsed;
    if (!$("rawInput").value.trim()) $("rawInput").value = text;
    state.result = result;
    state.confirmedFields.clear();
    errEl.hidden = true;
    renderProfileSwitcher();
    renderDemoCases();
    markStale(false);
    revokeConfirmation();
    renderResult();
    closeDrawer();
    showToast("已套用自訂規則並重新解析");
  } catch (err) {
    errEl.textContent = `規則驗證失敗：${err.message}`;
    errEl.hidden = false;
  }
}

function bindEvents() {
  $("parseBtn").addEventListener("click", runParse);
  $("clearInputBtn").addEventListener("click", () => {
    $("rawInput").value = "";
    state.activeDemoId = null;
    saveDraft("");
    renderDemoCases();
    if (state.result) markStale(true);
  });
  $("rawInput").addEventListener("input", () => {
    saveDraft($("rawInput").value);
    if (state.result) {
      markStale($("rawInput").value.trim() !== state.result.raw_request.trim());
    }
  });
  $("rawInput").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") runParse();
  });
  $("copyFollowupBtn").addEventListener("click", async () => {
    const text = $("followupText").textContent;
    try {
      await navigator.clipboard.writeText(text);
      showToast("已複製給客戶的追問訊息");
    } catch (_) {
      showToast("瀏覽器限制剪貼簿，請手動選取複製");
    }
  });
  $("confirmCheckbox").addEventListener("change", (e) => {
    state.isConfirmed = e.target.checked;
    updateGateState();
  });
  $("exportJsonBtn").addEventListener("click", () => exportData("json"));
  $("exportCsvBtn").addEventListener("click", () => exportData("csv"));

  $("openProfileBtn").addEventListener("click", openDrawer);
  $("closeProfileBtn").addEventListener("click", closeDrawer);
  $("drawerBackdrop").addEventListener("click", closeDrawer);
  $("applyProfileBtn").addEventListener("click", applyCustomProfile);
  $("resetProfileBtn").addEventListener("click", () => {
    state.customProfile = null;
    $("profileJsonEditor").value = JSON.stringify(activeProfile(), null, 2);
    $("profileJsonError").hidden = true;
    renderProfileSwitcher();
    renderDemoCases();
    showToast("已還原預設設定檔");
  });
  $("downloadProfileBtn").addEventListener("click", () => {
    const blob = new Blob([$("profileJsonEditor").value], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${activeProfile().id}-profile.json`;
    a.click();
    URL.revokeObjectURL(url);
  });
}

async function init() {
  bindEvents();
  try {
    const [health, profResp] = await Promise.all([apiJson("/api/health"), apiJson("/api/profiles")]);
    state.llmConfigured = Boolean(health.llm_configured);
    $("engineMode").textContent = health.engine_label;
    $("offlineToggleWrap").hidden = !state.llmConfigured;
    state.profiles = profResp.profiles || [];
    if (state.profiles.length) await selectProfile(state.profiles[0].id);
  } catch (err) {
    showToast(`初始化失敗：${err.message}`);
  }
}

init();
