"use strict";

let explorerRun = "", pairKey = "", explorerPairs = [], explorerCache = new Map();
let explorerEpoch = 0, passageSerial = 0, passageIdentity = "";
let explorerPassageSearch;
const decisionTitle = {approve:"Approved", request_changes:"Changes requested", pending:"Marked unreviewed",
  mathlib:"Automatically approved · Mathlib", soft:"Soft approval · Tau Ceti"};
const savingReviews = new Set();

function reviewState(decision, library) {
  if (decision) return decision;
  if (library === "Mathlib") return "mathlib";
  if (library === "Tau Ceti") return "soft";
  return "pending";
}

function pairState(data, match) {
  const key = correspondenceKey(match);
  const record = (data.catalog?.pair_reviews || []).findLast(r => correspondenceKey(r) === key);
  const library = data.catalog?.provenance?.revision_of ? null : data.pair_libraries?.[match.declaration];
  return reviewState(record?.decision, library);
}

function needsReview(state) { return state === "pending" || state === "soft"; }

function pairHistory() {
  return (current.catalog?.pair_reviews || []).filter(item => correspondenceKey(item) === pairKey);
}

function updatePairReview() {
  const states = explorerPairs.map(m => pairState(current, m));
  const pair = explorerPairs.find(m => correspondenceKey(m) === pairKey);
  const soft = states.filter(s => s === "soft").length;
  $("pair-progress").textContent = states.filter(s => !needsReview(s)).length + " of " + states.length +
    " pairs reviewed" + (soft ? " · " + soft + " provisional" : "");
  $("pair-review-target").textContent = pair.source_id + " ↔ " + pair.declaration;
  $("pair-history").replaceChildren(...pairHistory().map(r => element("p", "review-record",
    decisionTitle[r.decision] + " · " + r.reviewer + " · " + date(r.created_at) + (r.note ? " — " + r.note : ""))));
  $("pair-next").disabled = !explorerPairs.some((m, i) => correspondenceKey(m) !== pairKey && needsReview(states[i]));
  for (const [i, m] of explorerPairs.entries()) {
    const decision = states[i] === "pending" ? null : states[i];
    $("pair-select").options[i].textContent = (decision ? decisionTitle[decision] + " · " : "") + m.source_id + " → " + m.declaration;
  }
  for (const card of boardCards.values()) renderCardReviews(card);
}

function nodeData(name) {
  if (!explorerCache.has(name)) {
    const cache = explorerCache, artifact = current.artifact;
    const promise = get("api/runs/" + encodeURIComponent(current.id) + "explorer?name=" + encodeURIComponent(name))
      .then(data => {
        if (data.artifact !== artifact) throw new Error("The artifact changed. Refresh to inspect its declarations.");
        return data;
      })
      .catch(error => { cache.delete(name); throw error; });
    cache.set(name, promise);
  }
  return explorerCache.get(name);
}

function renderCardReviews(card) {
  if (!current?.catalog || current.artifact !== card.artifact) return;
  renderReviewBoxes(card.reviews, card.name, explorerPairs.filter(m => m.declaration === card.name), card);
}

function renderReviewBoxes(reviews, name, matches, card) {
  const run = current.id, artifact = current.artifact;
  reviews.replaceChildren();
  for (const match of matches.length ? matches : [null]) {
    const module = match?.module || card?.module;
    const key = JSON.stringify([current.id, current.artifact, match?.source_id, module, name]);
    const record = match ? null : (current.catalog.component_reviews || []).findLast(
      r => r.module === module && r.declaration === name);
    const state = match ? pairState(current, match) : reviewState(record?.decision, card?.library);
    const label = element("label", "card-review");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = state === "approve" || state === "mathlib";
    box.indeterminate = state === "soft";
    box.disabled = !module || savingReviews.has(key);
    const subject = match ? "Correspondence · " + match.source_id : "Component";
    const status = !module ? (card?.loading ? "Loading" : "Outside index") :
      state === "pending" ? (match ? "Approve correspondence" : "Mark component reviewed") : decisionTitle[state];
    label.append(box, element("span", "", status));
    label.title = subject;
    box.setAttribute("aria-label", subject + " · " + status);
    reviews.append(label);
    if (match && card && (matches.length > 1 || correspondenceKey(match) !== pairKey)) {
      label.append(element("small", "muted", match.source_id));
    }
    box.addEventListener("change", async () => {
      if (run !== selectedRun() || current?.artifact !== artifact || savingReviews.has(key)) return;
      const decision = box.checked ? "approve" : "pending";
      savingReviews.add(key); box.disabled = true; reviews.reviewError = "";
      let saved = false;
      try {
        const result = await fetch("api/runs/" + encodeURIComponent(run) + (match ? "/pair-review" : "/component-review"),
          {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({
            artifact, module, declaration:name, source_id:match?.source_id, decision,
            reviewer:$("pair-reviewer").value.trim() || "Local reviewer", note:""})});
        if (!result.ok) throw new Error((await result.json()).error || "Could not save review");
        saved = true;
      } catch (error) { reviews.reviewError = error.message; }
      finally { savingReviews.delete(key); }
      if (saved) await refresh();
      if (reviews.isConnected && current?.id === run && current.artifact === artifact) {
        renderReviewBoxes(reviews, name, matches, card);
      }
    });
  }
  if (reviews.reviewError) reviews.append(element("p","muted",reviews.reviewError));
}

async function renderRunCard(card) {
  const name = card.name, run = current, target = card.content;
  const {node, indexed} = await nodeData(name);
  if (!card.node.isConnected) return;
  target.replaceChildren();
  if (!node) {
    target.append(element("p", "muted", indexed ? "This component is outside the indexed depth or size." :
      "This artifact has no compiler index yet. The frozen declaration is shown below."));
    if (!indexed) {
      if (!run.library_explorer) target.append(element("p", "muted", "Use Prepare explorer index above to expand declarations."));
      const m = explorerPairs.find(x => x.declaration === name);
      if (m) {
        const file = m.module.replaceAll(".", "/") + ".lean";
        const result = await get("api/runs/" + encodeURIComponent(run.id) + "/previews?" + new URLSearchParams({file, declaration:name}));
        if (card.node.isConnected) target.append(element("pre", "explorer-term",
          result.previews[name]?.text || "Declaration preview unavailable."));
      }
    }
    return;
  }
  card.module = node.module; card.library = node.review_library;
  card.origin.textContent = node.kind + (node.module ? " · " + node.module : "");
  const info = element("p", "binder-info muted"); info.setAttribute("role", "status");
  const resolve = name => node.components.includes(name) && name;
  target.append(element("h5", "", "Type"), renderTerm(node.signature, card, resolve, info));
  if (node.body) target.append(element("h5", "", "Definition"), renderTerm(node.body, card, resolve, info));
  target.append(info);
  for (const relation of node.specializations || []) {
    target.append(element("h5", "", "Specializes"), componentButton(relation.target, relation.target, card));
    const evidence = element("details", "card-components");
    evidence.append(element("summary", "", "Lean-checked equality"), element("pre", "explorer-term", relation.statement),
      element("p", "muted", "Supplemental theorem · " + relation.theorem),
      element("p", "muted", "Axioms · " + (relation.axioms.join(", ") || "none")));
    target.append(evidence);
  }
  if (node.components.length) {
    const components = element("details", "card-components");
    components.open = node.components.length <= 4;
    components.append(element("summary", "", "Components (" + node.components.length + ")"));
    for (const n of node.components) components.append(componentButton(n, n, card));
    target.append(components);
  }
  for (const match of explorerPairs.filter(m => m.declaration === name && correspondenceKey(m) !== pairKey)) {
    target.append(textButton("Review with " + match.source_id, () => selectPair(correspondenceKey(match))));
  }
  const file = node.module?.replaceAll(".", "/") + ".lean";
  if (run.files.includes(file)) target.append(textButton("Open frozen module", () => { $("file").value = file; showTab("code", true); }));
}

// Include the surrounding paragraph so an excerpt inside a displayed formula
// retains its TeX delimiters and reads in context.
function excerptContext(text, excerpt) {
  const at = text.indexOf(excerpt);
  if (at < 0 || text.indexOf(excerpt, at + 1) >= 0) return null;
  const previous = text.lastIndexOf("\n\n", at);
  const next = text.indexOf("\n\n", at + excerpt.length);
  return text.slice(previous < 0 ? 0 : previous + 2, next < 0 ? text.length : next).trim();
}

function showCardPassage(name) {
  const pair = explorerPairs.find(m => correspondenceKey(m) === pairKey);
  if (!pair) return;
  const source = current.sources.find(s => s.id === pair.source_id);
  const candidates = declaration => {
    const original = current.catalog.correspondence.matches.filter(
      m => m.source_id === pair.source_id && m.declaration === declaration);
    const fine = current.fine_correspondence?.status === "available"
      ? current.fine_correspondence.matches.filter(m => m.source_id === pair.source_id && m.declaration === declaration && m.source_excerpt) : [];
    const excerpts = [...new Set((fine.length ? fine : original).map(m => m.source_excerpt).filter(Boolean))];
    return {excerpts, secondary: fine.some(m => m.annotation_origin === "secondary_model"),
      contexts: [...new Set(excerpts.map(e => excerptContext(source?.text || "", e)).filter(Boolean))]};
  };
  const own = candidates(name);
  const fallback = name !== pair.declaration && !own.contexts.length ? candidates(pair.declaration) : null;
  const {excerpts, contexts, secondary} = fallback?.contexts.length ? fallback : own;
  const identity = JSON.stringify([current.id, pairKey, name, contexts, secondary]);
  if (identity === passageIdentity) return;
  passageIdentity = identity;
  const serial = ++passageSerial, epoch = explorerEpoch;
  const passage = $("pair-passage");
  passage.dataset.searchSource = pair.source_id;
  window.MathJax?.typesetClear?.([passage]);
  $("pair-excerpt").textContent = excerpts.join("\n\n");
  $("pair-excerpt-detail").hidden = !excerpts.length;
  let label, text;
  if (contexts.length) {
    label = secondary ? "Passage linked by secondary model annotation" : "Passage linked by correspondence review";
    if (fallback?.contexts.length) label = "No passage linked to " + name +
      " in this source · showing the selected statement’s passage. " + label;
    text = contexts;
  } else {
    const root = name === pair.declaration;
    label = root ? "Source-level match · no specific passage identified" :
      "No passage linked to " + name + " in this source · showing the selected statement’s source";
    const rows = (current.article || []).filter(r => r.source_id === pair.source_id && !r.warning);
    text = [[...new Set(rows.map(r => r.text))].join("\n\n") ||
      (source?.text || "").replace(/^(?:%[^\n]*\n|\s*\n)+/, "")];
  }
  $("pair-passage-label").textContent = label;
  passage.replaceChildren(...text.map(t => articleProse(readerText(t, sourceTitle(source)))));
  passage.scrollTop = 0;
  if (text.some(t => /[\\$]/.test(t))) {
    const presentation = current.presentation || {};
    mathQueue = mathQueue.catch(() => {}).then(async () => {
      if (!window.MathJax?.startup?.promise) return;
      await MathJax.startup.promise;
      if (epoch !== explorerEpoch || serial !== passageSerial) return;
      configureArticleMath(presentation);
      await MathJax.typesetPromise([passage]);
    }).catch(() => {});
  }
}

function selectPair(key) {
  const match = explorerPairs.find(m => correspondenceKey(m) === key);
  if (!match) return;
  explorerPassageSearch?.clear();
  pairKey = key; ++explorerEpoch;
  $("pair-select").value = key;
  $("pair-id").textContent = match.source_id;
  const shared = $("shared-explorer");
  shared.hidden = !current.library_explorer;
  if (current.library_explorer) {
    shared.href = runExplorerLink(match);
    shared.textContent = current.library_revision ? "Open in library Explorer" : "Find in current Explorer";
  }
  const source = current.sources.find(s => s.id === match.source_id);
  const originals = current.catalog.correspondence.matches.filter(m => correspondenceKey(m) === key);
  $("pair-source").textContent = source?.text || "";
  passageIdentity = "";
  $("pair-explanation").textContent = originals.map(m => m.explanation).join("\n");
  $("pair-note").value = ""; $("pair-message").textContent = "";
  const showBoard = !current.library_explorer || !!current.explorer_revision;
  $("definition-board").hidden = !showBoard;
  $("board-title").textContent = current.library_explorer ? "Archived definition board" : "Definition board";
  resetBoard(showBoard ? match.declaration : null);
  if (!showBoard) showCardPassage(match.declaration);
  const url = new URL(location.href);
  url.searchParams.set("view", "explorer");
  url.searchParams.set("source", match.source_id);
  url.searchParams.set("decl", match.declaration);
  history.replaceState(null, "", url);
  updatePairReview();
}

function renderExplorer(data) {
  const pairs = data.catalog?.correspondence?.matches || [];
  $("explorer-work").hidden = !pairs.length;
  $("explorer-empty").hidden = !!pairs.length;
  if (!pairs.length) {
    explorerPassageSearch?.clear();
    $("explorer-empty").textContent = "Select an admitted run to explore and review its matched statements.";
    explorerRun = ""; ++explorerEpoch; return;
  }
  const job = data.explorer_job || {};
  const button = $("prepare-explorer");
  button.hidden = !!data.library_explorer;
  $("explorer-index-status").hidden = !!data.library_explorer;
  button.disabled = job.status === "running";
  button.textContent = job.status === "running" ? "Preparing explorer…" :
    data.explorer_revision ? "Rebuild explorer index" : "Prepare explorer index";
  $("explorer-index-status").textContent = job.status === "error" ? "Preparation failed: " + job.error :
    job.status === "complete" ? "Index ready · " + job.declarations + " declarations" :
    job.status === "running" ? "Building and indexing the stored project…" :
    data.explorer_revision ? "Index ready" : "Index needed to expand definitions";
  const id = data.id + "/" + data.artifact + "/" + data.explorer_revision;
  if (id === explorerRun) { updatePairReview(); if (activeCard) showCardPassage(activeCard.name); return; }
  explorerRun = id; explorerCache = new Map();
  explorerPairs = [...new Map(pairs.map(m => [correspondenceKey(m), m])).values()];
  $("pair-select").replaceChildren(...explorerPairs.map(m => {
    const opt = element("option"); opt.value = correspondenceKey(m); return opt;
  }));
  const initial = new URLSearchParams(location.search);
  const first = explorerPairs.find(m => m.source_id === initial.get("source") && (!initial.has("decl") || m.declaration === initial.get("decl")));
  selectPair(correspondenceKey(first || explorerPairs[0]));
}

function runExplorerLink(match) {
  const params = current.library_revision
    ? {revision:current.library_revision, module:match.module, declaration:match.declaration}
    : {search:match.declaration};
  return "explorer?" + new URLSearchParams(params);
}

function openExplorerPair(match) {
  if (current?.library_explorer) {
    location.assign(runExplorerLink(match));
    return;
  }
  showTab("explorer", true);
  if (pairKey !== correspondenceKey(match)) selectPair(correspondenceKey(match));
}

document.addEventListener("DOMContentLoaded", () => {
  setupBoard({
    nodeData, render: renderRunCard, onSelect: showCardPassage, afterLoad: renderCardReviews,
    onCreate(card) {
      card.artifact = current.artifact;
      card.reviews = element("div", "card-reviews");
      card.node.append(card.reviews);
      renderCardReviews(card);
    },
  });
  explorerPassageSearch = watchPassageSelection($("pair-passage").parentElement);
  $("prepare-explorer").addEventListener("click", async () => {
    if (!current?.artifact || current.id !== selectedRun()) return;
    const run = current.id, artifact = current.artifact;
    $("prepare-explorer").disabled = true;
    $("explorer-index-status").textContent = "Starting explorer preparation…";
    try {
      const response = await fetch("api/runs/" + encodeURIComponent(run) + "/prepare-explorer", {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({artifact})});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      await refresh();
    } catch (error) {
      if (current?.id === run && current.artifact === artifact) {
        $("prepare-explorer").disabled = false;
        $("explorer-index-status").textContent = "Preparation failed: " + error.message;
      }
    }
  });
  $("pair-article").addEventListener("click", () => {
    const card = [...$("statements").querySelectorAll("[data-review-pair]")].find(c => c.dataset.reviewPair === pairKey);
    showTab("matching", true);
    if (card) { card.scrollIntoView({block: "center"}); card.focus({preventScroll: true}); }
  });
  $("pair-select").addEventListener("change", event => selectPair(event.target.value));
  $("pair-next").addEventListener("click", () => {
    const i = explorerPairs.findIndex(m => correspondenceKey(m) === pairKey);
    const next = [...explorerPairs.slice(i + 1), ...explorerPairs.slice(0, i)].find(m => needsReview(pairState(current, m)));
    if (next) selectPair(correspondenceKey(next));
  });
  $("pair-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (!current?.catalog || current.id !== selectedRun()) return;
    const [source_id, module, declaration] = JSON.parse(pairKey);
    const run = current.id, key = pairKey, decision = event.submitter?.value;
    if (!["approve", "request_changes"].includes(decision)) return;
    const buttons = [...$("pair-form").querySelectorAll("button[type=submit]")];
    buttons.forEach(b => { b.disabled = true; });
    try {
      const response = await fetch("api/runs/" + encodeURIComponent(run) + "/pair-review", {method:"POST",
        headers:{"Content-Type":"application/json"}, body:JSON.stringify({artifact:current.artifact,
          source_id,module,declaration,decision,reviewer:$("pair-reviewer").value.trim() || "Local reviewer",note:$("pair-note").value})});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      if (selectedRun() === run && key === pairKey) { $("pair-note").value = ""; $("pair-message").textContent = "Pair review recorded."; }
      await refresh();
    } catch (error) { if (selectedRun() === run && key === pairKey) $("pair-message").textContent = error.message; }
    finally { buttons.forEach(b => { b.disabled = false; }); }
  });
});
