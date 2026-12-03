'use strict';
const assert = require('assert/strict');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assets = process.argv[2];
const viewerAssets = process.argv[3];
const settle = () => new Promise(resolve => setImmediate(resolve));

async function serviceResponseBehavior() {
  let response;
  const context = vm.createContext({fetch: async () => response});
  vm.runInContext(fs.readFileSync(path.join(viewerAssets, 'service.js'), 'utf8'), context);
  const url = 'api/library/imports';
  response = new Response('');
  await assert.rejects(context.post(url, {order: []}), /unreadable response.*Refresh/);
  response = new Response('{"error":"Reorder each listed library once."}', {status: 422});
  await assert.rejects(context.post(url, {order: []}), /Reorder each listed library once/);
  response = new Response('{"libraries":[]}');
  assert.equal((await context.post(url, {order: []})).libraries.length, 0);
}

async function previewBehavior() {
  const calls = [];
  let active = 0, maximum = 0;
  const context = {AbortController, URLSearchParams, get(url, options) {
    active++;
    maximum = Math.max(maximum, active);
    return new Promise((resolve, reject) => {
      const call = {url, resolve(value) { active--; resolve(value); }};
      calls.push(call);
      options.signal.addEventListener('abort', () => { active--; reject(new Error('Aborted')); }, {once: true});
    });
  }};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(viewerAssets, 'article.js'), 'utf8'), context);
  const loader = context.createLeanLoader({id: 'test'}, [
    {module: 'Proof', declaration: 'first'}, {module: 'Proof', declaration: 'second'},
    {module: 'Offscreen', declaration: 'later'},
  ]);
  assert.equal(calls.length, 0, 'Constructing the loader must not fetch offscreen declarations');
  const first = loader.preview('Proof.lean', 'first');
  const second = loader.preview('Proof.lean', 'second');
  assert.equal(calls.length, 1, 'Declarations in one module share a compact batch');
  const query = new URL(calls[0].url, 'http://local').searchParams;
  assert.deepEqual(query.getAll('declaration'), ['first', 'second']);
  assert(!calls.some(call => call.url.includes('/code?')), 'Preview loading must not fetch full modules');
  calls[0].resolve({origin: 'artifact', previews: {first: {text: 'First'}, second: {text: 'Second'}}});
  assert.equal((await first).preview.text, 'First');
  assert.equal((await second).preview.text, 'Second');
  assert.equal((await loader.preview('Proof.lean', 'first')).preview.text, 'First');
  assert.equal(calls.length, 1, 'Reopening a loaded declaration reuses the result');
  const full = loader.module('Proof.lean');
  assert(calls[1].url.includes('/code?'));
  calls[1].resolve({text: 'Exact original module'});
  assert.equal((await full).text, 'Exact original module');
  assert.equal((await loader.module('Proof.lean')).text, 'Exact original module');
  assert.equal(calls.length, 2);
  await settle();
  const pending = Array.from({length: 6}, (_, i) => loader.preview(`Other${i}.lean`, 'fact'));
  assert.equal(calls.length, 5, 'At most three module requests start at once');
  assert.equal(maximum, 3);
  loader.dispose();
  const cancelled = await Promise.allSettled(pending);
  assert(cancelled.every(result => result.status === 'rejected'), 'Navigation cancels active and queued work');
  assert.equal(calls.length, 5, 'Cancelled queued requests never start');
}

async function refreshBehavior() {
  class Node {
    constructor() { this.children = []; this.value = ''; this.textContent = ''; }
    addEventListener() {}
    setAttribute() {}
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    querySelectorAll() { return []; }
    querySelector() { return new Node(); }
    reset() {}
  }
  const nodes = new Map(), requests = [], events = {};
  let articleRenders = 0;
  const context = {
    AbortSignal, URLSearchParams,
    document: {hidden: false, createElement: () => new Node(),
      getElementById(id) { if (!nodes.has(id)) nodes.set(id, new Node()); return nodes.get(id); },
      querySelectorAll: () => [], addEventListener() {}},
    window: {addEventListener: (event, callback) => { events[event] = callback; }},
    location: {href: 'http://localhost:3401/cellular/activity', hash: '#a'}, history: {},
    setTimeout: () => 1, clearTimeout() {},
    disposeArticle() {}, renderArticle() { articleRenders++; },
    fetch(url) {
      const pathname = new URL(url, context.location.href).pathname;
      return new Promise(resolve => requests.push({url: pathname, done: false, resolve}));
    },
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(assets, 'app.js'), 'utf8'), context);
  const run = id => ({id, status: 'model_matched', source_ids: ['source'], created_at: 1});
  const data = (id, revision, code = 'same', review = 'pending') => ({
    ...run(id), revision, code_revision: code, updated_at: 2, sources: [{id: 'source', text: 'Original mathematics'}],
    files: [], evidence: [], warnings: [], article: [], human_review: review, file_origin: 'artifact',
  });
  async function reply(url, body) {
    await settle();
    const request = requests.find(value => value.url === '/cellular' + url && !value.done);
    assert(request, 'Expected request: ' + url);
    request.done = true;
    request.resolve({ok: true, json: async () => body});
    await settle();
  }
  assert.equal(requests.length, 1);
  assert.equal(vm.runInContext('refresh() === refresh()', context), true);
  assert.equal(requests.length, 1, 'Repeated refreshes cannot start overlapping requests');
  await reply('/api/runs', {runs: [run('a')]});
  await reply('/api/runs/a/changes', {revision: 'one'});
  await reply('/api/runs/a', data('a', 'one'));
  // Repeated clicks coalesce into one follow-up refresh.
  await reply('/api/runs', {runs: [run('a')]});
  await reply('/api/runs/a/changes', {revision: 'one', code_revision: 'same'});
  assert.equal(requests.filter(value => value.url === '/cellular/api/runs/a').length, 1,
    'An unchanged revision must not download full details again');
  assert.equal(articleRenders, 1);
  vm.runInContext('refresh()', context);
  await reply('/api/runs', {runs: [run('a')]});
  await reply('/api/runs/a/changes', {revision: 'review'});
  await reply('/api/runs/a', data('a', 'review', 'same', 'approve'));
  assert.equal(articleRenders, 1, 'Human-review changes must not rebuild mathematical content');
  assert.equal(vm.runInContext('current.human_review', context), 'approve');
  vm.runInContext('refresh()', context);
  await reply('/api/runs', {runs: [run('a')]});
  await reply('/api/runs/a/changes', {revision: 'code'});
  await reply('/api/runs/a', data('a', 'code', 'edited', 'approve'));
  assert.equal(articleRenders, 2, 'Working-code changes refresh the article previews');
  vm.runInContext('refresh()', context);
  context.location.hash = '#b';
  events.hashchange();
  await reply('/api/runs', {runs: [run('a'), run('b')]});
  await reply('/api/runs', {runs: [run('a'), run('b')]});
  await reply('/api/runs/b/changes', {revision: 'new'});
  await reply('/api/runs/b', data('b', 'new'));
  assert.equal(vm.runInContext('current.id', context), 'b', 'Navigation wins over an older refresh');
  assert(requests.every(value => value.done));
}

function sharedDeclarationBehavior() {
  const context = {assert, document:{addEventListener() {}, createElementNS() { return {dataset:{}, remove() {}}; }},
    $: () => ({append() {}})};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(viewerAssets, 'board.js'), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(assets, 'explorer.js'), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(viewerAssets, 'library-explorer.js'), 'utf8'), context);
  vm.runInContext(`
    const same = [{module:'A', name:'value'}, {module:'B', name:'value'}];
    const indexed = libraryBoardNode({node:{module:'A', fields:[], dependencies:same}});
    assert.equal(indexed.node.components.length, 2);
    assert.equal(indexed.names.get('value'), null);
    assert.notEqual(libraryBoardKey(same[0]), libraryBoardKey(same[1]));
    boardResize = {unobserve() {}};
    createCard = (path, parent) => ({name:path.at(-1), path, parent, links:new Map(), node:{remove() {}}});
    loadCard = layoutBoard = markComponent = () => {};
    focusCard = card => { activeCard = card; };
    for (const nestedFirst of [false, true]) {
      boardCards.clear();
      const direct = ["add_zero", "Nat"], nested = ["add_zero", "OfNat.ofNat", "Nat"];
      openBoardPath(nestedFirst ? nested : direct);
      const nat = activeCard;
      openBoardPath(nestedFirst ? direct : nested);
      followComponent(boardCards.get("OfNat.ofNat"), "Nat");
      assert.equal(activeCard, nat);
      assert.equal(boardCards.size, 3);
      assert.equal(boardCards.get("add_zero").links.size, 2);
      assert.equal(boardCards.get("OfNat.ofNat").links.size, 1);
      followComponent(nat, "Nat.succ");
      followComponent(activeCard, "Nat");
      closeBranch(boardCards.get("OfNat.ofNat"));
      assert.equal(boardCards.get("Nat"), nat);
      assert.equal(nat.path.join("/"), "add_zero/Nat");
      assert(boardCards.has("Nat.succ"));
      closeBranch(nat);
      assert.equal(boardCards.size, 1);
    }
    assert.equal(excerptContext("Before\\n\\nText before \\[x=y\\] after\\n\\nNext", "x=y"),
      "Text before \\[x=y\\] after");
    assert.equal(excerptContext("same same", "same"), null);
    assert.equal(excerptContext("text", "missing"), null);
    assert.equal(reviewState(undefined, "Mathlib"), "mathlib");
    assert.equal(reviewState(undefined, "Tau Ceti"), "soft");
    assert.equal(reviewState("pending", "Mathlib"), "pending");
    assert.equal(reviewState("approve", "Tau Ceti"), "approve");
  `, context);
}

(async () => {
  sharedDeclarationBehavior();
  await serviceResponseBehavior();
  await previewBehavior();
  await refreshBehavior();
})().catch(error => { console.error(error); process.exitCode = 1; });
