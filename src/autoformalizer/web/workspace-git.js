"use strict";

{
  const url = "api/workspace/git";
  const byId = id => document.getElementById("git-" + id);
  const statusPanel = byId("status");
  const message = byId("message");
  const changes = byId("changes");
  const refresh = byId("refresh");
  const stage = byId("stage");
  const unstage = byId("unstage");
  const commit = byId("commit");
  const commitMessage = commit.elements.namedItem("message");
  const push = byId("push");
  const remoteChoice = push.elements.namedItem("remote");
  let state;
  let busy = false;

  function selected(index) {
    return Array.from(changes.querySelectorAll("input:checked"))
      .filter(input => input.dataset.status[index] !== " ")
      .filter(input => index !== 0 || input.dataset.status !== "??")
      .map(input => input.value);
  }

  function controls() {
    refresh.disabled = busy;
    stage.disabled = busy || !!state?.edit_problem || !selected(1).length;
    unstage.disabled = busy || !!state?.edit_problem || !selected(0).length;
    for (const form of [commit, push]) form.querySelector("fieldset").disabled = busy;
    for (const input of changes.querySelectorAll("input")) input.disabled = busy || !!state?.edit_problem;
  }

  function destination() {
    const remote = state.remotes.find(item => item.name === remoteChoice.value);
    byId("destination").textContent = remote
      ? state.branch + " → " + remote.urls.join(", ") + " · " + state.branch
      : "";
    return remote;
  }

  function render(data) {
    state = data;
    statusPanel.hidden = false;
    byId("branch").textContent = (data.branch || "Detached HEAD") + " · " + data.revision.slice(0, 10);
    byId("project").textContent = data.project;
    byId("published").textContent = data.published
      ? "Checked library revision " + data.published.slice(0, 10) + (data.published === data.revision ? "" :
        ". Return the checkout to this revision before starting an annotation or contribution.")
      : "";
    byId("problem").textContent = data.edit_problem;
    changes.replaceChildren();
    if (!data.changes.length) changes.append(element("p", "muted", "Working tree is clean."));
    for (const file of data.changes) {
      const label = element("label", "workspace-git-file");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.value = file.id;
      checkbox.dataset.status = file.status;
      const description = file.status === "??" ? "Untracked" : [
        file.status[0] === " " ? "" : "Staged",
        file.status[1] === " " ? "" : "Unstaged",
      ].filter(Boolean).join(" and ");
      label.append(checkbox, element("code", "", file.path), element("span", "muted", description));
      changes.append(label);
    }
    commit.hidden = !data.snapshot || !!data.edit_problem;
    byId("diff").textContent = data.diff;
    byId("diff-note").hidden = !data.diff_truncated;
    const previous = remoteChoice.value;
    remoteChoice.replaceChildren(...data.remotes.map(item => new Option(item.name, item.name)));
    if (data.remotes.some(item => item.name === previous)) remoteChoice.value = previous;
    push.hidden = !data.remotes.length;
    byId("no-remote").hidden = !!data.remotes.length || !data.branch;
    destination();
    byId("history").replaceChildren(...data.history.map(item => {
      const row = element("li");
      row.append(element("code", "", item.revision.slice(0, 10)), " " + item.subject);
      return row;
    }));
  }

  async function update(request, pending, complete) {
    if (busy) return;
    busy = true;
    controls();
    message.textContent = pending;
    try {
      const result = request && await post(url, { checkout: state.checkout, ...request });
      if (request?.action === "commit") commitMessage.value = "";
      if (result) message.textContent = complete(result);
      render(await read(url));
      if (!result) message.textContent = "";
    } catch (error) {
      message.textContent = (request && message.textContent !== pending ? message.textContent + " " : "") + error.message;
    } finally {
      busy = false;
      controls();
    }
  }

  refresh.addEventListener("click", () => update(null, "Refreshing Git status…"));
  changes.addEventListener("change", controls);
  stage.addEventListener("click", () =>
    update({ action: "stage", paths: selected(1) }, "Staging…", () => "Selected files staged."));
  unstage.addEventListener("click", () =>
    update({ action: "unstage", paths: selected(0) }, "Unstaging…", () => "Selected files unstaged."));
  commit.addEventListener("submit", event => {
    event.preventDefault();
    update({ action: "commit", snapshot: state.snapshot, message: commitMessage.value },
      "Committing…", result => "Committed " + result.revision.slice(0, 10) + ".");
  });
  remoteChoice.addEventListener("change", destination);
  push.addEventListener("submit", event => {
    event.preventDefault();
    const remote = destination();
    if (remote && window.confirm("Push " + state.branch + " to " + remote.name + " (" + remote.urls.join(", ") + ")?")) {
      update({ action: "push", remote: remote.name, destination: remote.destination },
        "Pushing…", result => "Pushed " + result.revision.slice(0, 10) + " to " + remote.name + ".");
    }
  });
  update(null, "Loading Git status…");
}
