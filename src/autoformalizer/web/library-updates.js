"use strict";

function libraryUpdatePanel(onPublished) {
  const url = "api/library/updates";
  const packages = element("select"), ref = element("input"), history = element("select");
  const check = element("button", "secondary", "Check upstream");
  const form = element("form", "library-filters");
  const report = element("div", "library-update-report");
  const status = element("p", "muted");
  status.setAttribute("role", "status");
  ref.placeholder = "Default branch";
  ref.maxLength = 240;
  const field = (label, input) => {
    const wrapper = element("label", "", label);
    wrapper.append(input);
    return wrapper;
  };
  form.append(field("Library", packages), field("Branch, tag or commit", ref), check);
  const previous = field("Update history", history);
  previous.hidden = true;
  const panel = details("Library updates", form, previous, status, report);
  panel.classList.add("library-updates");
  panel.id = "library-updates";
  let busy = false, loaded = false;
  const labels = {
    queued: "Queued", up_to_date: "Already on the published pin", available: "Candidate found",
    discovered: "Overlap review ready", ready: "Checked and ready to publish", published: "Published",
    check_failed: "Upstream check failed", discover_failed: "Overlap review failed", recover_failed: "Recovery needs attention",
    prepare_failed: "Preparation needs attention", publish_failed: "Publication needs attention",
  };
  const stateLabel = (state) => state.interrupted ? "Interrupted" : labels[state.status] || "In progress";

  function setPackages(rows) {
    const selected = packages.value;
    packages.replaceChildren();
    for (const row of rows.filter((item) => item.updatable)) {
      const option = element("option", "", row.name);
      option.value = row.id;
      packages.append(option);
    }
    if (Array.from(packages.options).some((option) => option.value === selected)) packages.value = selected;
    packages.disabled = check.disabled = busy || !packages.options.length;
  }

  async function loadHistory(selected) {
    const { updates } = await read(url);
    if (!updates.length) return;
    history.replaceChildren();
    for (const update of updates) {
      const option = element("option", "", `${update.library} · ${stateLabel(update)} · ${new Date(update.updated_at * 1000).toLocaleString()}`);
      option.value = update.id;
      history.append(option);
    }
    if (selected) history.value = selected;
    previous.hidden = false;
    await showSelected();
  }

  function value(parent, label, value) {
    if (value === undefined) return;
    const line = element("p");
    line.append(element("strong", "", label + " "), document.createTextNode(value));
    parent.append(line);
  }

  function render(state, pending = false) {
    report.replaceChildren();
    report.append(element("h3", "", `${state.library} · ${pending && state.interrupted ? "Starting" : stateLabel(state)}`));
    const facts = element("div", "library-update-facts");
    value(facts, "Published pin", state.current_pin || "Reference checkout");
    value(facts, "Candidate pin", state.candidate_pin);
    if (state.toolchain) {
      value(facts, "Published Lean toolchain", state.toolchain.published);
      value(facts, "Candidate Lean toolchain", state.toolchain.candidate);
    }
    value(facts, "Checked library commit", state.checked_revision);
    if (state.phase) value(facts, "Last step", state.phase);
    if (state.affected !== undefined) value(facts, "Correspondences checked", `${state.checked} of ${state.affected}`);
    report.append(facts);
    if (state.pin_changes?.length) {
      const list = element("ul");
      for (const pin of state.pin_changes)
        list.append(element("li", "", `${pin.package} · ${pin.published?.slice(0, 12) || "new dependency"} → ${pin.candidate?.slice(0, 12) || "removed"}`));
      report.append(details("Lake pin changes", list));
    }
    if (state.detail) report.append(element("pre", "source-code", state.detail));
    if (typeof state.original_build_passed === "boolean")
      report.append(element("p", "", state.original_build_passed ? "The original Lean sources built on the new pins." : "Compiler compatibility repairs were needed."));
    if (state.axiom_check)
      report.append(element("p", "", `Lean axiom audit ${state.axiom_check.passed ? "passed" : "failed"} for ${state.axiom_check.declarations} local declarations.`));
    if (state.adoption_summary) report.append(details("Changes reported by the author", element("pre", "source-code", state.adoption_summary)));
    if (state.assessments?.length) {
      const list = element("ul");
      state.assessments.forEach((entry, index) => {
        const item = element("li");
        const id = state.annotations?.[index] || entry.annotation;
        item.append(link(entry.article, `articles?${new URLSearchParams({ id })}`),
          document.createTextNode(` · ${entry.verdict} · ${entry.summary}`));
        list.append(item);
      });
      report.append(details("Independent correspondence assessments", list));
    }
    const choices = [];
    if (state.discovery) {
      const review = state.discovery;
      const group = element("div");
      group.append(element("p", "", review.summary), element("p", "muted",
        `${review.coverage_count} source records reviewed. ${review.candidates.length} unproved suggestions passed module checks.`));
      if (review.recovered) group.append(element("p", "muted", "Recovered from the saved discovery response."));
      if (review.missing_details)
        group.append(element("p", "muted", `${review.missing_details} source records still need concrete overlap proposals.`));
      if (review.excluded?.length) {
        const excluded = element("ul");
        for (const candidate of review.excluded) {
          excluded.append(element("li", "", `${candidate.local_module}.${candidate.local_declaration} → ${candidate.external_declaration}. ${candidate.module_checks.join(". ")}.`));
        }
        group.append(details(`${review.excluded.length} excluded by module checks`, excluded));
      }
      for (const candidate of review.candidates) {
        const label = element("div"), toggle = element("input");
        toggle.type = "checkbox";
        toggle.value = candidate.id;
        toggle.disabled = pending || ["published", "ready"].includes(state.status) || candidate.relationship === "related";
        toggle.checked = (state.selection || []).includes(candidate.id);
        label.append(field("Include in preparation", toggle));
        choices.push(toggle);
        const entry = details(`${candidate.local_declaration} → ${candidate.external_declaration} · ${candidate.relationship}`,
          element("p", "", candidate.reason), element("p", "", candidate.statement), element("p", "muted", candidate.obstacles), label);
        group.append(entry);
      }
      report.append(details("Overlap suggestions", group));
    }
    if (pending || state.status === "published" || state.status === "up_to_date") return;
    const actions = element("div", "library-update-actions");
    function add(title, action, fields = () => ({})) {
      const button = element("button", action === "publish" ? "review-approve" : "secondary", title);
      button.type = "button";
      button.addEventListener("click", () => start({ id: state.id, action, ...fields() }));
      actions.append(button);
    }
    if (["queued", "check_failed", "check_running"].includes(state.status)) {
      add("Retry upstream check", "check");
    } else {
      if (state.retained_response || state.status === "recover_running")
        add("Recover saved review", "recover");
      if (["available", "discovered", "discover_failed", "discover_running", "recover_failed", "prepare_failed"].includes(state.status))
        add(state.discovery || state.retained_response ? "Run discovery again" : "Discover overlaps", "discover");
      if (!["ready", "publish_running", "recover_running"].includes(state.status)) {
        const notes = element("textarea");
        notes.maxLength = 3000;
        notes.rows = 2;
        actions.append(field("Preparation guidance (optional)", notes));
        const resuming = state.interrupted && state.status === "prepare_running";
        const retryLabel = state.review_attempt ? "Resume preparation" : "Retry preparation";
        add(resuming ? retryLabel : "Prepare update", "prepare",
          () => ({ selection: choices.filter((input) => input.checked).map((input) => input.value), notes: notes.value.trim() }));
      }
      if (["ready", "publish_failed", "publish_running"].includes(state.status)) add("Publish checked update", "publish");
    }
    report.append(actions);
  }

  async function inspect(id, since) {
    let state;
    let waiting = 0;
    for (;;) {
      state = await read(`${url}/${id}`);
      const starting = since !== undefined && state.updated_at <= since && waiting++ < 10;
      render(state, starting || state.running);
      if (!starting && !state.running) return state;
      await new Promise((resolve) => setTimeout(resolve, 1250));
    }
  }

  async function showSelected() {
    if (busy || !history.value) return;
    busy = true;
    history.disabled = check.disabled = true;
    try {
      await inspect(history.value);
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy = history.disabled = false;
      check.disabled = !packages.options.length;
    }
  }

  async function start(body) {
    if (busy) return;
    busy = true;
    history.disabled = check.disabled = true;
    for (const control of report.querySelectorAll("button, input, textarea")) control.disabled = true;
    status.textContent = "Working…";
    try {
      const started = await post(url, body);
      const result = await inspect(started.id, started.updated_at);
      if (result.status === "published") await onPublished();
      status.textContent = "";
      busy = false;
      await loadHistory(started.id);
    } catch (error) {
      status.textContent = error.message;
      if (history.value) {
        try {
          render(await read(`${url}/${history.value}`));
        } catch (_) {}
      }
    } finally {
      busy = history.disabled = false;
      check.disabled = !packages.options.length;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    start({ action: "check", library: packages.value, ref: ref.value.trim() });
  });
  history.addEventListener("change", showSelected);
  panel.addEventListener("toggle", async () => {
    if (!panel.open || loaded) return;
    loaded = true;
    try {
      await loadHistory();
    } catch (error) {
      loaded = false;
      status.textContent = error.message;
    }
  });
  if (location.hash === "#library-updates") panel.open = true;
  return { node: panel, setPackages };
}
