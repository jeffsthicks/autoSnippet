import json
import os
from pathlib import Path
import shutil
import sys
import time
import tomllib
import uuid

from . import agents, catalog, passage_search, revisions, verify
from .bridges import ensure_shared_baseline, request_references, verify_references
from .cache import prune_after_completion, prune_builds, seed_cache
from .files import atomic_json, copy_project, digest, external_state, project_files, read_request, read_settings, run_lock
from .lake_project import archived_module_paths, configured_modules
from .locking import worker_active, worker_lock
from .lake_layout import project_layout


COMPLETED = {"model_matched", "context_only"}


def _current_review(config, artifact):
    database = config.get("database") or Path(config["state_dir"]) / "catalog.sqlite"
    return catalog.human_review(database, artifact)


def windows_sandbox_settings(config_file):
    try:
        user = tomllib.loads(config_file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        user = {}
    return {
        "windows_sandbox": user.get("windows", {}).get("sandbox"),
        "prefer_mxc": user.get("features", {}).get("prefer_mxc"),
    }


def add_windows_sandbox_defaults(config):
    if os.name == "nt" and "windows_sandbox" not in config:
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        config.update(windows_sandbox_settings(codex_home / "config.toml"))


def configuration(path=None, *, require_agents=True):
    config = {
        "codex": "codex", "lake": "lake", "mcp_command": ["lean-lsp-mcp"],
        "author_model": "gpt-6.2-astra", "matcher_model": "gpt-6.2-astra", "reasoning_effort": "xhigh",
        "search_model": passage_search.MODEL,
        "state_dir": str(Path.home() / ".local/state/autoformalizer"), "database": None,
        "max_rounds": 0, "agent_timeout_seconds": 0, "build_timeout_seconds": 0,
        "keep_completed_cache": False,
        "reference_libraries": {}, "library": None, "workspace_title": None, "workspace_slug": None, "workspaces": {},
    }
    add_windows_sandbox_defaults(config)
    if path:
        overrides = read_settings(path)
        if set(overrides) - set(config):
            raise ValueError("Unknown configuration keys: " + ", ".join(sorted(set(overrides) - set(config))))
        config.update(overrides)
    if config.get("windows_sandbox") not in (None, "mxc", "elevated", "unelevated"):
        raise ValueError("windows_sandbox must name a native Codex sandbox implementation")
    if config.get("prefer_mxc") is not None and type(config["prefer_mxc"]) is not bool:
        raise ValueError("prefer_mxc must be a boolean")
    for key in ("max_rounds", "agent_timeout_seconds", "build_timeout_seconds"):
        if type(config[key]) is not int or config[key] < 0:
            raise ValueError(key + " must be a nonnegative integer; 0 disables the limit")
    if type(config["keep_completed_cache"]) is not bool:
        raise ValueError("keep_completed_cache must be true or false")
    if not isinstance(config["search_model"], str) or not config["search_model"].strip():
        raise ValueError("search_model must be a nonempty model name")
    search = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    def executable(name):
        found = None
        if os.name == "nt" and not Path(name).suffix:
            found = shutil.which(name + ".exe", path=search)
        found = found or shutil.which(name, path=search)
        if not found:
            raise ValueError("Executable not found: " + name)
        if os.name == "nt" and Path(found).suffix.lower() in (".bat", ".cmd", ".ps1"):
            raise ValueError(f"{found} is a shell script. Configure the native executable path so arguments reach the tool verbatim.")
        return str(Path(found).absolute())
    config["lake"] = executable(config["lake"])
    if not isinstance(config["mcp_command"], list) or not config["mcp_command"] or not all(isinstance(x, str) for x in config["mcp_command"]):
        raise ValueError("mcp_command must be a nonempty command array")
    if require_agents:
        config["codex"] = executable(config["codex"])
        config["mcp_command"][0] = executable(config["mcp_command"][0])
    config["state_dir"] = str(external_state(config["state_dir"]))
    config["database"] = str(external_state(config["database"] or Path(config["state_dir"]) / "catalog.sqlite"))
    libraries = config["reference_libraries"]
    if not isinstance(libraries, dict) or any(not isinstance(k, str) or not k.strip()
                                            or not isinstance(v, str) or not Path(v).is_dir()
                                            for k, v in libraries.items()):
        raise ValueError("reference_libraries must map names to existing local library directories")
    config["reference_libraries"] = {k: str(Path(v).resolve()) for k, v in libraries.items()}
    return config


def create_run(config, project, sources=(), obligations=()):
    return _create_run(config, project, read_request(sources, obligations))


def create_revision(config, project, artifact, feedback="", *, preview=False):
    plan = revisions.plan(config, project, artifact, feedback)
    files = project_files(project)
    if digest(files) != plan["baseline_sha256"]:
        raise ValueError("Integrated project changed during revision discovery")
    keys = revisions.affected(plan, files, files)
    if preview:
        return {"scope": revisions.describe(plan, keys),
                "dependency_basis": "Lean imports" if plan["importers"] is not None else "all local records"}
    revisions.check_baseline(plan, [artifact])
    source = plan["records"][artifact]
    if not source["requests"]:
        raise ValueError("Supply revision feedback or record a change request on the selected artifact")
    return _create_run(config, project, source["sources"], plan)


def _create_run(config, project, source, revision=None):
    root = external_state(config["state_dir"])
    directory = root / "runs" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:10])
    references = request_references(config, source)
    if revision:
        revisions.check_references(revision["records"][revision["primary"]], references)
    ensure_shared_baseline(project, references)
    directory.mkdir(parents=True)
    files = copy_project(project, directory / "project")
    if revision and digest(files) != revision["baseline_sha256"]:
        raise ValueError("Integrated project changed while preparing its revision")
    cache_report = seed_cache(project, directory / "project", files)
    atomic_json(directory / "cache.local.json", cache_report)
    atomic_json(directory / "sources.json", source)
    atomic_json(directory / "references.local.json", references)
    atomic_json(directory / "config.local.json", config)
    state = {"id": directory.name, "status": "ready", "created_at": time.time(), "updated_at": time.time(),
             "rounds": 0, "sources_sha256": digest(source), "initial_project": files,
             "config_sha256": digest(config), "feedback": "No previous attempt.", "artifact": None}
    if revision:
        atomic_json(directory / "revision.json", revision)
        state.update(revision_sha256=digest(revision), revision_of=revision["primary"],
                     revision_scope=revisions.describe(revision, revisions.affected(revision, files, files)))
    state["references_sha256"] = digest(references)
    atomic_json(directory / "run.json", state)
    return directory


def prune_run_cache(directory, *, dry_run=False):
    directory = external_state(directory)
    # Check for a run before opening the lock, then read its current state under the lock.
    if not (directory / "run.json").is_file():
        raise ValueError("No run.json in " + str(directory))
    with run_lock(directory, preview=dry_run):
        state = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        if state["status"] != "model_matched" or not state.get("artifact"):
            return {"status": "kept", "reason": "Run has not completed with an admitted artifact"}
        result = prune_builds(directory / "project", dry_run=dry_run)
    return {"status": "preview" if dry_run else "pruned", **result}


def continue_run(directory, agent=agents.run_agent):
    directory = Path(directory).resolve()
    if not (directory / "run.json").is_file():
        raise FileNotFoundError("Missing run.json in " + str(directory))
    with worker_lock(directory / "run.lock"):
        return _continue_run(directory, agent)


def _review(config, project, agent, evidence, source_file, sources, references, build_dir, build, update, group):
    update("matching")
    expected = digest(sources)
    def check_source():
        if digest(json.loads(source_file.read_text(encoding="utf-8"))) != expected:
            raise ValueError("Original human mathematics changed during review")
    check_source()
    prompt = agents.prompt("matcher", sources=source_file, project=project, build_report=build_dir / "build.json")
    if group.get("role") == "downstream":
        prompt += ("\nThis statement consumes a revised project. Follow the definitions and results it uses. "
                   "Check that its objects, assumptions and conclusions still express this source after the revision, "
                   "including where its own Lean declaration has the same spelling.")
    if references:
        prompt += "\n\nPinned reference-library evidence: " + str(evidence / "references.local.json")
        atomic_json(evidence / "references.local.json", references)
    if group["requests"]:
        prompt += ("\nCheck these requested corrections against the original mathematics and the current Lean. "
                   "Explain their disposition. Return revise for an outstanding correction, or blocked if it "
                   "requires changing the original mathematics.\n" + json.dumps(group["requests"], ensure_ascii=False))
    report = verify.validate_matches(agent(config, project, "matcher", evidence / "matcher", prompt),
                                     sources, omit_ambiguous_excerpts=True)
    atomic_json(evidence / "correspondence.json", report)
    check_source()
    if project_files(project) != build["files"]:
        raise ValueError("Code changed during independent matching; no admission")
    if report["verdict"] != "match":
        return report["verdict"], json.dumps(report, ensure_ascii=False), report, None
    if not report["matches"] and not group["predecessor"]:
        return "context_only", report["summary"], report, None
    update("checking_axioms")
    rebuild = set()
    if group["predecessor"]:
        modules = configured_modules(config, project, build["files"]) or archived_module_paths(build["files"])
        local = modules.keys() | set(group["modules"])
        rebuild = {m["module"] for m in report["matches"] if m["module"] in local} - set(build.get("revision_modules", ()))
    audit = verify.audit(config, project, evidence, report["matches"], sources, rebuild=rebuild, check_origins=True)
    if not audit["passed"]:
        return "revise", ("The independent axiom/declaration check failed: " + json.dumps(audit)
                          + ". See " + str(evidence / "axioms.log")), report, audit
    return "match", "", report, audit


def _continue_run(directory, agent):
    config = json.loads((directory / "config.local.json").read_text(encoding="utf-8"))
    state = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    sources = json.loads((directory / "sources.json").read_text(encoding="utf-8"))
    project = directory / "project"
    if digest(sources) != state["sources_sha256"] or digest(config) != state["config_sha256"]:
        raise ValueError("Frozen request/configuration changed; create a new run")
    add_windows_sandbox_defaults(config)
    revision = None
    if "revision_sha256" in state:
        revision = json.loads((directory / "revision.json").read_text(encoding="utf-8"))
        if digest(revision) != state["revision_sha256"] or digest(state["initial_project"]) != revision["baseline_sha256"]:
            raise ValueError("Frozen revision request or baseline changed")
    references = {}
    if "references_sha256" in state:
        references = json.loads((directory / "references.local.json").read_text(encoding="utf-8"))
        if digest(references) != state["references_sha256"]:
            raise ValueError("Frozen reference library evidence changed")
    def update(status, **fields):
        state.update(status=status, updated_at=time.time(), **fields)
        atomic_json(directory / "run.json", state)
        print(json.dumps({"run": str(directory), "status": status, "round": state["rounds"], "artifact": state.get("artifact")}), flush=True)
    def revision_scope(files):
        return revisions.affected(revision, state["initial_project"], files, config=config, project=project,
                                  required=state.get("revision_required", ()))
    if state["status"] in COMPLETED:
        if state.get("artifact"):
            state["human_review"] = _current_review(config, state["artifact"])
        return state
    try:
        project_layout(project, (), lake=config.get("lake", "lake"), timeout=config.get("build_timeout_seconds", 0))
        if revision:
            committed = revisions.publish(directory, config, state)
            if committed:
                update("model_matched", **committed, human_review="pending", error=None)
                prune_after_completion(project, config)
                return state
        if references:
            verify_references(references, config)
            ensure_shared_baseline(project, references)
        while config["max_rounds"] == 0 or state["rounds"] < config["max_rounds"]:
            state["rounds"] += 1
            round_dir = directory / f"round-{state['rounds']:04d}"
            round_dir.mkdir()
            update("formalizing", error=None)
            author_prompt = agents.prompt("author", sources=directory / "sources.json", feedback=state["feedback"])
            if references:
                author_prompt += "\n\nPinned reference-library evidence (read-only): " + str(directory / "references.local.json")
            if revision:
                keys = revision_scope(project_files(project))
                revisions.scope(revision, keys, round_dir)
                author_prompt += ("\nThis is a revision of an integrated project. Read the frozen sources, "
                                  "change requests and affected modules listed in " + str(round_dir / "revision-scope.json")
                                  + ". Implement the requested corrections. Follow uses into downstream definitions, "
                                  "statements and proofs. Adapt them wherever the revised mathematics or API requires it, "
                                  "even if they still compile. Preserve the exact source of each request. Build the full "
                                  "project and keep compatible declarations when they still express the mathematics.")
            agent(config, project, "author", round_dir / "author", author_prompt)
            if digest(json.loads((directory / "sources.json").read_text(encoding="utf-8"))) != state["sources_sha256"]:
                raise ValueError("Original human mathematics changed")
            update("building")
            if revision:
                current = project_files(project)
                keys = revision_scope(current)
                modules = {m for key in keys for f, m in revision["records"][key]["modules"].items() if f in current}
                build = verify.build(config, project, round_dir, modules=modules)
            else:
                build = verify.build(config, project, round_dir)
            if not build["passed"]:
                update("revising", feedback="The independent Lake build failed. Fix the actual diagnostics in " + str(round_dir / "build.log"))
                continue
            groups = [{"predecessor": None, "sources": str(directory / "sources.json"), "requests": []}]
            if revision:
                if build["files"] != current:
                    keys = revision_scope(build["files"])
                revisions.check_baseline(revision, keys)
                groups = revisions.scope(revision, keys, round_dir)
                state["revision_scope"] = revisions.describe(revision, keys)
                state["changed_files"] = sorted(f for f in state["initial_project"].keys() | build["files"].keys()
                                                if state["initial_project"].get(f) != build["files"].get(f))
            entries = []
            for group in groups:
                parent = group["predecessor"]
                source_file = Path(group["sources"])
                items = revision["records"][parent]["sources"] if revision else sources
                evidence = source_file.parent if revision else round_dir
                refs = references
                if revision and parent != revision["primary"]:
                    refs = request_references(config, items)
                    revisions.check_references(revision["records"][parent], refs)
                    ensure_shared_baseline(project, refs)
                verdict, feedback, report, audit = _review(config, project, agent, evidence, source_file, items,
                                                         refs, round_dir, build, update, group)
                if verdict == "context_only":
                    update("context_only", feedback=feedback, human_review="not_applicable")
                    return state
                if verdict != "match":
                    if revision:
                        state["revision_required"] = sorted({*state.get("revision_required", ()), parent})
                        subject = f"{items[0]['id']} (artifact {parent})"
                        if report["verdict"] == "match":
                            feedback = subject + "\n" + feedback
                        else:
                            feedback = json.dumps(dict(report, summary=subject + "\n" + report["summary"]), ensure_ascii=False)
                    update("blocked" if verdict == "blocked" else "revising", feedback=feedback)
                    if verdict == "blocked":
                        return state
                    break
                provenance = {"authority": "independent_model", "human_approval": False,
                              "author_model": config["author_model"], "matcher_model": config["matcher_model"],
                              "reasoning_effort": config["reasoning_effort"], "round": state["rounds"],
                              "evidence_directory": str(evidence), "sources_sha256": digest(items),
                              "correspondence_sha256": digest(report), "reference_libraries": refs,
                              "request_kinds": {s["id"]: s.get("kind", "snippet") for s in items}}
                run_id = state["id"]
                if revision:
                    provenance.update(revision_run=state["id"], revision_of=parent, changed_files=state["changed_files"])
                    if parent != revision["primary"]:
                        run_id += "-" + parent
                entries.append(dict(run_id=run_id, predecessor=parent, sources=items, report=report,
                                    axioms=audit, provenance=provenance))
            if len(entries) != len(groups):
                continue
            if digest(json.loads((directory / "sources.json").read_text(encoding="utf-8"))) != state["sources_sha256"]:
                raise ValueError("Original human mathematics changed before admission")
            for group, entry in zip(groups, entries):
                if json.loads(Path(group["sources"]).read_text(encoding="utf-8")) != entry["sources"]:
                    raise ValueError("Original human mathematics changed before admission")
                refs = entry["provenance"]["reference_libraries"]
                if refs:
                    verify_references(refs, config)
                    ensure_shared_baseline(project, refs)
            if references and digest(json.loads((directory / "references.local.json").read_text(encoding="utf-8"))) != state["references_sha256"]:
                raise ValueError("Frozen reference library evidence changed before admission")
            update("admitting")
            if revision:
                if digest(json.loads((directory / "revision.json").read_text(encoding="utf-8"))) != state["revision_sha256"]:
                    raise ValueError("Frozen revision request changed before admission")
                catalog.admit_revision(config["database"], state["id"], project, build, entries)
                admitted = revisions.publish(directory, config, state)
            else:
                artifact = catalog.admit(config["database"], run_id=state["id"], project=project, sources=sources,
                                         correspondence=report, verification={"build": build, "axioms": audit},
                                         provenance=provenance)
                admitted = {"artifact": artifact}
            update("model_matched", **admitted, human_review=_current_review(config, admitted["artifact"]) if admitted.get("artifact") else "pending")
            break
        else:
            update("round_limit", error="Explicit max_rounds reached; all work is retained")
            return state
    except KeyboardInterrupt:
        update("interrupted", feedback="The previous process was interrupted. Inspect the retained project and previous round logs, then continue the same mathematics.")
        raise
    except Exception as error:
        update("error", error=str(error), feedback="Previous run failed: " + str(error) + ". Inspect retained files before continuing.")
        raise
    prune_after_completion(project, config)
    return state


def status(directory):
    directory = Path(directory).resolve()
    value = json.loads((directory / "run.json").read_bytes())
    if value.get("artifact"):
        try:
            config = json.loads((directory / "config.local.json").read_bytes())
            value["human_review"] = _current_review(config, value["artifact"])
        except (OSError, ValueError, KeyError):
            value["human_review"] = "unavailable"
    value["worker_active"] = worker_active(directory / "run.lock")
    events = sorted(directory.glob("round-*/*/events.jsonl"), key=lambda p: p.stat().st_mtime)
    if events:
        value["latest_events"] = str(events[-1])
        value["seconds_since_agent_output"] = round(time.time() - events[-1].stat().st_mtime, 1)
    return value
