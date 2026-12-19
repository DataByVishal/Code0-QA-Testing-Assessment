"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("run-form");
const runButton = byId("run-button");
const buttonLabel = byId("button-label");
const runMessage = byId("run-message");
const reportDialog = byId("report-dialog");
let activeReport = null;

function formatDate(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Unknown date";
  return new Intl.DateTimeFormat(undefined, {
    month: "short", day: "numeric", year: "numeric",
    hour: "numeric", minute: "2-digit",
  }).format(date);
}

function setMessage(message, isError = false) {
  runMessage.textContent = message;
  runMessage.classList.toggle("error", isError);
  runMessage.hidden = false;
}

async function requestJson(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...options.headers },
    ...options,
  });
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error("The server returned an unreadable response.");
  }
  if (!response.ok) throw new Error(data.detail || "The request could not be completed.");
  return data;
}

function appendCell(row, content, className = "") {
  const cell = document.createElement("td");
  if (className) cell.className = className;
  if (content instanceof Node) cell.append(content);
  else cell.textContent = content;
  row.append(cell);
  return cell;
}

function renderHistory(runs) {
  const body = byId("history-body");
  body.replaceChildren();
  byId("empty-state").hidden = runs.length > 0;
  for (const run of runs) {
    const row = document.createElement("tr");
    const hostCell = document.createElement("div");
    hostCell.className = "website-cell";
    const favicon = document.createElement("span");
    favicon.className = "site-favicon";
    favicon.textContent = (run.title || run.url || "?").trim().charAt(0).toUpperCase();
    const name = document.createElement("div");
    const title = document.createElement("div");
    title.className = "site-name";
    title.textContent = run.title || run.url;
    const hostname = document.createElement("div");
    hostname.className = "site-host";
    try { hostname.textContent = new URL(run.url).host; } catch { hostname.textContent = run.url; }
    name.append(title, hostname);
    hostCell.append(favicon, name);
    appendCell(row, hostCell);
    appendCell(row, formatDate(run.created_at));
    appendCell(row, `${run.summary.passed} / ${run.summary.total} passed`, "test-count");
    const badge = document.createElement("span");
    badge.className = `result-badge ${run.status === "pass" ? "pass" : "fail"}`;
    const icon = document.createElement("i");
    icon.textContent = run.status === "pass" ? "✓" : "!";
    badge.append(icon, document.createTextNode(run.status === "pass" ? "Passed" : "Failed"));
    appendCell(row, badge);
    const action = document.createElement("button");
    action.className = "report-link";
    action.type = "button";
    action.textContent = "View report";
    action.addEventListener("click", () => openReport(run.id));
    appendCell(row, action);
    body.append(row);
  }
}

async function refreshDashboard() {
  byId("history-loading").hidden = false;
  byId("empty-state").hidden = true;
  try {
    const [stats, history] = await Promise.all([
      requestJson("/api/stats"),
      requestJson("/api/runs?limit=50"),
    ]);
    byId("stat-total").textContent = stats.total_runs;
    byId("stat-passed").textContent = stats.passed_runs;
    byId("stat-failed").textContent = stats.failed_runs;
    byId("stat-rate").textContent = stats.pass_rate;
    byId("rate-bar").style.width = `${Math.max(0, Math.min(100, stats.pass_rate))}%`;
    renderHistory(history.runs);
  } catch (error) {
    setMessage(`Couldn't load dashboard data: ${error.message}`, true);
  } finally {
    byId("history-loading").hidden = true;
  }
}

async function openReport(runId) {
  try {
    const report = await requestJson(`/api/runs/${encodeURIComponent(runId)}`);
    activeReport = report;
    byId("report-title").textContent = report.title || "Test report";
    byId("report-url").textContent = report.url;
    const summary = byId("report-summary");
    summary.replaceChildren();
    for (const [label, value, className] of [
      ["Total checks", report.summary.total, ""],
      ["Passed", report.summary.passed, "pass"],
      ["Failed", report.summary.failed, "fail"],
    ]) {
      const chip = document.createElement("span");
      chip.className = `summary-chip ${className}`;
      const count = document.createElement("strong");
      count.textContent = value;
      chip.append(document.createTextNode(`${label} `), count);
      summary.append(chip);
    }

    const list = byId("report-list");
    list.replaceChildren();
    for (const result of report.results) {
      const item = document.createElement("article");
      item.className = "report-case";
      const heading = document.createElement("div");
      heading.className = "case-heading";
      const titleArea = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = result.title;
      const category = document.createElement("div");
      category.className = "case-category";
      category.textContent = result.category;
      titleArea.append(title, category);
      const badge = document.createElement("span");
      badge.className = `result-badge ${result.status === "pass" ? "pass" : "fail"}`;
      badge.textContent = result.status === "pass" ? "✓ Passed" : "! Failed";
      heading.append(titleArea, badge);
      const message = document.createElement("p");
      message.className = "case-message";
      message.textContent = result.message;
      item.append(heading, message);
      list.append(item);
    }
    reportDialog.showModal();
  } catch (error) {
    setMessage(`Couldn't open report: ${error.message}`, true);
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!form.reportValidity()) return;
  runButton.disabled = true;
  buttonLabel.textContent = "Inspecting website…";
  setMessage("Opening a safe browser session and checking visible page elements. This may take a little while.");
  try {
    const result = await requestJson("/api/runs", {
      method: "POST",
      body: JSON.stringify({ url: byId("website-url").value.trim() }),
    });
    const outcome = result.status === "pass" ? "All checks passed" : `${result.summary.failed} check${result.summary.failed === 1 ? "" : "s"} failed`;
    setMessage(`${outcome} — ${result.summary.total} check${result.summary.total === 1 ? "" : "s"} completed. Opening your report…`);
    await refreshDashboard();
    await openReport(result.id);
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    runButton.disabled = false;
    buttonLabel.textContent = "Start test run";
  }
});

byId("refresh-button").addEventListener("click", refreshDashboard);
byId("close-report").addEventListener("click", () => reportDialog.close());
reportDialog.addEventListener("click", (event) => {
  if (event.target === reportDialog) reportDialog.close();
});
byId("download-report").addEventListener("click", () => {
  if (!activeReport) return;
  const blob = new Blob([JSON.stringify(activeReport, null, 2)], { type: "application/json" });
  const downloadUrl = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = downloadUrl;
  link.download = `qa-report-${activeReport.id}.json`;
  link.click();
  URL.revokeObjectURL(downloadUrl);
});

byId("today-label").textContent = new Intl.DateTimeFormat(undefined, {
  weekday: "short", month: "short", day: "numeric",
}).format(new Date());
refreshDashboard();
