"use strict";

const $ = id => document.getElementById(id);
const element = (tag, className = "", text = "") => {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
};
const names = {
  ready: "Ready", formalizing: "Formalizing", building: "Building", matching: "Matching",
  revising: "Revising", blocked: "Needs clarification", checking_axioms: "Checking axioms",
  admitting: "Storing artifact", model_matched: "Model matched", context_only: "Reviewed exposition", round_limit: "Round limit",
  interrupted: "Interrupted", error: "Error", unavailable: "Unavailable",
};
const logNames = {
  build: "Lean build", axioms: "Axiom audit", author: "Author response", matcher: "Matcher response",
  "author-events": "Author activity", "matcher-events": "Matcher activity",
  "author-errors": "Author diagnostics", "matcher-errors": "Matcher diagnostics",
};
const workingStages = new Set(["formalizing", "building", "matching", "revising", "checking_axioms", "admitting"]);
let runs = [], current = null, tab = new URLSearchParams(location.search).get("view") === "explorer" ? "explorer" : "matching", rendered = "", articleRendered = "", refreshVersion = 0;
let refreshPending = null, refreshAgain = false, refreshTimer = null;
let renderedRuns = "", renderedSelection = "";

function selectedRun() {
  try { return decodeURIComponent(location.hash.slice(1)); } catch { return ""; }
}
const openingRun = selectedRun();
const openingPassage = new URLSearchParams(location.search).get("passage");

function status(run) {
  const label = names[run.status] || run.status;
  if (run.worker_active) return [label + " · active", "active"];
  if (workingStages.has(run.status)) return ["Stopped · " + label.toLowerCase(), "pending"];
  return [label, ["model_matched", "context_only"].includes(run.status) ? "good" : run.status === "error" || run.status === "unavailable" ? "bad" : "pending"];
}

function date(value) {
  return value ? new Date(value * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "Date unavailable";
}

function duration(seconds) {
  seconds = Math.max(0, Math.round(seconds));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds % 3600 / 60)}m`;
}

async function get(url, options = {}) {
  const timeout = AbortSignal.timeout(30000);
  const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
  let response;
  try {
    response = await fetch(url, { cache: "no-store", signal });
  } catch (error) {
    if (timeout.aborted && !options.signal?.aborted) throw new Error("Request timed out: " + url);
    throw error;
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function failure(error) {
  $("error").textContent = "Could not refresh the dashboard. " + error.message + " Retained results remain visible; retrying automatically.";
  $("error").hidden = false;
  $("connection").textContent = "Disconnected";
  $("connection").className = "";
}

function renderRuns() {
  renderedRuns = JSON.stringify(runs);
  renderedSelection = selectedRun();
  const search = $("search").value.trim().toLowerCase();
  $("run-count").textContent = runs.length;
  $("runs").replaceChildren();
  for (const run of runs) {
    if (search && ![run.title, run.id, ...run.source_ids].join(" ").toLowerCase().includes(search)) continue;
    const link = element("a", "run-card" + (run.id === selectedRun() ? " selected" : ""));
    link.href = "#" + encodeURIComponent(run.id);
    if (run.id === selectedRun()) link.setAttribute("aria-current", "page");
    link.append(element("strong", "", run.title || run.title_source_id || run.source_ids[0] || run.id));
    const count = run.source_ids.length;
    link.append(element("small", "", `${date(run.created_at)} · ${count} statement${count === 1 ? "" : "s"}`));
    const kinds = (run.request_kinds || []).filter(kind => kind !== "snippet");
    if (kinds.length) link.append(element("small", "", kinds.map(kind => kind === "black_box" ? "Black-box proof" : "Definition bridge").join(" · ")));
    const [label, tone] = status(run);
    link.append(element("span", "badge " + tone, label));
    $("runs").append(link);
  }
  if (!$("runs").children.length) $("runs").append(element("p", "muted", runs.length ? "No matching runs." : "No runs yet."));
}

function showTab(name, focus = false) {
  if (tab === "explorer" && name !== tab) {
    const url = new URL(location.href);
    url.searchParams.delete("view");
    history.replaceState(null, "", url);
  } else if (name === "explorer" && name !== tab) {
    const url = new URL(location.href);
    url.searchParams.set("view", name);
    history.replaceState(null, "", url);
  }
  tab = name;
  for (const button of document.querySelectorAll("[data-tab]")) {
    const active = button.dataset.tab === name;
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
    $("panel-" + button.dataset.tab).hidden = !active;
    if (active && focus) button.focus();
  }
  if (name === "explorer" && current) renderExplorer(current);
  if (name === "code") loadCode();
  if (name === "logs") loadLog();
}

function options(select, values, label = value => value) {
  const before = select.value;
  select.replaceChildren(...values.map(value => {
    const option = element("option", "", label(value));
    option.value = value;
    return option;
  }));
  if (values.includes(before)) select.value = before;
  select.disabled = !values.length;
}

function check(label, value, tone, description) {
  const card = element("div", "check");
  card.append(element("p", "check-label", label), element("strong", tone, value), element("p", "check-description", description));
  return card;
}

function renderFeedback(value) {
  const notice = element('div', 'notice');
  let report;
  try { report = JSON.parse(value); } catch { /* Plain author/workflow feedback. */ }
  if (!report || typeof report.summary !== 'string') {
    notice.textContent = 'Latest feedback: ' + value;
    return notice;
  }
  notice.append(element('p', '', 'Latest feedback: ' + report.summary));
  for (const item of Array.isArray(report.unmatched) ? report.unmatched : []) {
    if (typeof item.source_id === 'string' && typeof item.reason === 'string') {
      notice.append(element('p', '', item.source_id + ': ' + item.reason));
    }
  }
  const exact = element('details', 'exact-source');
  exact.append(element('summary', '', 'Exact feedback report'), element('pre', '', value));
  notice.append(exact);
  return notice;
}

function renderDetail(data) {
  $("empty").hidden = true;
  $("detail").hidden = false;
  $("title").textContent = data.title || data.title_source_id || data.sources[0]?.id || data.id;
  const elapsed = (data.worker_active ? Date.now() / 1000 : data.updated_at) - data.created_at;
  $("subtitle").textContent = `${date(data.created_at)} · ${data.sources.length} source statements · ${data.rounds || 0} round${data.rounds === 1 ? "" : "s"} · ${duration(elapsed)}`;
  const [label, tone] = status(data);
  $("run-status").textContent = label;
  $("run-status").className = "badge " + tone;
  $("notices").replaceChildren();
  const revisionLink = (label, run) => {
    const link = element("a", "", label);
    link.href = "#" + encodeURIComponent(run);
    const paragraph = element("p");
    paragraph.append(link);
    $("notices").append(paragraph);
  };
  for (const entry of data.catalog?.revision_links || []) {
    if (entry.predecessor === data.artifact) revisionLink("View revised artifact", entry.successor_run);
    else {
      revisionLink("View previous artifact", entry.previous_run);
      if (entry.revision_run !== data.id) revisionLink("View upstream revision", entry.revision_run);
    }
  }
  for (const member of data.revision_scope || []) {
    if (member.role !== "downstream") continue;
    revisionLink((member.successor_run ? "Revised downstream" : "Downstream predecessor") + " · " + member.source,
      member.successor_run || member.run);
  }
  for (const warning of [data.error, ...data.warnings].filter(Boolean)) $("notices").append(element("p", "notice", warning));
  if (["blocked", "revising", "round_limit", "interrupted", "error"].includes(data.status) && data.feedback && data.feedback !== "No previous attempt.") {
    $("notices").append(renderFeedback(data.feedback));
  }
  const latest = data.evidence.at(-1) || {};
  const verification = data.catalog?.verification || latest;
  const report = data.catalog?.correspondence || latest.correspondence;
  const review = data.human_review;
  const contextOnly = data.status === "context_only";
  const reviewLabel = { approve: "Approved", request_changes: "Changes requested", pending: "Pending", unavailable: "Unavailable", not_applicable: "Not applicable" }[review] || review;
  const result = evidence => evidence?.passed === true ? ["Passed", "good"] : evidence?.passed === false ? ["Failed", "bad"] : ["Not checked", ""];
  $("checks").replaceChildren(
    check("Lean build", ...result(verification.build), "Compilation evidence"),
    check("Axiom audit", ...(contextOnly ? ["Not applicable", ""] : result(verification.axioms)), "Declaration-level checks"),
    check("Model matching", contextOnly ? "Exposition only" : report?.verdict === "match" ? "Matched" : report ? "Needs attention" : "Not reviewed", report?.verdict === "match" ? "good" : report ? "pending" : "", "Independent correspondence review"),
    check("Artifact review", reviewLabel, review === "approve" ? "good" : "pending", "Separate mathematical approval"),
  );
  $("review-summary").replaceChildren(element("p", "", report?.summary || "The independent matching review will appear here when available."));
  if (data.catalog?.provenance) {
    const p = data.catalog.provenance;
    $("review-summary").append(element("small", "", `Author: ${p.author_model} · Matcher: ${p.matcher_model} · Reasoning: ${p.reasoning_effort}`));
    if (p.changed_files?.length) {
      const files = element("details");
      files.append(element("summary", "", "Files changed in this revision"), element("pre", "", p.changed_files.join("\n")));
      $("review-summary").append(files);
    }
  }
  const articleSignature = JSON.stringify({id: data.id, artifact: data.artifact, sources: data.sources,
    article: data.article, obligations: data.obligations, presentation: data.presentation,
    reader_context: data.reader_context, fine_correspondence: data.fine_correspondence,
    files: data.files, file_origin: data.file_origin, code_revision: data.code_revision,
    matches: report?.matches, unmatched: report?.unmatched, context_only: report?.context_only});
  if (articleSignature !== articleRendered) {
    renderArticle(data, report, data.id === openingRun ? openingPassage : null);
    articleRendered = articleSignature;
  }
  for (const card of $("statements").querySelectorAll("[data-review-pair]")) {
    const label = card.querySelector(".pair-decision");
    const [source_id, module, declaration] = JSON.parse(card.dataset.reviewPair);
    renderReviewBoxes(label, declaration, [{source_id, module, declaration}]);
  }
  $("human-review").replaceChildren(element("strong", "", "Whole-artifact review · " + reviewLabel));
  const reviews = data.catalog?.human_reviews || [];
  if (reviews.length) {
    for (const r of reviews) $("human-review").append(element("p", "", `${r.reviewer} · ${date(r.created_at)} · ${r.decision === "approve" ? "Approved" : "Changes requested"}: ${r.note}`));
  } else {
    $("human-review").append(element("p", "", review === "unavailable" ? "The catalog could not be read, so the current human decision is unavailable." : "No human decision is recorded. Compilation and model matching are separate from your mathematical approval."));
  }
  $("review-form").hidden = !data.catalog;
  options($("file"), data.files);
  $("copy").disabled = !data.files.length;
  $("file-origin").textContent = data.file_origin === "artifact" ? "Exact stored artifact" : "Current working copy";
  $("code-note").textContent = data.file_origin === "artifact" ? "These are the Lean files stored with the matching and verification evidence." : "These files may still be changing. Checks above describe retained evidence from the latest round.";
  const oldRound = $("round").value;
  options($("round"), data.evidence.map(e => e.name), value => "Round " + Number(value.slice(6)));
  if (!data.evidence.some(e => e.name === oldRound)) $("round").value = data.evidence.at(-1)?.name || "";
  renderLogOptions();
  $("artifact-id").textContent = data.artifact || (contextOnly ? "No proof requested" : "Not yet admitted");
  $("download").hidden = !data.catalog;
  $("download").href = `api/runs/${encodeURIComponent(data.id)}/artifact`;
  $("location").textContent = data.directory;
  showTab(tab);
}

function activity(data) {
  const age = data.seconds_since_output == null ? "Waiting for output." : `Latest output ${duration(data.seconds_since_output)} ago.`;
  $("activity").textContent = data.worker_active ? `Worker is active. ${age}` : data.status === "model_matched" ? "Run complete. Proof and review evidence are retained below." : `No worker is active. Last saved stage: ${names[data.status] || data.status}.`;
}

async function loadCode() {
  if (!current) return;
  const id = current.id, file = $("file").value;
  if (!file) { $("code").textContent = "No Lean files yet."; return; }
  try {
    const result = await get(`api/runs/${encodeURIComponent(id)}/code?file=${encodeURIComponent(file)}`);
    if (current.id !== id || $("file").value !== file) return;
    $("code").textContent = result.text + (result.truncated ? "\n\n[Preview truncated; download the stored artifact for the complete file.]" : "");
  } catch (error) { if (current.id === id) $("code").textContent = "Could not load Lean file: " + error.message; }
}

function renderLogOptions() {
  const evidence = current?.evidence.find(e => e.name === $("round").value);
  options($("log"), evidence?.logs || [], kind => logNames[kind]);
  $("verification").textContent = evidence ? JSON.stringify({ build: evidence.build, axioms: evidence.axioms, correspondence: evidence.correspondence, downstream: evidence.downstream }, null, 2) : "No round evidence yet.";
}

async function loadLog() {
  if (!current) return;
  const id = current.id, round = $("round").value, kind = $("log").value;
  if (!round || !kind) { $("log-content").textContent = "No output yet."; return; }
  try {
    const result = await get(`api/runs/${encodeURIComponent(id)}/log?round=${encodeURIComponent(round)}&kind=${encodeURIComponent(kind)}`);
    if (current.id !== id || $("round").value !== round || $("log").value !== kind) return;
    $("log-note").textContent = result.truncated ? "Showing the last 64 KiB. Full output is retained in the run directory." : "Showing retained output. Refreshes automatically.";
    const text = result.text || "This log is currently empty.";
    if ($("log-content").textContent !== text) {
      const position = $("log-content").scrollTop;
      $("log-content").textContent = text;
      $("log-content").scrollTop = position;
    }
  } catch (error) { if (current.id === id) $("log-content").textContent = "Could not load log: " + error.message; }
}

async function refreshData(version) {
  try {
    const list = await get("api/runs");
    if (version !== refreshVersion) return;
    runs = list.runs;
    if (!selectedRun() && runs.length) history.replaceState(null, "", "#" + encodeURIComponent(runs[0].id));
    if (JSON.stringify(runs) !== renderedRuns || selectedRun() !== renderedSelection) renderRuns();
    if (!runs.length) {
      current = null;
      rendered = "";
      articleRendered = "";
      disposeArticle();
      $("detail").hidden = true;
      $("empty").hidden = false;
      $("empty").querySelector("p").textContent = "No runs yet. Start a formalization with the autoformalizer run command; its statements, proofs, and reviews will appear here.";
    } else {
      const id = selectedRun();
      const changes = await get(`api/runs/${encodeURIComponent(id)}/changes`);
      if (version !== refreshVersion) return;
      const data = current?.id === id && current.revision === changes.revision
        ? Object.assign(current, changes)
        : await get("api/runs/" + encodeURIComponent(id));
      if (version !== refreshVersion) return;
      if (current?.id !== data.id) {
        $("review-form").reset();
        $("review-message").textContent = "";
        $("file").replaceChildren();
        $("round").replaceChildren();
        $("code").textContent = "Loading…";
        $("log-content").textContent = "Loading…";
      }
      current = data;
      const signature = data.id + ':' + data.revision;
      if (signature !== rendered) { renderDetail(data); rendered = signature; }
      activity(data);
      if (tab === "logs") await loadLog();
      if (tab === "code" && data.worker_active) await loadCode();
    }
    if (version !== refreshVersion) return;
    $("error").hidden = true;
    $("connection").textContent = "Connected";
    $("connection").className = "connected";
  } catch (error) { if (version === refreshVersion) failure(error); }
}

function refresh() {
  clearTimeout(refreshTimer);
  if (refreshPending) {
    refreshAgain = true;
    return refreshPending;
  }
  const version = ++refreshVersion;
  refreshPending = refreshData(version).finally(() => {
    refreshPending = null;
    if (refreshAgain) {
      refreshAgain = false;
      refresh();
    } else {
      refreshTimer = setTimeout(() => { if (!document.hidden) refresh(); }, 5000);
    }
  });
  return refreshPending;
}

$("refresh").addEventListener("click", refresh);
$("search").addEventListener("input", renderRuns);
$("file").addEventListener("change", loadCode);
$("round").addEventListener("change", () => { renderLogOptions(); loadLog(); });
$("log").addEventListener("change", loadLog);
$("review-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!current?.catalog || selectedRun() !== current.id) return;
  const run = current.id, artifact = current.catalog.id;
  const decision = event.submitter?.value;
  if (!["approve", "request_changes"].includes(decision)) return;
  const buttons = [...$("review-form").querySelectorAll("button")];
  buttons.forEach(button => { button.disabled = true; });
  $("review-message").textContent = "Recording review…";
  try {
    const response = await fetch(`api/runs/${encodeURIComponent(run)}/review`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ artifact, decision, reviewer: $("reviewer").value, note: $("review-note").value }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Request failed (${response.status})`);
    if (selectedRun() === run) {
      $("review-note").value = "";
      $("review-message").textContent = "Review recorded.";
      await refresh();
    }
  } catch (error) {
    if (selectedRun() === run) $("review-message").textContent = "Could not record review: " + error.message;
  } finally { buttons.forEach(button => { button.disabled = false; }); }
});
$("copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("code").textContent);
    $("copy").textContent = "Copied";
  } catch { $("copy").textContent = "Select code to copy"; }
  setTimeout(() => { $("copy").textContent = "Copy code"; }, 2000);
});
const tabs = [...document.querySelectorAll("[data-tab]")];
tabs.forEach((button, i) => {
  button.addEventListener("click", () => showTab(button.dataset.tab));
  button.addEventListener("keydown", event => {
    let target = null;
    if (event.key === "ArrowRight") target = (i + 1) % tabs.length;
    if (event.key === "ArrowLeft") target = (i + tabs.length - 1) % tabs.length;
    if (event.key === "Home") target = 0;
    if (event.key === "End") target = tabs.length - 1;
    if (target !== null) { event.preventDefault(); showTab(tabs[target].dataset.tab, true); }
  });
});
window.addEventListener("hashchange", () => { ++refreshVersion; rendered = ""; refresh(); });
refresh();
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
