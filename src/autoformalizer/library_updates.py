"""Review and publish upstream Lake pin changes in an isolated checkout."""

from contextlib import closing
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import time
import tomllib
import uuid

from . import agents, bridges, contributions, library, library_imports, library_index, verify
from .files import GIT_COMMAND, is_link, link_directory, unlink_directory, atomic_json, digest, external_state, project_files, run_lock, sqlite_uri
from .process import LeanWorkerMemoryError, execute, log_tail
from .lake_project import archived_module_paths, configured_modules, layout


TRANSITIONS = {
    "check": {"queued", "check_failed"},
    "discover": {"available", "discovered", "discover_failed", "recover_failed", "prepare_failed"},
    "recover": {"discover_failed", "recover_failed"},
    "prepare": {"available", "discovered", "discover_failed", "recover_failed", "prepare_failed", "publish_failed", "ready"},
    "publish": {"ready", "publish_failed"},
}
BUILD_INPUTS = {"lean-toolchain", "lakefile.toml", "lakefile.lean", "lake-manifest.json"}


def root(config):
    return external_state(config["state_dir"]) / "library-updates" / digest(config["library"]["name"])


def directory(config, identity):
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity):
        raise ValueError("Unknown library update")
    path = root(config) / identity
    if not (path / "request.local.json").is_file():
        raise ValueError("Unknown library update")
    return path


def load(path):
    return json.loads(path.read_bytes())


def record(path, stage, **fields):
    file = path / "status.json"
    state = load(file) if file.exists() else {}
    state.pop("detail", None)
    state.update(fields, id=path.name, status=stage, updated_at=time.time())
    atomic_json(file, state)
    return state


def view(path, *, full=True):
    try:
        with run_lock(path, preview=True):
            state = load(path / "status.json")
            state["running"] = False
    except ValueError:
        state = load(path / "status.json")
        state["running"] = True
    state["interrupted"] = state["status"].endswith("_running") and not state["running"]
    report = path / "discovery.json"
    if full and report.is_file():
        discovery = load(report)
        state["discovery"] = {"summary": discovery["report"]["summary"],
                              "coverage_count": len(discovery["report"]["coverage"]),
                              "candidates": discovery["report"]["candidates"],
                              "excluded": discovery.get("excluded", []), "recovered": discovery.get("recovered", False),
                              "missing_details": discovery.get("missing_details", 0)}
    if full and state["status"] in {"discover_failed", "recover_failed"}:
        state["retained_response"] = any(path.glob("discovery-*/agent/response.json"))
    return state


def history(config):
    rows = [view(file.parent, full=False) for file in root(config).glob("*/status.json")]
    return sorted(rows, key=lambda row: row["updated_at"], reverse=True)


def request(config, key, ref="HEAD"):
    library.require_writable(config.get("library"))
    if not isinstance(ref, str) or not ref or ref.startswith("-") or len(ref) > 240:
        raise ValueError("Enter a Git branch, tag or full commit")
    library.git(config["library"]["project"], "check-ref-format", "--allow-onelevel", ref)
    base, manifest = library_imports.published_inputs(config)
    inventory = library_imports.inventory(config, manifest, [], upstream=True)
    dependency = next((r for r in inventory["libraries"] + inventory["transitive"] if r["id"] == key), None)
    if not dependency or "upstream" not in dependency:
        raise ValueError("Choose a configured Git-backed library")
    path = root(config) / uuid.uuid4().hex
    path.mkdir(parents=True)
    atomic_json(path / "request.local.json", {"base": base, "dependency": dependency, "ref": ref})
    return record(path, "queued", library_id=key, library=dependency["name"], base=base,
                  current_pin=dependency.get("revision"), ref=ref)


def validate_options(selection, notes):
    if (not isinstance(selection, (list, tuple)) or any(not isinstance(key, str) for key in selection)
            or len(set(selection)) != len(selection) or not isinstance(notes, str) or len(notes) > 3000):
        raise ValueError("Choose unique overlap suggestions and enter up to 3000 characters of guidance")
    return selection, notes


def run(config, identity, action, *, selection=(), notes="", agent=agents.run_agent):
    library.require_writable(config.get("library"))
    path = directory(config, identity)
    if action not in TRANSITIONS:
        raise ValueError("Choose a library update action")
    validate_options(selection, notes)
    with run_lock(path):
        state = load(path / "status.json")
        stage = state["status"]
        if stage not in TRANSITIONS.get(action, ()) and stage != action + "_running":
            if action == "publish" and stage == "published":
                return state
            raise ValueError("This action is unavailable at the current update stage")
        record(path, action + "_running")
        try:
            req = load(path / "request.local.json")
            if action == "check":
                return check(config, path, req)
            if action == "discover":
                return discover(config, path, req, agent)
            if action == "recover":
                return recover_discovery(config, path, req)
            if action == "prepare":
                if stage == "prepare_running" and state.get("review_attempt"):
                    attempt = path / state["review_attempt"]
                    review = load(attempt / "review.local.json")
                    if list(selection) == review["selection"] and (not notes or notes == review["notes"]):
                        return resume_review(config, path, req, attempt, review, agent)
                return prepare(config, path, req, selection, notes, agent)
            return publish(config, path, req)
        except (Exception, KeyboardInterrupt) as error:
            interrupted = action == "prepare" and isinstance(error, LeanWorkerMemoryError)
            record(path, action + ("_running" if interrupted else "_failed"), detail=str(error)[-5000:])
            raise


def read_manifest(path):
    return load(path) if path.is_file() else {}


def git_pins(manifest):
    return {p["name"]: p for p in manifest.get("packages", []) if p.get("type") == "git"}


def check(config, path, req):
    dependency = req["dependency"]
    remote = dependency["upstream"]
    checkout = path / "upstream"
    checkout.mkdir(exist_ok=True)
    library.git(checkout, "init", "-q")
    library.git(checkout, "config", "core.autocrlf", "false")
    log = path / "fetch.log"
    url = remote["url"]
    if url.startswith(("./", "../")):
        url = str((Path(config["library"]["project"]) / url).resolve())
    if execute([*GIT_COMMAND, "fetch", "--quiet", "--depth=1", "--no-tags", "--", url, req["ref"]],
               cwd=checkout, log=log, timeout=180, env={**verify.lake_environment(config), "GIT_TERMINAL_PROMPT": "0"}):
        raise ValueError("Unable to fetch the configured upstream. " + log_tail(log, 2000))
    library.git(checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    revision = library.clean_revision(checkout)
    if revision == dependency.get("revision"):
        return record(path, "up_to_date", candidate_pin=revision)
    subdir = PurePosixPath(remote.get("subDir") or ".")
    if subdir.is_absolute() or ".." in subdir.parts:
        raise ValueError("The Lake package uses an invalid repository subdirectory")
    package_root = checkout / subdir
    snapshot = bridges.library_snapshot(package_root)
    manifest = read_manifest(package_root / "lake-manifest.json")
    toml = package_root / "lakefile.toml"
    name = remote.get("name") or manifest.get("name") or (tomllib.loads(toml.read_text(encoding="utf-8")).get("name") if toml.is_file() else None)
    if not name:
        raise ValueError("The candidate needs a Lake package name in its TOML configuration or manifest")
    project = config["library"]["project"]
    base_toolchain = library.blob(project, req["base"], "lean-toolchain").decode().strip()
    base_pins = git_pins(read_published_manifest(project, req["base"]))
    candidate_pins = git_pins(manifest)
    required = {**candidate_pins, name: {"name": name, "type": "git", "rev": revision,
                                         "url": remote["url"], "subDir": remote.get("subDir")}}
    changes = [{"package": key, "published": base_pins.get(key, {}).get("rev"), "candidate": pin["rev"]}
               for key, pin in sorted(required.items()) if base_pins.get(key, {}).get("rev") != pin["rev"]]
    atomic_json(path / "candidate.local.json", {"snapshot": snapshot, "package": name, "required": required,
                                               "base_pins": base_pins, "base_toolchain": base_toolchain})
    return record(path, "available", candidate_pin=revision, package=name,
                  toolchain={"published": base_toolchain, "candidate": snapshot["lean_toolchain"]},
                  pin_changes=changes)


def read_published_manifest(project, revision):
    name = "lake-manifest.json"
    return (json.loads(library.blob(project, revision, name))
            if library.git(project, "ls-tree", revision, "--", name) else {})


def base_checkout(config, req):
    _, project, _ = library.settings(config)
    if library.published_revision(config["database"], config["library"]) != req["base"]:
        raise ValueError("The published library advanced. Check the upstream again from the new revision.")
    return project


def draft_path(config, attempt):
    # Retained attempts from the dashboard release kept their checkout beside the evidence.
    previous = attempt / "checkout"
    if previous.is_dir():
        return previous
    return external_state(config["state_dir"]) / "worktrees" / attempt.name


def make_draft(config, project, revision, attempt):
    attempt.mkdir()
    draft = draft_path(config, attempt)
    draft.parent.mkdir(parents=True, exist_ok=True)
    library.git(project, "-c", "core.autocrlf=false", "worktree", "add", "--detach", str(draft), revision)
    return draft


def discovery_inventory(active, draft):
    return [{"artifact": identity, "article": doc["article"]["id"], "sources": doc["article"]["sources"],
             "correspondence": doc["correspondence"], "human_review": doc["human_review"],
             "library_revision": doc["library"]["revision"], "project": str(draft)}
            for identity, doc in active.items()]


def validate_update_overlaps(report, records, aliases, snapshot, files):
    if not isinstance(report, dict) or any(not isinstance(report.get(key), list) for key in ("coverage", "candidates")):
        raise ValueError("Discovery requires coverage and candidates")
    identities = {record["artifact"] for record in records}
    canonical = {**aliases, **{identity: identity for identity in identities}}

    def resolve(entry):
        if not isinstance(entry, dict) or not isinstance(entry.get("artifact"), str):
            raise ValueError("Discovery needs a known annotation ID")
        key = entry["artifact"]
        identity = canonical.get(key)
        if identity is None and re.fullmatch(r"[0-9a-f]{7,63}", key):
            matches = [existing for existing in identities if existing.startswith(key)]
            if len(matches) == 1:
                identity = matches[0]
        if identity not in identities:
            raise ValueError("Discovery returned an unknown or ambiguous annotation ID")
        return {**entry, "artifact": identity}

    report = {**report, **{key: [resolve(entry) for entry in report[key]] for key in ("coverage", "candidates")}}
    excluded = bridges.validate_discovery(report, records, snapshot, common_files=files, report_unavailable=True,
                                           allow_incomplete_candidates=True)
    proposed = {(entry["artifact"], entry["source_id"]) for entry in report["candidates"]}
    excluded_ids = {entry["id"] for entry in excluded}
    report["candidates"] = [entry for entry in report["candidates"] if entry["id"] not in excluded_ids]
    kept = {(entry["artifact"], entry["source_id"]) for entry in report["candidates"]}
    missing_details = 0
    for entry in report["coverage"]:
        pair = (entry["artifact"], entry["source_id"])
        if entry["status"] != "candidates" or pair in kept:
            continue
        if pair in proposed:
            reason = "The proposed endpoints did not pass module availability checks."
        else:
            missing_details += 1
            reason = "Discovery flagged a possible overlap and supplied no candidate to check."
        entry.update(status="no_match", reason=reason)
    return report, excluded, missing_details


def complete_discovery(path, project, draft, records, aliases, snapshot, files, report, *, recovered=False):
    report, excluded, missing_details = validate_update_overlaps(report, records, aliases, snapshot, files)
    atomic_json(path / "discovery.json", {"report": report, "excluded": excluded, "recovered": recovered,
                                         "missing_details": missing_details,
                                         "annotations": sorted(a["artifact"] for a in records),
                                         "candidate_pin": snapshot["revision"], "authority": "unproved_model_suggestion"})
    if is_link(draft / ".lake"):
        unlink_directory(draft / ".lake")
    library.git(project, "worktree", "remove", str(draft))
    return record(path, "discovered")


def discover(config, path, req, agent):
    project = base_checkout(config, req)
    candidate = load(path / "candidate.local.json")
    snapshot = candidate["snapshot"]
    attempt = path / ("discovery-" + uuid.uuid4().hex)
    draft = make_draft(config, project, req["base"], attempt)
    cache = project / ".lake"
    if cache.is_dir():
        link_directory(draft / ".lake", cache.resolve())
    frozen = project_files(draft)
    records = discovery_inventory(contributions.docs(config), draft)
    aliases = {f"A{i:02d}": entry["artifact"] for i, entry in enumerate(records, 1)}
    model_records = [{**entry, "artifact": alias} for alias, entry in zip(aliases, records, strict=True)]
    inventory, reference = attempt / "inventory.local.json", attempt / "reference.local.json"
    mapping = attempt / "annotation-ids.local.json"
    atomic_json(inventory, model_records)
    atomic_json(mapping, aliases)
    atomic_json(reference, snapshot)
    bridges.verify_references({candidate["package"]: snapshot})
    report = {"summary": "There are no shared annotations to compare.", "coverage": [], "candidates": []}
    if records:
        prompt = agents.prompt("discovery", inventory=inventory, reference=reference)
        prompt += ("\nUse the short `artifact` IDs from the inventory exactly as written, together with the exact source IDs. "
                   "Inspect module and declaration names in the supplied published checkout. Some retained correspondences "
                   "are historical. For an archived endpoint absent from this checkout, use `no_local_definition` if "
                   "you cannot find a relevant current definition. Include directly reusable declarations and stronger "
                   "upstream results when useful. Propose transport only where mathematics warrants it. Mark a source "
                   "as `candidates` only when the candidate list includes an entry with the same artifact and source IDs.\n")
        report = agent(active_lake(config, draft), draft, "discovery", attempt / "agent", prompt)
    bridges.verify_references({candidate["package"]: snapshot})
    if project_files(draft) != frozen or load(inventory) != model_records or load(reference) != snapshot or load(mapping) != aliases:
        raise ValueError("Discovery inputs changed during inspection")
    return complete_discovery(path, project, draft, records, aliases, snapshot, frozen, report)


def recover_discovery(config, path, req):
    project = base_checkout(config, req)
    responses = [response for response in path.glob("discovery-*/agent/response.json")
                 if draft_path(config, response.parent.parent).is_dir()]
    if not responses:
        raise ValueError("No retained discovery response and checkout are available")
    response = max(responses, key=lambda file: file.stat().st_mtime_ns)
    attempt = response.parent.parent
    draft = draft_path(config, attempt)
    if library.clean_revision(draft) != req["base"]:
        raise ValueError("The retained discovery checkout differs from the published baseline")
    candidate = load(path / "candidate.local.json")
    snapshot = candidate["snapshot"]
    if load(attempt / "reference.local.json") != snapshot:
        raise ValueError("The retained discovery reference differs from the checked candidate")
    bridges.verify_references({candidate["package"]: snapshot})
    mapping = attempt / "annotation-ids.local.json"
    aliases = load(mapping) if mapping.is_file() else {}
    frozen = {aliases.get(entry["artifact"], entry["artifact"]): entry
              for entry in load(attempt / "inventory.local.json")}
    records = discovery_inventory(contributions.docs(config), draft)
    if frozen.keys() != {entry["artifact"] for entry in records} or any(
        frozen[entry["artifact"]].get(field) != entry[field]
        for entry in records for field in ("article", "sources", "correspondence", "library_revision")
    ):
        raise ValueError("Current annotations differ from the retained discovery inventory. Run a fresh discovery.")
    return complete_discovery(path, project, draft, records, aliases, snapshot, project_files(draft),
                              load(response), recovered=True)


def toolchain_file(config, toolchain):
    return root(config) / "toolchains" / (digest(toolchain) + ".local.json")


def recorded_lake(config, toolchain):
    receipt = toolchain_file(config, toolchain)
    if receipt.is_file():
        path = Path(load(receipt)["lake"])
        if path.is_absolute() and path.is_file():
            return str(path)
    return None


def active_lake(config, project):
    file = Path(project) / "lean-toolchain"
    if file.is_file():
        lake = recorded_lake(config, file.read_text(encoding="utf-8").strip())
        if lake:
            return {**config, "lake": lake}
    return config


def candidate_lake(config, draft, path, candidate):
    toolchain = candidate["snapshot"]["lean_toolchain"]
    baseline = active_lake(config, draft)
    if toolchain == candidate["base_toolchain"]:
        return baseline
    lake = recorded_lake(config, toolchain)
    if lake:
        return {**config, "lake": lake}
    elan = shutil.which("elan")
    if not elan or not re.fullmatch(r"leanprover/lean4:[A-Za-z0-9._-]+", toolchain):
        raise ValueError("Install the candidate's official Lean toolchain with Elan before preparing this update")
    env = {**verify.lake_environment(config), "ELAN_TOOLCHAIN": toolchain}
    call = [elan, "which", "lake"]
    log = path / "toolchain.log"
    # Elan's `which` may install the toolchain on first use. Keep that work in
    # the installation log and apply the same timeout as other Lake operations.
    if execute([elan, "toolchain", "install", toolchain], cwd=draft, env=env, log=log,
               timeout=config["build_timeout_seconds"]):
        raise ValueError("Could not install Lean " + toolchain + ". " + log_tail(log, 1800))
    found = subprocess.run(call, cwd=draft, env=env, capture_output=True, text=True, timeout=30)
    lake = Path(found.stdout.strip())
    if found.returncode or not lake.is_absolute() or not lake.is_file():
        raise ValueError("Elan did not resolve Lake for " + toolchain)
    return {**config, "lake": str(lake)}


def verify_pins(draft, candidate):
    snapshot = candidate["snapshot"]
    if (draft / "lean-toolchain").read_text(encoding="utf-8").strip() != snapshot["lean_toolchain"]:
        raise ValueError("Prepared checkout must use the candidate's exact Lean toolchain")
    manifest = read_manifest(draft / "lake-manifest.json")
    installed = git_pins(manifest)
    retired = set(candidate.get("retired", ()))
    if (any(name not in candidate["base_pins"] or candidate["base_pins"][name].get("inherited") for name in retired)
            or any(p["name"] in retired for p in manifest.get("packages", []))):
        raise ValueError("A planned removal must retire an existing direct dependency from the Lake manifest")
    for name, pin in candidate["required"].items():
        actual = installed.get(name, {})
        if (actual.get("rev") != pin["rev"] or actual.get("subDir") != pin.get("subDir")
                or library_imports.source_key(actual.get("url")) != library_imports.source_key(pin.get("url"))):
            raise ValueError("Prepared Lake manifest must keep the exact candidate pin for " + name)
    selected = installed[candidate["package"]]
    if selected.get("inherited") or selected.get("inputRev") != selected["rev"]:
        raise ValueError("Declare the selected library as a direct Lake requirement at the exact candidate commit")
    for name in (installed.keys() & candidate["base_pins"].keys()) - candidate["required"].keys():
        before, after = candidate["base_pins"][name], installed[name]
        if (before["rev"] != after["rev"] or before.get("subDir") != after.get("subDir")
                or library_imports.source_key(before.get("url")) != library_imports.source_key(after.get("url"))):
            raise ValueError("Prepare the unrelated package update separately: " + name)
    for name, previous in candidate["base_pins"].items():
        if name not in retired and not previous.get("inherited") and (name not in installed or installed[name].get("inherited")):
            raise ValueError("The update removed a published direct Lake dependency: " + name)


def verify_build(config, draft, attempt, candidate):
    if is_link(draft / ".lake"):
        raise ValueError("Update preparation requires its own isolated Lake cache")
    verify_pins(draft, candidate)
    attempt.mkdir()
    files = project_files(draft)
    try:
        _, modules, _ = layout(config, draft, files, scratch=attempt)
    except ValueError as error:
        (attempt / "build.log").write_text(str(error), encoding="utf-8", newline="")
        return {"passed": False, "files": files}
    report = verify.build(config, draft, attempt, modules=modules, packages=[candidate["package"]])
    verify_pins(draft, candidate)
    if report["passed"]:
        library.pinned_dependencies(draft)
    return report


def diagnostics(attempt):
    return log_tail(attempt / "build.log", 5000)


def audit_owned_declarations(config, revision):
    path = library_index.database(config["state_dir"])
    with closing(sqlite3.connect(sqlite_uri(path.resolve()) + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT DISTINCT m.module, d.name, d.axioms FROM modules m
                             JOIN declarations d ON d.version=m.version
                             WHERE m.library=? AND m.revision=?""", (config["library"]["name"], revision))
        failures = [(module, name, sorted(set(json.loads(axioms)) - verify.ALLOWED_AXIOMS))
                    for module, name, axioms in rows]
    bad = [{"module": mod, "name": name, "axioms": axioms} for mod, name, axioms in failures if axioms]
    return {"declarations": len(failures), "passed": not bad, "failures": bad}


def selected_candidates(path, candidate, active, selection):
    if not selection:
        return []
    discovery = load(path / "discovery.json")
    if discovery["candidate_pin"] != candidate["snapshot"]["revision"] or discovery["annotations"] != sorted(active):
        raise ValueError("Annotation records changed. Discover overlaps again before selecting replacements.")
    matches = {c["id"]: c for c in discovery["report"]["candidates"] if c["relationship"] != "related"}
    if any(key not in matches for key in selection):
        raise ValueError("Choose overlap suggestions with a concrete replacement or bridge")
    return [matches[key] for key in selection]


def review_scope(candidate, baseline, active):
    scope = []
    local = archived_module_paths(baseline)
    for identity, doc in active.items():
        sources = doc["article"]["sources"]
        # Archived standalone proofs keep their original pins. Recheck integrated black-box contracts.
        if doc.get("legacy") and not (all(s.get("kind") == "black_box" for s in sources) and
                                      all(m["module"] in local for m in doc["correspondence"]["matches"])):
            continue
        for source in sources:
            if source.get("kind") == "bridge":
                endpoint = source["bridge"]["external"]
                names = {name for name, pin in candidate["base_pins"].items() if pin["rev"] == endpoint["revision"]}
                names.add(endpoint["library"])
                if names.intersection(candidate.get("retired", ())) or any(
                    pin["rev"] != endpoint["revision"] for name, pin in candidate["required"].items() if name in names
                ):
                    raise ValueError("The active bridge contract " + source["id"] + " requires its original upstream revision")
        scope.append((identity, doc))
    return scope


def freeze_scope(attempt, scope):
    rows = [{"annotation": identity, "article": doc["article"],
             "correspondence": doc["correspondence"]} for identity, doc in scope]
    scope_file = attempt / "scope.json"
    if scope_file.is_file():
        if load(scope_file) != rows:
            raise ValueError("The saved review scope changed. Prepare again from the current source records.")
    else:
        atomic_json(scope_file, rows)
    return scope_file


def prepare(config, path, req, selection, notes, agent):
    project = base_checkout(config, req)
    if (path / "publication.local.json").is_file() and library.clean_revision(project) != req["base"]:
        raise ValueError("Finish recovering the interrupted publication before preparing another candidate")
    record(path, "prepare_running", phase="pinning", selection=list(selection), checked=0, affected=0,
           assessments=[], original_build_passed=None, checked_revision=None, adoption_summary=None, axiom_check=None,
           review_attempt=None)
    candidate = load(path / "candidate.local.json")
    bridges.verify_references({candidate["package"]: candidate["snapshot"]})
    active = contributions.docs(config)
    choices = selected_candidates(path, candidate, active, selection)
    attempt = path / ("prepare-" + uuid.uuid4().hex)
    draft = make_draft(config, project, req["base"], attempt)
    baseline = project_files(draft)
    config = candidate_lake(config, draft, attempt, candidate)
    instructions = attempt / "candidate.local.json"
    atomic_json(instructions, {**candidate, "selected": choices})
    baseline_prompt = ("Prepare a Lake dependency update in this isolated checkout. Read the exact candidate pins and "
              "upstream source in " + str(instructions) + ". Apply the specified Lean toolchain and exact Git "
              "pins using ordinary Lake. Keep the existing dependency registrations and unrelated pins. "
              "Use Mathlib's cache workflow if needed.\n")
    agent(config, draft, "author", attempt / "pins", baseline_prompt +
          "Edit only lean-toolchain and the Lake configuration and manifest. Preserve all other files byte-for-byte.")
    if set(contributions.changed_inputs(project_files(draft), baseline)) - BUILD_INPUTS:
        raise ValueError("The pinning step changed mathematical sources before the compatibility build")
    pins_only = attempt / "pins-only-build"
    record(path, "prepare_running", phase="compatibility build")
    compatible = verify_build(config, draft, pins_only, candidate)
    record(path, "prepare_running", original_build_passed=compatible["passed"])
    if not compatible["passed"]:
        record(path, "prepare_running", phase="compatibility repairs")
        agent(config, draft, "author", attempt / "compatibility-repair", baseline_prompt +
              "The unchanged library was built first. Read the compiler diagnostics at " + str(pins_only / "build.log") +
              ". Make only the compatibility repairs required by the compiler and preserve the mathematics, "
              "public statements and exact human source. Do not adopt discovery suggestions in this step.\n" + notes)
        repairs = attempt / "repaired-build"
        compatible = verify_build(config, draft, repairs, candidate)
        if not compatible["passed"]:
            raise ValueError("Compatibility build failed. " + diagnostics(repairs))
    build = compatible
    scope_file = freeze_scope(attempt, review_scope(candidate, baseline, active))
    final_attempt = attempt / ("repaired-build" if (attempt / "repaired-build/build.json").is_file() else "pins-only-build")
    if choices:
        record(path, "prepare_running", phase="adopting selected overlaps")
        summary = agent(config, draft, "author", attempt / "adoption", (
            "Adopt the selected opportunities in " + str(instructions) + " where Lean can verify them. "
            "The frozen source editions and existing links are in " + str(scope_file) + ". Prefer direct "
            "upstream reuse and migrate our own callers. Retain a wrapper when a public caller needs it "
            "or it expresses useful mathematics. Document the replacement and removal condition for "
            "temporary wrappers in Lean docstrings and your report. Prove operation-preserving transport "
            "for different representations. Preserve general results when the upstream result specializes them. "
            "Record any opportunity you could not adopt and preserve its current proof. Keep every pin fixed.\n" + notes))
        if isinstance(summary, str):
            record(path, "prepare_running", adoption_summary=summary[:8000])
        final_attempt = attempt / "adopted-build"
        build = verify_build(config, draft, final_attempt, candidate)
        if not build["passed"]:
            raise ValueError("The adopted changes did not build. " + diagnostics(final_attempt))
    atomic_json(attempt / "review.local.json", {"selection": list(selection), "notes": notes,
                                                "build": final_attempt.name})
    record(path, "prepare_running", review_attempt=attempt.name)
    return check_draft(config, path, draft, baseline, candidate, active, final_attempt, agent, choices=choices)


def resume_review(config, path, req, attempt, review, agent):
    project = base_checkout(config, req)
    if library.clean_revision(project) != req["base"]:
        raise ValueError("The published checkout changed during the review")
    draft = draft_path(config, attempt)
    candidate = load(path / "candidate.local.json")
    config = candidate_lake(config, draft, attempt, candidate)
    active = contributions.docs(config)
    choices = selected_candidates(path, candidate, active, review["selection"])
    return check_draft(config, path, draft, project_files(project), candidate, active,
                       attempt / review["build"], agent, choices=choices)


def check_draft(config, path, draft, baseline, candidate, active, build_dir, agent, *, choices=()):
    name = config["library"]["name"]
    attempt = draft.parent
    build = load(build_dir / "build.json")
    if not build["passed"] or project_files(draft) != build["files"]:
        raise ValueError("Review requires the exact checkout from a successful Lake build")
    owned = configured_modules(config, draft, build["files"])
    scope = review_scope(candidate, baseline, active)
    scope_file = freeze_scope(attempt, scope)
    contributions.changed_inputs(build["files"], baseline)
    verify_pins(draft, candidate)
    library.pinned_dependencies(draft)
    bridges.verify_references({candidate["package"]: candidate["snapshot"]})
    priority = library_imports.preference(config)
    reuse_catalog = attempt / "reuse-catalog.json"
    library_imports.write_reuse_catalog(config, reuse_catalog, baseline)
    guidance = library_imports.reuse_guidance(config, draft, priority, reuse_catalog)
    guidance += (
        "\nUse source inspection and Lean MCP lexical search for this review. Avoid starting Lean, Lake or "
        "a Lean server yourself. The service runs the declaration and axiom checks after your report.\n"
    )
    review_config = {**config, "read_only_lean_tools": ["lean_local_search"]}
    review_basis = digest([build, load(scope_file), choices, config["matcher_model"], config["reasoning_effort"]])
    reports = []
    outcomes = []
    record(path, "prepare_running", phase="checking correspondences", affected=len(scope), checked=0)
    for identity, doc in scope:
        suggestions = [c for c in choices if c["artifact"] == identity]
        compare = ("\nCheck the attempted reuse and any required transport or specialization against the "
                   "affected source passages. These proposals are unproved: " + json.dumps(suggestions)) if suggestions else ""
        folder = attempt / identity
        checkpoint = folder / "review-result.local.json"
        retained = load(checkpoint) if checkpoint.is_file() else {}
        if retained.get("basis") == review_basis:
            report, checked = retained["report"], retained["evidence"]
        else:
            if folder.exists():
                archive = attempt / "interrupted"
                archive.mkdir(exist_ok=True)
                folder.rename(archive / (identity + "-" + uuid.uuid4().hex[:8]))
            report, checked = contributions.match_article(
                review_config, draft, folder, doc["article"], build, build_dir / "build.json",
                "An upstream Lake pin changed. Compare each statement and the definitions it uses against "
                "the exact human source. Check any replacement's hypotheses and specialization." + compare, agent, guidance, local=owned)
            atomic_json(checkpoint, {"basis": review_basis, "report": report, "evidence": checked})
        reports.append({"annotation": identity, "article": doc["article"]["id"], "verdict": report["verdict"],
                        "summary": report["summary"]})
        atomic_json(attempt / "assessments.json", reports)
        record(path, "prepare_running", checked=len(reports), assessments=reports)
        if checked:
            outcomes.append((identity, checked))
    if len(outcomes) != len(scope):
        raise ValueError("Some correspondences need changes. Review the assessments and prepare again with guidance.")
    if project_files(draft) != build["files"]:
        raise ValueError("Candidate changed after its build and correspondence checks")
    verify_pins(draft, candidate)
    bridges.verify_references({candidate["package"]: candidate["snapshot"]})
    revision = contributions.commit_candidate(draft, baseline)
    library.check_committed_files(draft, revision, build["files"])
    documents = []
    for identity, doc in outcomes:
        doc["library"] = {"name": name, "revision": revision}
        doc["revision_of"] = identity
        retained = library.external_evidence({**config["library"], "project": draft, "lake": config["lake"]},
                                             revision, doc["correspondence"]["matches"], build["files"], local=owned)
        if retained:
            doc["dependency_sources"] = retained
        documents.append({"previous": identity, "document": doc})
    record(path, "prepare_running", phase="indexing the checked candidate")
    index_root = attempt / "index"
    index_root.mkdir(exist_ok=True)
    library_index.index_checkout(config, draft, name, revision, index_root)
    if library.clean_revision(draft) != revision or project_files(draft) != build["files"]:
        raise ValueError("Indexing changed the checked candidate")
    audit = audit_owned_declarations(config, revision)
    atomic_json(attempt / "library-axioms.json", audit)
    record(path, "prepare_running", axiom_check={"passed": audit["passed"], "declarations": audit["declarations"]})
    if not audit["passed"]:
        raise ValueError("Some owned declarations use unexpected axioms. " + json.dumps(audit["failures"][:10]))
    journal = {"revision": revision, "documents": documents, "annotations": sorted(active),
               "draft": str(draft), "lake": config["lake"], "toolchain": candidate["snapshot"]["lean_toolchain"],
               "files": build["files"]}
    atomic_json(path / "checked.local.json", journal)
    return record(path, "ready", phase="checked", checked_revision=revision)


def publish(config, path, req):
    name, project, _ = library.settings(config)
    checked = load(path / "checked.local.json")
    publication = {"base": req["base"], "library": name}
    with library.workspace_lock(project):
        if contributions.recorded_publication(config["database"], path.name):
            result = contributions.finish(config, path, project, publication, checked)
            return record(path, "published", revision=result["revision"], annotations=result["annotations"])
        draft = Path(checked["draft"])
        candidate = load(path / "candidate.local.json")
        canonical_cache = project / ".lake"
        candidate_cache = draft / ".lake"
        common = Path(library.git(project, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
        backup = common / ("autoformalizer-lake-" + path.name)
        try:
            head = library.clean_revision(project)
            if head not in (req["base"], checked["revision"]):
                raise ValueError("The library checkout advanced. Start a new update from the published revision.")
            if head == req["base"]:
                base_checkout(config, req)
                if checked["annotations"] != sorted(contributions.docs(config)):
                    raise ValueError("Current annotations changed. Prepare the update again to recheck them.")
            if library.clean_revision(draft) != checked["revision"] or project_files(draft) != checked["files"]:
                raise ValueError("The checked update changed. Prepare it again before publishing.")
            library.check_committed_files(draft, checked["revision"], checked["files"])
            verify_pins(draft, candidate)
            library.pinned_dependencies(draft)
            if not candidate_cache.is_dir() or is_link(candidate_cache):
                raise ValueError("The isolated Lake cache is missing")
            atomic_json(path / "publication.local.json", {"revision": checked["revision"]})
            if canonical_cache.resolve() != candidate_cache:
                if canonical_cache.exists() or is_link(canonical_cache):
                    if backup.exists() or is_link(backup):
                        raise ValueError("The previous Lake cache is already archived. Inspect the update before retrying.")
                    canonical_cache.rename(backup)
                link_directory(canonical_cache, candidate_cache)
            atomic_json(toolchain_file(config, checked["toolchain"]), {"lake": checked["lake"]})
            result = contributions.finish(config, path, project, publication, checked)
        except (Exception, KeyboardInterrupt):
            head = library.git(project, "rev-parse", "HEAD").decode().strip()
            if head == req["base"] and not contributions.recorded_publication(config["database"], path.name):
                if is_link(canonical_cache) and canonical_cache.resolve() == candidate_cache:
                    unlink_directory(canonical_cache)
                if not canonical_cache.exists() and not is_link(canonical_cache) and (backup.exists() or is_link(backup)):
                    backup.rename(canonical_cache)
            raise
    return record(path, "published", revision=result["revision"], annotations=result["annotations"])


def recover_publication(config):
    spec = config["library"]
    result = None
    for journal in root(config).glob("*/publication.local.json"):
        state = view(journal.parent, full=False)
        if state["running"] or state["status"] not in ("publish_running", "publish_failed"):
            continue
        identity = journal.parent.name
        if contributions.recorded_publication(config["database"], identity):
            result = run(config, identity, "publish")
            continue
        base = load(journal.parent / "request.local.json")["base"]
        revision = load(journal)["revision"]
        published = library.published_revision(config["database"], spec)
        head = library.git(spec["project"], "rev-parse", "HEAD").decode().strip()
        if published == base and (head == revision or head == base and state["interrupted"]):
            result = run(config, identity, "publish")
    return result
