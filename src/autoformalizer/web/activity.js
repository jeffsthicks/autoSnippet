"use strict";
(async function () {
  const root = document.getElementById("library-activity");
  const params = new URLSearchParams(location.search);
  const active = params.get("contribution");
  const stages = {
    queued: ["Queued", "Waiting to start."],
    formalizing: ["Formalizing", "Astra is working on the Lean proofs."],
    building: ["Building", "Lake is checking the Lean project."],
    matching: ["Reviewing", "Independent correspondence review is underway."],
    indexing: ["Indexing", "The checked declarations are being indexed."],
    revise: ["Changes requested", "The latest checks requested changes."],
    blocked: ["Blocked", "An independent review needs a source clarification."],
    interrupted: ["Interrupted", "The contribution can be resumed."],
    error: ["Error", "The contribution stopped after an error."],
    published: ["Published", ""],
  };
  const verdicts = { pending: "Awaiting review", deferred: "Deferred until the requested article passes",
    match: "Matched", revise: "Changes requested", blocked: "Blocked" };
  let lastResponse = "";
  const articleKey = job => JSON.stringify([job.repository, job.article]);
  async function refresh() {
    const response = await fetch("api/contributions"),
      jobs = await response.json();
    if (!response.ok) return;
    const serialized = JSON.stringify(jobs);
    if (serialized === lastResponse) return;
    const openJobs = new Set([...root.querySelectorAll("details[data-job][open]")].map(card => card.dataset.job));
    const openArticles = new Set([...root.querySelectorAll("details[data-article][open]")].map(card => card.dataset.article));
    const focused = document.activeElement?.tagName === "SUMMARY" ? document.activeElement.parentElement : null;
    const expanded = root.hidden ? !!active || params.get("view") === "contributions" : root.open;
    if (!lastResponse && active) {
      openJobs.add(active);
      const selected = jobs.find(job => job.id === active);
      if (selected) openArticles.add(articleKey(selected));
    }
    lastResponse = serialized;
    const title = document.createElement("summary");
    title.textContent = "Library contributions";
    root.replaceChildren(title);
    root.hidden = false;
    root.open = expanded;
    if (focused === root) title.focus({ preventScroll: true });
    if (!jobs.length) {
      const empty = document.createElement("p");
      empty.textContent = "No library contributions yet.";
      root.append(empty);
    }
    const groups = new Map();
    for (const job of jobs) {
      const key = articleKey(job);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(job);
    }
    for (const [article, attempts] of groups) {
      const group = document.createElement("details");
      group.dataset.article = article;
      group.open = openArticles.has(article);
      const name = document.createElement("summary");
      const latest = attempts[0];
      name.textContent = [latest.repository, latest.title || latest.article, stages[latest.status]?.[0] || latest.status]
        .filter(Boolean).join(" · ");
      if (attempts.length > 1) name.textContent += " · " + attempts.length + " attempts";
      group.append(name);
      const cards = attempts.map(job => renderJob(job, openJobs.has(job.id)));
      group.append(...cards);
      root.append(group);
      if (focused?.dataset.article === article) name.focus({ preventScroll: true });
      const focusedCard = cards.find(card => card.dataset.job === focused?.dataset.job);
      focusedCard?.firstElementChild.focus({ preventScroll: true });
    }
  }
  function renderJob(j, open) {
    const card = document.createElement("details");
    card.dataset.job = j.id;
    card.open = open;
    const [stage, description] = stages[j.status] || [j.status, ""];
    const name = document.createElement("summary");
    const updated = j.updated_at && new Date(1000 * j.updated_at).toLocaleString();
    name.textContent = [stage, j.round && "Round " + j.round, updated, j.id.slice(0, 8)].filter(Boolean).join(" · ");
    card.append(name);
    const text = document.createElement("p");
    text.textContent =
      j.status === "published" ? "Library " + j.revision.slice(0, 12) : j.detail || description;
    if (j.status === "matching" && j.reviews?.length) {
      const completed = j.reviews.filter(review => review.verdict !== "pending").length;
      text.textContent += ` ${completed} of ${j.reviews.length} reviewed.`;
    }
    card.append(text);
    if (j.reviews?.length) {
      const list = document.createElement("ul");
      for (const review of j.reviews) {
        const row = document.createElement("li"), link = document.createElement("a");
        link.href = "articles?" + new URLSearchParams({ contribution: j.id, article: review.key || review.article });
        const title = review.article === j.article && (!review.repository || review.repository === j.repository)
          ? j.title || j.article : review.article;
        link.textContent = [review.repository, title].filter(Boolean).join(" / ");
        row.append(link, verdicts[review.verdict] || review.verdict);
        list.append(row);
      }
      card.append(list);
    }
    const a = document.createElement("a");
    a.textContent = "Read passages and review progress";
    a.href = "articles?contribution=" + j.id;
    card.append(a);
    for (const id of j.annotations || []) {
      const published = document.createElement("a");
      published.href = "articles?id=" + id;
      published.textContent = "Open published annotation";
      card.append(published);
    }
    if (j.status !== "published" && j.status !== "Source preview" && !j.running) {
      const label = document.createElement("label"),
        input = document.createElement("textarea");
      label.textContent = "Clarification for the next review";
      label.append(input);
      card.append(label);
      const button = document.createElement("button");
      button.textContent = "Resume";
      button.className = "secondary";
      button.onclick = async () => {
        button.disabled = true;
        const r = await fetch("api/contributions/" + j.id + "/resume", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ clarification: input.value }),
        });
        if (!r.ok) { text.textContent = (await r.json()).error; button.disabled = false; }
        else setTimeout(refresh, 500);
      };
      card.append(button);
    }
    return card;
  }
  await refresh();
  setInterval(() => {
    const focused = document.activeElement;
    if (!root.contains(focused) || focused.tagName === "SUMMARY") refresh().catch(() => {});
  }, 5000);
})().catch(() => {});
