/* ------------------------------- CustomTask tab ------------------------------- */

const CUSTOM_TASK_DRAFT_KEY = "ai-eda-custom-task-prompt-v1";
const CUSTOM_TASK_SPEC_DRAFT_KEY = "ai-eda-custom-task-spec-v1";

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
    test.textContent = event.test || "—";
    const eventName = document.createElement("td");
    eventName.textContent = event.event || "—";
    const result = document.createElement("td");
    const badge = document.createElement("span");
    const ok = String(event.ok) === "1";
    badge.className = `event-result ${ok ? "pass" : "fail"}`;
    badge.textContent = ok ? "OK" : "FAIL";
    result.append(badge);
    const detail = document.createElement("td");
    detail.textContent = event.detail || "—";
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
      $("#custom-tb-summary").textContent = "Metrics evaluated; fixed AES-128 testbench not yet run. Click Run TB.";
      $("#custom-tb-stdout").textContent = "—";
      const trace = $("#custom-trace-wrap");
      trace.className = "trace-wrap empty-copy";
      trace.textContent = "AES-128 testbench not started.";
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
    $("#custom-task-title").textContent = payload.task.title;
    $("#custom-prompt-file").textContent = payload.task.prompt_file;
    const draft = localStorage.getItem(CUSTOM_TASK_DRAFT_KEY);
    const specDraft = localStorage.getItem(CUSTOM_TASK_SPEC_DRAFT_KEY);
    $("#custom-prompt-editor").value = draft ?? "";
    $("#custom-spec-editor").value = specDraft ?? state.customTask.spec;
    $("#custom-spec-editor").classList.toggle("is-default-spec", specDraft === null);
    setCustomTaskSpecSaveStatus(specDraft === null ? "Loaded AES-128 starting Spec" : "Recovered browser draft", specDraft === null ? "saved" : "");
    setCustomTaskSaveStatus(draft === null ? "Prompt starts empty" : "Recovered browser draft", draft === null ? "saved" : "");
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
      localStorage.setItem(CUSTOM_TASK_SPEC_DRAFT_KEY, run.spec);
      setCustomTaskSpecSaveStatus("Loaded from run snapshot", "saved");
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
      temperature: Number($("#custom-temperature").value),
      max_tokens: Number($("#custom-max-tokens").value),
      thinking: $("#custom-thinking").checked,
      reasoning_effort: $("#custom-reasoning-effort").value,
    }, (event) => {
      if (event.type === "start") {
        $("#custom-run-id-label").textContent = event.run_id;
      } else if (event.type === "reasoning") {
        appendStreamDelta("reasoning", event.text);
      } else if (event.type === "answer") {
        appendStreamDelta("answer", event.text);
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
  title.textContent = payload.title || (action === "assess" ? "Spec 评估" : action === "generate" ? "根据 Spec 生成的 Prompt" : "优化后的 Prompt");
  const meta = document.createElement("p");
  meta.className = "muted";
  const usage = payload.usage || {};
  meta.textContent = "API usage: " + (usage.total_tokens ?? "—") + " tokens · " + (payload.duration_ms ?? "—") + " ms";
  const body = document.createElement("pre");
  body.className = "assistant-result-body";
  body.textContent = payload.answer || "";
  result.append(title, meta, body);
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
  const prompt = $("#custom-prompt-editor").value;
  if (spec.trim().length < 80) {
    showToast("Spec must contain at least 80 characters", "warning");
    $("#custom-spec-editor").focus();
    return;
  }
  if (action === "optimize" && prompt.trim().length < 20) {
    showToast("Prompt must contain at least 20 characters", "warning");
    $("#custom-prompt-editor").focus();
    return;
  }
  button.disabled = true;
  status.textContent = "Calling model…";
  try {
    const route = action === "optimize" ? "optimize-prompt" : action === "generate" ? "generate-prompt" : "assess-spec";
    const payload = await api("/api/custom-task/" + route, {
      method: "POST",
      body: JSON.stringify({ spec, prompt }),
    });
    renderCustomTaskAssistant(payload, action);
    status.textContent = "Complete";
  } catch (error) {
    status.textContent = error.message;
    showToast(error.message, "error");
  } finally {
    button.disabled = false;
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
  const label = mode === "tb" ? "AES-128 testbench" : "Area/power metrics";
  const startedAt = Date.now();
  const timer = setInterval(() => {
    setCustomTaskStatus(`Running ${label}… ${formatDuration(Date.now() - startedAt)}`, "running");
  }, 500);
  setCustomTaskStatus(`Running ${label}…`, "running");
  try {
    const run = await api("/api/verify", {
      method: "POST",
      body: JSON.stringify({ task_id: taskId, run_id: state.customTask.lastRun.run_id, mode }),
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

