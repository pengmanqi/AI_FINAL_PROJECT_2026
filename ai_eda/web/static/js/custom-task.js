/* ------------------------------- CustomTask tab ------------------------------- */

const CUSTOM_TASK_DRAFT_KEY = "ai-eda-custom-task-prompt-v1";
const CUSTOM_TASK_SPEC_DRAFT_KEY = "ai-eda-custom-task-spec-v1";
const CUSTOM_TASK_FEEDBACK_KEY = "ai-eda-custom-feedback-v1";
let customFeedback = [];
try { customFeedback = JSON.parse(localStorage.getItem(CUSTOM_TASK_FEEDBACK_KEY) || "[]"); } catch {}
if (!Array.isArray(customFeedback)) customFeedback = [];
customFeedback = customFeedback.filter(x => x && ["assess", "generate", "optimize"].includes(x.action)
  && ["spec", "prompt", "answer"].every(k => typeof x[k] === "string"));
let customAssistantBusy = false;

function saveCustomFeedback() {
  // Keep the latest assessment even after several Prompt revisions.
  const assessment = [...customFeedback].reverse().find(x => x.action === "assess");
  const recent = customFeedback.slice(-5);
  customFeedback = assessment && !recent.includes(assessment) ? [assessment, ...recent] : recent;
  localStorage.setItem(CUSTOM_TASK_FEEDBACK_KEY, JSON.stringify(customFeedback));
}

function customIterationPrompt(spec, editorPrompt) {
  const last = [...customFeedback].reverse().find(x => x.action !== "assess" && x.spec === spec);
  // Continue from the newest candidate unless the user has manually edited the input.
  return last && (editorPrompt === last.prompt || editorPrompt === last.answer)
    ? last.answer : editorPrompt;
}

function clearCustomFeedback() {
  if (customAssistantBusy) return;
  customFeedback = [];
  state.customTask.optimizedPrompt = "";
  localStorage.removeItem(CUSTOM_TASK_FEEDBACK_KEY);
  $("#custom-assistant-result").replaceChildren();
  $("#custom-assistant-status").textContent = "已开始新的优化流程；此前反馈已清除";
}

function setCustomTaskSaveStatus(text, mode = "") {
  const node = $("#custom-save-status");
  if (!node) return;
  node.textContent = text;
  node.className = `save-status ${mode}`;
}

function setCustomTaskStatus(text, mode = "") {
  const node = $("#custom-run-status");
  if (!node) return;
  node.textContent = text;
  node.className = `run-status ${mode}`;
}

function renderCustomTaskResponse() {
  const content = $("#custom-response-content");
  if (!content) return;
  content.replaceChildren();
  $$("[data-custom-response-tab]").forEach((button) => {
    button.classList.toggle("active", button.dataset.customResponseTab === state.customTask.activeResponseTab);
  });
  const run = state.customTask.lastRun;
  if (!run) {
    content.className = "response-content empty-copy";
    content.textContent = "Model response appears here; switch tabs to inspect extracted RTL.";
    return;
  }
  content.className = "response-content";
  if (state.customTask.activeResponseTab === "rtl") {
    const body = document.createElement("pre");
    body.className = "response-block-body response-rtl";
    body.textContent = run.rtl || "No RTL extracted from the model answer.";
    content.append(body);
    return;
  }
  content.append(
    responseBlock(
      "Reasoning",
      "reasoning",
      run.reasoning,
      "No displayable reasoning. Enable Request model reasoning and rerun; fixed testbench remains authoritative.",
    ),
    responseBlock("Final answer", "answer", run.answer, "No final model answer."),
  );
  content.scrollTop = 0;
}

function customTraceVerdict(event) {
  if (event.ok !== undefined) {
    const value = String(event.ok).toLowerCase();
    if (["1", "true", "pass", "ok"].includes(value)) return "pass";
    if (["0", "false", "fail"].includes(value)) return "fail";
    return "neutral";
  }
  if (event.expected_valid !== undefined && event.out_valid !== undefined) {
    if (String(event.out_valid) !== String(event.expected_valid)) return "fail";
    if (String(event.expected_valid) === "1" && event.expected_match !== undefined
        && String(event.match) !== String(event.expected_match)) return "fail";
    return "pass";
  }
  const pairs = Object.keys(event).filter(k => k.startsWith("expected_") && event[k.slice(9)] !== undefined);
  if (pairs.length) return pairs.every(k => String(event[k]) === String(event[k.slice(9)])) ? "pass" : "fail";
  return "neutral";
}

function renderCustomTaskTrace(trace = []) {
  const wrap = $("#custom-trace-wrap");
  if (!wrap) return;
  if (!trace.length) {
    wrap.className = "trace-wrap empty-copy";
    wrap.textContent = "No structured trace; check Raw TB output on compile failure.";
    return;
  }
  const table = document.createElement("table");
  table.className = "trace-table custom-task-trace";
  const headRow = document.createElement("tr");
  ["Cycle", "Test", "Event", "Result", "Details"].forEach((label) => {
    const th = document.createElement("th");
    th.textContent = label;
    headRow.append(th);
  });
  const thead = document.createElement("thead");
  thead.append(headRow);
  const tbody = document.createElement("tbody");
  trace.forEach((event) => {
    const row = document.createElement("tr");
    const cycle = document.createElement("td");
    cycle.textContent = event.cycle ?? "—";
    const test = document.createElement("td");
    test.textContent = event.test || event.case || "—";
    const eventName = document.createElement("td");
    eventName.textContent = event.event || "—";
    const result = document.createElement("td");
    const badge = document.createElement("span");
    const verdict = customTraceVerdict(event);
    badge.className = "event-result " + verdict;
    badge.textContent = verdict === "pass" ? "OK" : verdict === "fail" ? "FAIL" : "TRACE";
    result.append(badge);
    const detail = document.createElement("td");
    detail.textContent = event.detail || Object.entries(event)
      .filter(([key]) => !["cycle", "test", "case", "event", "ok", "detail"].includes(key))
      .map(([key, value]) => key + "=" + value).join(" · ") || "—";
    row.append(cycle, test, eventName, result, detail);
    tbody.append(row);
  });
  table.append(thead, tbody);
  wrap.className = "trace-wrap";
  wrap.replaceChildren(table);
}

function renderCustomTaskReport(report = {}) {
  const badge = $("#custom-tb-badge");
  if (!badge) return;
  const passed = report.passed;
  badge.textContent = passed === true ? "PASS" : passed === false ? "FAIL" : "NO RUN";
  badge.className = `result-badge ${passed === true ? "pass" : passed === false ? "fail" : "neutral"}`;
  const checks = report.checks || [];
  const checkText = checks.length ? ` · ${checks.map((item) => item.name).join("、")}` : "";
  $("#custom-tb-summary").textContent = report.stage
    ? `${report.stage === "compile" ? "Compile" : "Simulation"} ${passed ? "PASS" : "FAIL"}${checkText}`
    : "No test result yet.";
  $("#custom-tb-stdout").textContent = [report.stdout, report.stderr].filter(Boolean).join("\n") || "—";
  renderCustomTaskTrace(report.trace || []);
  const metrics = report.metrics || {};
  const powerCaption = $("#custom-metric-power")?.parentElement.querySelector("small");
  if (powerCaption) powerCaption.textContent = metrics.power_status === "ok" ? "OpenSTA · VCD activity" : "Awaiting activity evaluation";
  if (metrics.area !== undefined) {
    $("#custom-metric-area").textContent = Number(metrics.area).toFixed(3);
    $("#custom-metric-unit").textContent = metrics.area_unit || "library area units";
    if (metrics.power_status === "ok") {
      $("#custom-metric-power").textContent = `${(Number(metrics.total_power_w) * 1e6).toFixed(3)} µW`;
      $("#custom-metric-status").textContent = "POWER READY";
      $("#custom-metric-note").textContent = `Dynamic ${(Number(metrics.dynamic_power_w) * 1e6).toFixed(3)} µW · Leakage ${(Number(metrics.leakage_power_w) * 1e6).toFixed(3)} µW`;
    } else {
      $("#custom-metric-power").textContent = "—";
      $("#custom-metric-status").textContent = "AREA ONLY";
      $("#custom-metric-note").textContent = metrics.power_reason || "OpenSTA";
    }
  } else {
    $("#custom-metric-area").textContent = "—";
    $("#custom-metric-unit").textContent = metrics.reason || "Shown only after successful post-simulation synthesis";
    $("#custom-metric-power").textContent = "N/A";
    $("#custom-metric-status").textContent = metrics.status ? metrics.status.toUpperCase() : "WAIT";
    $("#custom-metric-note").textContent = "Yosys / OpenSTA";
  }
}

function renderCustomTaskRun(run) {
  const moduleName = run.metadata?.rtl_top_module || (run.rtl || "").match(/\bmodule\s+([A-Za-z_]\w*)/)?.[1];
  $("#custom-task-title").textContent = moduleName ? "自定义 RTL · " + moduleName : "自定义 RTL 任务";
  const savedDraft = customVerificationDrafts[run.run_id];
  if (savedDraft) {
    restoreCustomVerification(savedDraft);
  } else if (savedDraft === null) {
    resetCustomVerification();
  } else if (run.metadata?.verification) {
    restoreCustomVerification(run.metadata.verification);
  } else {
    resetCustomVerification();
  }
  renderGenerationTokens("custom-task", run.metadata?.usage);
  state.customTask.lastRun = run;
  const report = run.report || {};
  $("#custom-run-id-label").textContent = run.run_id;
  renderCustomTaskResponse();
  renderCustomTaskReport(report);
  if (!report.stage) {
    if (report.metrics) {
      const badge = $("#custom-tb-badge");
      badge.textContent = "NO RUN";
      badge.className = "result-badge neutral";
      $("#custom-tb-summary").textContent = "Metrics evaluated; selected testbench not yet run. Click Run TB.";
      $("#custom-tb-stdout").textContent = "—";
      const trace = $("#custom-trace-wrap");
      trace.className = "trace-wrap empty-copy";
      trace.textContent = "Selected testbench not started.";
      setCustomTaskStatus(`Metrics evaluated; TB pending: ${run.run_id}`);
    } else {
      markCustomTaskRunPending();
      setCustomTaskStatus(`Generated; verification pending: ${run.run_id}`);
    }
  } else {
    setCustomTaskStatus(`Complete: ${run.run_id}`);
  }
  updateCustomTaskActions();
}

function renderCustomTaskRuns(runs = []) {
  state.customTask.runs = runs;
  const list = $("#custom-run-list");
  if (!list) return;
  list.replaceChildren();
  if (!runs.length) {
    list.className = "run-list empty-copy";
    list.textContent = "No runs yet";
    return;
  }
  list.className = "run-list";
  runs.slice().reverse().forEach((run) => {
    const item = document.createElement("div");
    item.className = "run-item";
    const open = document.createElement("button");
    open.className = "run-open-button";
    const status = run.passed === true ? "PASS" : run.passed === false ? "FAIL" : "Unverified";
    const stage = run.stage ? ` · ${escapeHtml(run.stage)}` : "";
    const preview = run.prompt_preview ? `<span class="run-prompt-preview">${escapeHtml(run.prompt_preview)}</span>` : "";
    open.innerHTML = `${escapeHtml(run.run_id)}<span>${status}${stage}</span>${preview}`;
    open.addEventListener("click", () => openCustomTaskRun(run.run_id));
    const remove = document.createElement("button");
    remove.className = "run-delete-button";
    remove.type = "button";
    remove.title = "Delete "+run.run_id;
    remove.setAttribute("aria-label", "Delete run "+run.run_id);
    remove.textContent = "Delete";
    remove.addEventListener("click", () => deleteCustomTaskRun(run.run_id));
    item.append(open, remove);
    list.append(item);
  });
}

async function loadCustomTaskState() {
  try {
    const payload = await api("/api/custom-task/state");
    state.customTask.task = payload.task;
    state.customTask.prompt = payload.prompt || "";
    state.customTask.spec = payload.task.spec || "";
    $("#custom-task-title").textContent = payload.task.title || "AES-128 加密核";
    $("#custom-prompt-file").textContent = payload.task.prompt_file;
    // New page sessions start from the immutable AES Spec, never a prior run.
    $("#custom-prompt-editor").value = "";
    $("#custom-spec-editor").value = state.customTask.spec;
    $("#custom-spec-editor").classList.add("is-default-spec");
    resetCustomVerification();
    setCustomTaskSpecSaveStatus("AES-128 默认 Spec", "saved");
    setCustomTaskSaveStatus("Prompt starts empty", "saved");
    renderCustomTaskRuns(payload.runs || []);
  } catch (error) {
    showToast(`Unable to load custom task: ${error.message}`, "error");
    setCustomTaskStatus(`Unable to load custom task: ${error.message}`, "error");
  }
}

async function loadCustomTaskRuns() {
  const payload = await api("/api/custom-task/runs");
  renderCustomTaskRuns(payload.runs || []);
  updateCustomTaskActions();
}

async function openCustomTaskRun(runId) {
  if (state.streaming.active) {
    showToast("Model is streaming; wait before switching runs", "warning");
    return;
  }
  try {
    const run = await api(`/api/custom-task/runs/${runId}`);
    renderCustomTaskRun(run);
    if (run.spec) {
      $("#custom-spec-editor").value = run.spec;
      state.customTask.spec = run.spec;
      // Opening a historical run must not replace the new-task draft.
      setCustomTaskSpecSaveStatus("历史记录 Spec（非默认任务）", "saved");
    }
    if (run.prompt) {
      $("#custom-prompt-editor").value = run.prompt;
      localStorage.removeItem(CUSTOM_TASK_DRAFT_KEY);
      setCustomTaskSaveStatus("Prompt loaded (not saved)");
    }
    setCustomTaskStatus(`Run and prompt loaded: ${runId}`);
    showToast("Run and prompt loaded", "success");
  } catch (error) {
    showToast(error.message, "error");
  }
}

function clearCustomTaskResultView() {
  state.customTask.lastRun = null;
  $("#custom-run-id-label").textContent = "Not run yet";
  renderCustomTaskResponse();
  renderCustomTaskReport({});
  updateCustomTaskActions();
}

async function deleteCustomTaskRun(runId) {
  const approved = await confirmAction("Delete run record", `Delete “${runId}”? This cannot be undone.`, "Delete");
  if (!approved) return;
  try {
    await api(`/api/custom-task/runs/${encodeURIComponent(runId)}`, { method: "DELETE" });
    if (state.customTask.lastRun?.run_id === runId) clearCustomTaskResultView();
    await loadCustomTaskRuns();
    showToast(`Deleted ${runId}`, "success");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function clearCustomTaskRuns() {
  const approved = await confirmAction("Clear run records", "Clear all custom task runs? This cannot be undone.", "Clear");
  if (!approved) return;
  try {
    await api("/api/custom-task/runs", { method: "DELETE" });
    clearCustomTaskResultView();
    await loadCustomTaskRuns();
    showToast("CustomTask records cleared", "success");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function saveCustomTaskPrompt() {
  const content = $("#custom-prompt-editor").value;
  localStorage.setItem(CUSTOM_TASK_DRAFT_KEY, content);
  setCustomTaskSaveStatus("Saving…", "saving");
  try {
    await api("/api/custom-task/prompt", { method: "PUT", body: JSON.stringify({ content }) });
    state.customTask.prompt = content;
    localStorage.removeItem(CUSTOM_TASK_DRAFT_KEY);
    setCustomTaskSaveStatus("Saved to local file", "saved");
  } catch (error) {
    setCustomTaskSaveStatus("Save failed; draft kept in browser", "error");
    throw error;
  }
}

function scheduleCustomTaskSave() {
  localStorage.setItem(CUSTOM_TASK_DRAFT_KEY, $("#custom-prompt-editor").value);
  setCustomTaskSaveStatus("Browser draft saved", "saving");
  clearTimeout(state.customTask.saveTimer);
  state.customTask.saveTimer = setTimeout(() => saveCustomTaskPrompt().catch(() => {}), 650);
}

async function generateCustomTask() {
  const button = $("#custom-run-button");
  const content = $("#custom-prompt-editor").value;
  if (content.trim().length < 20) {
    showToast("Write or generate a complete Prompt (at least 20 characters)", "warning");
    $("#custom-prompt-editor").focus();
    return;
  }
  if (state.streaming.active) return;
  button.disabled = true;
  updateCustomTaskActions();
  clearTimeout(state.customTask.saveTimer);
  beginStreamDisplay("custom-task");
  renderGenerationTokens("custom-task", null, "", true);
  $("#custom-run-id-label").textContent = "Generating…";
  const startedAt = Date.now();
  const timer = setInterval(() => {
    if (!state.streaming.active) return;
    setCustomTaskStatus(`Generating… ${formatDuration(Date.now() - startedAt)}`, "running");
  }, 500);
  setCustomTaskStatus("Requesting model; output streams live…", "running");
  let generated = null;
  try {
    await saveCustomTaskPrompt();
    const spec = $("#custom-spec-editor").value;
    if (spec.trim().length < 80) throw new Error("Spec must contain at least 80 characters");
    await streamApi("/api/custom-task/stream", {
      content,
      spec,
      verification: customVerification(),
      temperature: Number($("#custom-temperature").value),
      max_tokens: Number($("#custom-max-tokens").value),
      thinking: $("#custom-thinking").checked,
      reasoning_effort: $("#custom-reasoning-effort").value,
    }, (event) => {
      if (event.type === "start") {
        $("#custom-run-id-label").textContent = event.run_id;
      } else if (event.type === "reasoning") {
        appendStreamDelta("reasoning", event.text);
        renderGenerationTokens("custom-task", null, state.streaming.reasoning + state.streaming.answer, true);
      } else if (event.type === "answer") {
        appendStreamDelta("answer", event.text);
        renderGenerationTokens("custom-task", null, state.streaming.reasoning + state.streaming.answer, true);
      } else if (event.type === "done") {
        generated = event.run;
      } else if (event.type === "error") {
        throw new Error(event.error);
      }
    });
    endStreamDisplay();
    if (!generated) throw new Error("Streamed generation returned no run.");
    renderCustomTaskRun(generated);
    setCustomTaskStatus("Generation complete. Use Run TB or Evaluate metrics.");
    await loadCustomTaskRuns();
  } catch (error) {
    endStreamDisplay();
    renderGenerationTokens("custom-task");
    setCustomTaskStatus(error.message, "error");
    showToast(error.message, "error");
    if (state.customTask.lastRun) {
      renderCustomTaskResponse();
    } else {
      const content = $("#custom-response-content");
      content.className = "response-content empty-copy";
      content.textContent = "Generation failed; adjust settings and retry.";
      $("#custom-run-id-label").textContent = "Not run yet";
    }
  } finally {
    clearInterval(timer);
    button.disabled = false;
    updateCustomTaskActions();
  }
}

function setCustomTaskSpecSaveStatus(text, mode = "") {
  const node = $("#custom-spec-save-status");
  if (!node) return;
  node.textContent = text;
  node.className = "save-status " + mode;
}

function scheduleCustomTaskSpecSave() {
  const content = $("#custom-spec-editor").value;
  $("#custom-spec-editor").classList.remove("is-default-spec");
  state.customTask.spec = content;
  localStorage.setItem(CUSTOM_TASK_SPEC_DRAFT_KEY, content);
  setCustomTaskSpecSaveStatus("Browser draft saved", "saving");
}

function renderCustomTaskAssistant(payload, action) {
  const result = $("#custom-assistant-result");
  result.replaceChildren();
  result.classList.remove("hidden");
  const title = document.createElement("h3");
  title.textContent = payload.title || (action === "assess" ? "Prompt 评估" : action === "generate" ? "根据 Spec 生成的 Prompt" : "优化后的 Prompt");
  const meta = document.createElement("p");
  meta.className = "muted";
  const usage = payload.usage || {};
  meta.textContent = "已引用 " + (payload.feedback_count ?? 0) + " 轮反馈 · API usage: " + (usage.total_tokens ?? "—") + " tokens · " + (payload.duration_ms ?? "—") + " ms";
  const body = document.createElement("pre");
  body.className = "assistant-result-body";
  body.textContent = payload.answer || "";
  result.append(title, meta, body);
  const assessment = [...customFeedback].reverse().find(x => x.action === "assess");
  if (assessment && action !== "assess") {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "本轮引用的 Prompt 评估与修复建议";
    const evidence = document.createElement("pre");
    evidence.className = "assistant-result-body";
    evidence.textContent = assessment.answer;
    details.append(summary, evidence);
    result.append(details);
  }
  if (action !== "assess") {
    state.customTask.optimizedPrompt = payload.answer || "";
    const useButton = document.createElement("button");
    useButton.type = "button";
    useButton.className = "secondary-button";
    useButton.textContent = "采用此 Prompt";
    useButton.addEventListener("click", () => {
      $("#custom-prompt-editor").value = state.customTask.optimizedPrompt;
      scheduleCustomTaskSave();
      showToast("优化版已放入编辑器；运行前可复制保留原始 Prompt 作为对照。", "success");
    });
    result.append(useButton);
  }
}

async function runCustomTaskAssistant(action) {
  const button = action === "optimize" ? $("#custom-optimize-prompt") : action === "generate" ? $("#custom-generate-prompt") : $("#custom-assess-spec");
  const status = $("#custom-assistant-status");
  const spec = $("#custom-spec-editor").value;
  const editorBefore = $("#custom-prompt-editor").value;
  const prompt = customIterationPrompt(spec, editorBefore);
  if (customAssistantBusy) return;
  if (spec.trim().length < 80) {
    showToast("Spec must contain at least 80 characters", "warning");
    $("#custom-spec-editor").focus();
    return;
  }
  if (action !== "generate" && prompt.trim().length < 20) {
    showToast("Prompt must contain at least 20 characters", "warning");
    $("#custom-prompt-editor").focus();
    return;
  }
  customAssistantBusy = true;
  const controls = ["#custom-optimize-prompt", "#custom-generate-prompt", "#custom-assess-spec", "#custom-reset-feedback"];
  controls.forEach(selector => { const node = $(selector); if (node) node.disabled = true; });
  status.textContent = "正在结合 固定 Spec、最新 Prompt、历史反馈与 TB/PPA迭代…";
  try {
    const route = action === "optimize" ? "optimize-prompt" : action === "generate" ? "generate-prompt" : "assess-prompt";
    const payload = await api("/api/custom-task/" + route, {
      method: "POST",
      body: JSON.stringify({ spec, prompt, feedback: customFeedback, run_id: state.customTask.lastRun?.run_id || null }),
    });
    if (!(payload.answer || "").trim()) throw new Error("模型返回空结果，未更新优化历史");
    customFeedback.push({ action, spec, prompt, answer: payload.answer, evidence: payload.evidence || null, created_at: new Date().toISOString() });
    saveCustomFeedback();
    renderCustomTaskAssistant(payload, action);
    if (action !== "assess") {
      const changed = payload.answer.trim() !== prompt.trim();
      if ($("#custom-prompt-editor").value === editorBefore) {
        $("#custom-prompt-editor").value = payload.answer;
        scheduleCustomTaskSave();
      }
      status.textContent = changed
        ? "Prompt 已更新；本轮引用 " + (payload.feedback_count ?? 0) + " 轮反馈（含 Prompt 评估）。"
        : "模型返回与输入一致；本轮已发送反馈，尚未产生有效修改。请补充待确认需求后重新评估。";
    } else {
      status.textContent = "Prompt 评估已保存；后续生成与优化将引用此评估。";
    }
  } catch (error) {
    status.textContent = error.message;
    showToast(error.message, "error");
  } finally {
    customAssistantBusy = false;
    controls.forEach(selector => { const node = $(selector); if (node) node.disabled = false; });
  }
}

async function generateCustomTaskPrompt() {
  await runCustomTaskAssistant("generate");
}

async function optimizeCustomTaskPrompt() {
  await runCustomTaskAssistant("optimize");
}

async function assessCustomTaskSpec() {
  await runCustomTaskAssistant("assess");
}

async function verifyCustomTaskMode(mode) {
  if (!state.customTask.lastRun?.run_id) {
    showToast("Generate or load a run first", "warning");
    return;
  }
  if (state.verifyingCustomTask) return;
  const taskId = state.customTask.lastRun?.metadata?.task_name || state.customTask.task?.id;
  if (!taskId) {
    showToast("Unable to determine task id", "error");
    return;
  }
  state.verifyingCustomTask = true;
  updateCustomTaskActions();
  const label = mode === "tb" ? "selected testbench" : "Area/power metrics";
  const startedAt = Date.now();
  const timer = setInterval(() => {
    setCustomTaskStatus(`Running ${label}… ${formatDuration(Date.now() - startedAt)}`, "running");
  }, 500);
  setCustomTaskStatus(`Running ${label}…`, "running");
  try {
    const run = await api("/api/verify", {
      method: "POST",
      body: JSON.stringify({ task_id: taskId, run_id: state.customTask.lastRun.run_id, mode, verification: customVerification() }),
    });
    renderCustomTaskRun(run);
    await loadCustomTaskRuns();
    showToast(`${label} updated`, "success");
  } catch (error) {
    setCustomTaskStatus(error.message, "error");
    showToast(error.message, "error");
  } finally {
    clearInterval(timer);
    state.verifyingCustomTask = false;
    updateCustomTaskActions();
  }
}

async function runCustomTaskTB() {
  await verifyCustomTaskMode("tb");
}

async function runCustomTaskMetric() {
  await verifyCustomTaskMode("metrics");
}


window.addEventListener("DOMContentLoaded", () => {
  $("#custom-reset-feedback")?.addEventListener("click", clearCustomFeedback);
});

let customTB = {tb:"", power_tb:""};
let customVerificationDrafts = {};
try { customVerificationDrafts = JSON.parse(localStorage.getItem("custom-verification-drafts-v1") || "{}"); } catch {}
function saveVerificationDraft() {
  const runId = state.customTask.lastRun?.run_id;
  if (!runId) return;
  if (!$("#custom-use-tb").checked) customVerificationDrafts[runId] = null;
  else if (customTB.tb && customTB.power_tb) customVerificationDrafts[runId] = customVerification();
  else return;
  localStorage.setItem("custom-verification-drafts-v1", JSON.stringify(customVerificationDrafts));
}

const customTBFields = {tb_top:"功能 TB 顶层",power_top:"功耗 TB 顶层",rtl_top:"RTL 顶层",vcd_scope:"VCD DUT 层级",clock_port:"时钟端口",clock_period_ns:"时钟周期 (ns)"};
function resetCustomVerification() {
  customTB = {tb:"", power_tb:""};
  $("#custom-use-tb").checked = false;
  Object.keys(customTBFields).forEach(k => {
    $("#custom-tb-"+k).value = k === "clock_port" ? "clk" : k === "clock_period_ns" ? "10" : "";
  });
  $("#custom-upload-tb").value = "";
  $("#custom-upload-power").value = "";
  $("#custom-tb-notice").textContent = "当前记录使用默认 AES-128 功能 TB 与功耗 TB";
}

function restoreCustomVerification(config) {
  customTB = {tb:config.tb, power_tb:config.power_tb};
  $("#custom-use-tb").checked = true;
  Object.keys(customTBFields).forEach(k => { $("#custom-tb-"+k).value = config[k]; });
  $("#custom-tb-notice").textContent = "已恢复此运行的 TB 快照与配置（自定义 TB，不是教师验收认证）";
}
function customVerification() {
  if (!$("#custom-use-tb").checked) return null;
  if (!customTB.tb || !customTB.power_tb) throw new Error("请上传功能 TB 和功耗 TB");
  const config = {...customTB};
  Object.keys(customTBFields).forEach(k => { config[k] = $("#custom-tb-"+k).value.trim(); });
  config.clock_period_ns = Number(config.clock_period_ns);
  return config;
}
window.addEventListener("DOMContentLoaded", () => {
  const wrap = $("#custom-tb-config");
  $("#custom-use-tb").addEventListener("change", saveVerificationDraft);
  wrap.addEventListener("change", saveVerificationDraft);
  for (const [key,label] of Object.entries(customTBFields)) {
    const row = document.createElement("label");
    row.className = "verification-field";
    row.textContent = label + " ";
    const input = document.createElement("input");
    input.id = "custom-tb-" + key;
    input.type = key === "clock_period_ns" ? "number" : "text";
    if (input.type === "number") { input.min = "0.001"; input.step = "any"; }
    input.spellcheck = false;
    input.value = key === "clock_port" ? "clk" : key === "clock_period_ns" ? "10" : "";
    row.append(input); wrap.append(row);
  }
  for (const [id,key,top] of [["custom-upload-tb","tb","tb_top"],["custom-upload-power","power_tb","power_top"]]) {
    $("#"+id).addEventListener("change", async event => {
      try {
        const file = event.target.files[0]; if (!file) return;
        if (file.size > 500000) throw new Error("TB 文件超过 500KB");
        const text = await file.text(); customTB[key] = text;
        const clean = text.replace(/\/\*[\s\S]*?\*\//g,"").replace(/\/\/[^\n]*/g,"");
        const module = clean.match(/\bmodule\s+(\w+)/);
        if (module) $("#custom-tb-"+top).value = module[1];
        const dut = clean.match(/\b(\w+)\s+(\w+)\s*\(\s*(?:\.|\*)/);
        if (dut) {
          $("#custom-tb-rtl_top").value = dut[1];
          if (key === "power_tb" && module) $("#custom-tb-vcd_scope").value = module[1]+"/"+dut[2];
        }
        const delay = clean.match(/always\s*#\s*([\d.]+)\s+(\w+)\s*=/);
        if (delay) {
          $("#custom-tb-clock_port").value = delay[2];
          $("#custom-tb-clock_period_ns").value = Number(delay[1])*2;
        }
        $("#custom-use-tb").checked = true;
        saveVerificationDraft();
        $("#custom-tb-notice").textContent = "已载入 "+file.name+"；自动识别按 ns 时基，请检查顶层、层级与周期。";
      } catch (error) { showToast(error.message,"error"); }
    });
  }
});

