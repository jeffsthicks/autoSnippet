"use strict";

const form = document.getElementById("workspace-form");
const fields = form.querySelector("fieldset");
const { title, mode, checkout, remote, branch } = form.elements;
const repositoryField = document.getElementById("workspace-repository");
const branchField = document.getElementById("workspace-branch");
const branchHint = document.getElementById("branch-hint");
const checkoutLabel = document.getElementById("checkout-label");
const checkoutHint = document.getElementById("checkout-hint");
const submit = document.getElementById("workspace-submit");
const message = document.getElementById("workspace-message");
const progress = document.getElementById("import-progress");
const elapsed = document.getElementById("import-elapsed");
const activity = document.getElementById("import-activity");

const importStages = {
  resuming: "Checking the retained checkout before resuming…",
  waiting: "Waiting to start the Git import…",
  cloning: "Cloning the Git repository…",
  checking_companion: "Checking the published companion…",
  building: "Setting up Lean dependencies and running the Lake build…",
  building_modules: "Building library modules for Explorer…",
  indexing: "Indexing Lean declarations for Explorer…",
  registering: "Registering the workspace…",
};

function updateCheckout() {
  const existing = mode.value === "project";
  const importing = mode.value === "remote";
  repositoryField.hidden = branchField.hidden = branchHint.hidden = !importing;
  remote.disabled = branch.disabled = !importing;
  remote.required = importing;
  checkout.required = existing;
  checkoutLabel.textContent = existing ? "Existing checkout path" : "New checkout path (optional)";
  checkoutHint.textContent = existing ? "Enter the root of a Git checkout with a committed Lake configuration."
    : "Leave blank to use the workspace’s default checkout location.";
  submit.textContent = importing ? "Import workspace" : "Create workspace";
}

async function importWorkspace(request) {
  const id = crypto.randomUUID().replaceAll("-", "");
  const started = performance.now();
  let active = true;
  let pollTimer;
  function updateElapsed() {
    const seconds = Math.floor((performance.now() - started) / 1000);
    const duration = seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
    elapsed.textContent = `${duration} elapsed`;
  }
  async function poll() {
    try {
      const status = await read(`api/workspaces/imports/${id}`);
      if (active) {
        const stage = importStages[status.stage];
        if (stage && message.textContent !== stage) message.textContent = stage;
        activity.textContent = status.activity ? `Latest Lake activity · ${status.activity}` : "";
      }
    } catch {
      // The POST reports the outcome even if a progress check misses it.
    } finally {
      if (active) pollTimer = setTimeout(poll, 1500);
    }
  }

  message.textContent = "Starting the Git import…";
  activity.textContent = "";
  progress.hidden = false;
  updateElapsed();
  const elapsedTimer = setInterval(updateElapsed, 1000);
  pollTimer = setTimeout(poll, 500);
  try {
    return await post("api/workspaces", { ...request, progress_id: id });
  } finally {
    active = false;
    clearInterval(elapsedTimer);
    clearTimeout(pollTimer);
    progress.hidden = true;
  }
}

updateCheckout();
mode.addEventListener("change", updateCheckout);
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (fields.disabled) return;
  fields.disabled = true;
  const importing = mode.value === "remote";
  if (!importing) message.textContent = "Creating workspace…";
  try {
    const request = { title: title.value };
    if (checkout.value.trim()) request[mode.value === "project" ? "project" : "directory"] = checkout.value.trim();
    if (importing) {
      request.remote = remote.value.trim();
      if (branch.value.trim()) request.branch = branch.value.trim();
    }
    const result = importing ? await importWorkspace(request) : await post("api/workspaces", request);
    window.location.assign(result.href);
  } catch (error) {
    if (importing && (error instanceof TypeError || error.message.includes("Retry the same Git import"))) {
      submit.textContent = "Retry import";
    }
    message.textContent = importing && error instanceof TypeError
      ? "Lost contact with the dashboard. Reopen it and check the workspace list. If the workspace is missing, submit the same Git import to resume the build."
      : error.message;
    fields.disabled = false;
  }
});
