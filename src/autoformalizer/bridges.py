"""Read-only library comparison; candidates never count as verified bridges."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

from . import agents, catalog
from .files import GIT_COMMAND, IGNORED, atomic_json, digest, external_state, is_link, project_files
from .lake_layout import artifact_modules, project_layout
from .lake_project import archived_module_paths
from .verify import lean_name


def library_snapshot(root, config=None, *, with_layout=True):
    root = Path(root).resolve()
    files = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if os.path.normcase(d) not in IGNORED)
        for name in dirs:
            path = Path(directory) / name
            if is_link(path):
                raise ValueError("Reference library symlinks require an ordinary copy: " + str(path))
        for name in sorted(names):
            if name.endswith(".lean") or name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
                path = Path(directory) / name
                if is_link(path):
                    raise ValueError("Reference library source symlinks require an ordinary copy: " + str(path))
                files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if "lean-toolchain" not in files or not ({"lakefile.toml", "lakefile.lean"} & files.keys()):
        raise ValueError("Reference library must be an ordinary pinned Lake project")
    revision = subprocess.run([*GIT_COMMAND, "-C", str(root), "rev-parse", "HEAD"], capture_output=True, encoding="utf-8", errors="replace")
    snapshot = {"path": str(root), "revision": revision.stdout.strip() if revision.returncode == 0 else "",
                "lean_toolchain": (root / "lean-toolchain").read_text(encoding="utf-8").strip(),
                "files": files, "files_sha256": digest(files)}
    if with_layout:
        config = config or {}
        snapshot["module_sources"] = project_layout(root, files, lake=config.get("lake", "lake"),
                                                    timeout=config.get("build_timeout_seconds", 0), check_paths=False)
    return snapshot


def verify_references(references, config=None):
    for name, snapshot in references.items():
        if library_snapshot(snapshot["path"], config, with_layout="module_sources" in snapshot) != snapshot:
            raise ValueError("Reference library changed; create a new request: " + name)


def _check_commit_only_pin(snapshot):
    # Older requests only name HEAD. Check for edits and for source files
    # (including ignored files) that are present in the snapshot but absent from Git.
    git = [*GIT_COMMAND, "--no-optional-locks", "-C", snapshot["path"]]
    sources = [":(glob)**/*.lean", ":(glob)**/lean-toolchain", ":(glob)**/lakefile.toml", ":(glob)**/lake-manifest.json"]
    changed = subprocess.run([*git, "diff", "--quiet", "HEAD", "--", *sources]).returncode
    tracked = subprocess.check_output([*git, "ls-files", "--cached", "-z", "--", "."])
    if changed or not snapshot["files"].keys() <= set(os.fsdecode(tracked).split("\0")):
        raise ValueError("A bridge pinned only to a Git revision requires committed reference sources. "
                         "Regenerate the bridge request to pin the current files_sha256.")


def request_references(config, sources):
    references = {}
    checked_commits = set()
    for source in sources:
        if source.get("kind") != "bridge":
            continue
        endpoint = source["bridge"]["external"]
        name = endpoint["library"]
        if name not in config.get("reference_libraries", {}):
            raise ValueError("Unregistered reference library: " + name)
        if name not in references:
            references[name] = library_snapshot(config["reference_libraries"][name], config)
        snapshot = references[name]
        if endpoint["revision"] != (snapshot["revision"] or snapshot["files_sha256"]):
            raise ValueError("Bridge revision does not match the registered reference library")
        if "files_sha256" in endpoint:
            if endpoint["files_sha256"] != snapshot["files_sha256"]:
                raise ValueError("Bridge source digest does not match the registered reference library")
        elif snapshot["revision"] and name not in checked_commits:
            _check_commit_only_pin(snapshot)
            checked_commits.add(name)
        if endpoint["module"] not in snapshot["module_sources"]:
            raise ValueError("Bridge external module is absent from the reference snapshot")
    return references


def ensure_shared_baseline(project, references):
    """Bridge proofs use one toolchain and Mathlib pin; discovery may compare others."""
    if not references:
        return
    project = Path(project)
    toolchain = (project / "lean-toolchain").read_text(encoding="utf-8").strip()
    manifest_path = project / "lake-manifest.json"
    manifest = json.loads(manifest_path.read_bytes()) if manifest_path.is_file() else {}
    installed = [p for p in manifest.get("packages", []) if p.get("name") == "mathlib"]
    for name, snapshot in references.items():
        if toolchain != snapshot["lean_toolchain"]:
            raise ValueError(f"Shared baseline required before bridge proofs: {name} uses "
                             f"{snapshot['lean_toolchain']}, project uses {toolchain}. Upgrade and build the existing library first.")
        checksum = snapshot["files"].get("lake-manifest.json")
        if not checksum:
            continue
        raw = (Path(snapshot["path"]) / "lake-manifest.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != checksum:
            raise ValueError("Reference library manifest changed: " + name)
        dependency_manifest = json.loads(raw)
        if dependency_manifest.get("name") == "mathlib":
            required = [{"type": "git", "rev": snapshot["revision"]}]
        else:
            required = [p for p in dependency_manifest.get("packages", []) if p.get("name") == "mathlib"]
        if not required:
            continue
        if (len(required) != 1 or required[0].get("type") != "git" or not required[0].get("rev")
                or len(installed) != 1 or installed[0].get("type") != "git"
                or installed[0].get("rev") != required[0]["rev"]):
            raise ValueError(f"Shared Mathlib baseline required before bridge proofs with {name}: "
                             "pin the project to the same exact Git revision, then build the existing library first.")


def inventory(database, destination):
    """Preserve every catalog source/version and its review status, without admission."""
    with catalog.database(database, mode="ro") as db:
        rows = db.execute("SELECT id,run_id,sources,project,correspondence,human_review,verification FROM artifacts ORDER BY created_at").fetchall()
    if not rows:
        raise ValueError("The catalog has no artifacts to compare")
    artifacts = []
    for identity, run_id, source, project, report, review, verification in rows:
        files = json.loads(project)
        root = destination / "projects" / identity
        for name, value in files.items():
            relative = Path(name)
            if relative.anchor or ".." in relative.parts:
                raise ValueError("Invalid catalog project path")
            if value["encoding"] == "utf-8" and (name.endswith(".lean") or name in ("lean-toolchain", "lake-manifest.json", "lakefile.toml")):
                content = value["content"]
                if hashlib.sha256(content.encode()).hexdigest() != value["sha256"]:
                    raise ValueError("Catalog project content does not match its hash")
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode("utf-8"))
        modules = artifact_modules(files, json.loads(verification))
        artifacts.append({"artifact": identity, "run_id": run_id, "human_review": review, "module_sources": modules,
                          "sources": json.loads(source), "correspondence": json.loads(report),
                          "project": str(root), "files": {k: v["sha256"] for k, v in files.items()},
                          "lean_toolchain": files.get("lean-toolchain", {}).get("content", "").strip()})
    return artifacts


def validate_discovery(report, artifacts, snapshot, *, common_files=None, report_unavailable=False,
                       allow_incomplete_candidates=False):
    if not isinstance(report, dict) or not isinstance(report.get("summary"), str) or not report["summary"].strip():
        raise ValueError("Discovery must explain its findings")
    by_id = {a["artifact"]: a for a in artifacts}
    requested = {(a["artifact"], s["id"]) for a in artifacts for s in a["sources"]}
    coverage, candidates = report.get("coverage"), report.get("candidates")
    if not isinstance(coverage, list) or not isinstance(candidates, list):
        raise ValueError("Discovery requires coverage and candidates")
    covered = set()
    for entry in coverage:
        pair = (entry.get("artifact"), entry.get("source_id"))
        if (pair not in requested or pair in covered or entry.get("status") not in ("candidates", "no_match", "no_local_definition")
                or not isinstance(entry.get("reason"), str) or not entry["reason"].strip()):
            raise ValueError("Invalid discovery coverage")
        covered.add(pair)
    if covered != requested:
        raise ValueError("Discovery must account for every catalog source/version")
    ids, with_candidates = set(), set()
    unavailable = []
    external_modules = snapshot.get("module_sources", archived_module_paths(snapshot["files"]))
    local_modules = archived_module_paths(common_files) if common_files is not None else None
    for candidate in candidates:
        pair = (candidate.get("artifact"), candidate.get("source_id"))
        if pair not in requested or not isinstance(candidate.get("id"), str) or not candidate["id"].strip() or candidate["id"] in ids:
            raise ValueError("Invalid candidate identity")
        ids.add(candidate["id"])
        with_candidates.add(pair)
        for key in ("local_module", "local_declaration", "external_module", "external_declaration"):
            if not lean_name(candidate.get(key)):
                raise ValueError("Invalid candidate Lean name")
        available = local_modules if local_modules is not None else by_id[pair[0]].get("module_sources", archived_module_paths(by_id[pair[0]]["files"]))
        missing = []
        if candidate["local_module"] not in available:
            missing.append("Candidate local module is absent from the artifact")
        if candidate["external_module"] not in external_modules:
            missing.append("Candidate external module is absent from the snapshot")
        if missing:
            if not report_unavailable:
                raise ValueError(missing[0])
            unavailable.append({**candidate, "module_checks": missing})
        if candidate.get("relationship") not in ("equivalence", "embedding", "restriction", "related"):
            raise ValueError("Invalid candidate relationship")
        for key in ("statement", "reason", "obstacles"):
            if not isinstance(candidate.get(key), str) or not candidate[key].strip():
                raise ValueError("Candidate needs a bridge statement, reason and obstacles")
    marked = {(e["artifact"], e["source_id"]) for e in coverage if e["status"] == "candidates"}
    if not with_candidates <= marked or (not allow_incomplete_candidates and with_candidates != marked):
        raise ValueError("Candidate list and source coverage disagree")
    return unavailable


def discover(config, library, project, agent=agents.run_agent):
    if library not in config.get("reference_libraries", {}):
        raise ValueError("Unregistered reference library: " + library)
    project = Path(project).resolve()
    before = project_files(project)
    snapshot = library_snapshot(config["reference_libraries"][library], config)
    directory = external_state(config["state_dir"]) / "discoveries" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:10])
    directory.mkdir(parents=True)
    state = {"status": "discovering", "library": library, "created_at": time.time(), "directory": str(directory)}
    atomic_json(directory / "discovery.json", state)
    atomic_json(directory / "config.local.json", config)
    atomic_json(directory / "reference.local.json", snapshot)
    print(json.dumps(state), flush=True)
    try:
        artifacts = inventory(config["database"], directory)
        atomic_json(directory / "inventory.local.json", artifacts)
        frozen_inventory = project_files(directory / "projects")
        report = agent(config, project, "discovery", directory / "agent", agents.prompt(
            "discovery", inventory=directory / "inventory.local.json", reference=directory / "reference.local.json"))
        if (project_files(project) != before or project_files(directory / "projects") != frozen_inventory
                or json.loads((directory / "inventory.local.json").read_bytes()) != artifacts
                or json.loads((directory / "reference.local.json").read_bytes()) != snapshot):
            raise ValueError("Discovery inputs changed during inspection")
        verify_references({library: snapshot}, config)
        validate_discovery(report, artifacts, snapshot)
        atomic_json(directory / "candidates.json", {"format": "autoformalizer.bridge-candidates.v1",
                    "authority": "model_suggestion", "proof_status": "unproved", "human_approval": False,
                    "library": library, "reference": snapshot, "inventory_sha256": digest(artifacts), "report": report})
        state.update(status="candidates_ready", candidates=len(report["candidates"]), sources=len(report["coverage"]))
    except (Exception, KeyboardInterrupt) as error:
        state.update(status="error", error=str(error))
        raise
    finally:
        state["updated_at"] = time.time()
        atomic_json(directory / "discovery.json", state)
    return state


def candidate_obligation(directory, candidate_id):
    """Make a reviewable proof request, never a proof or an approval."""
    directory = Path(directory)
    evidence = json.loads((directory / "candidates.json").read_bytes())
    artifacts = json.loads((directory / "inventory.local.json").read_bytes())
    if digest(artifacts) != evidence["inventory_sha256"]:
        raise ValueError("Discovery inventory changed")
    validate_discovery(evidence["report"], artifacts, evidence["reference"])
    candidates = [c for c in evidence["report"]["candidates"] if c["id"] == candidate_id]
    if len(candidates) != 1:
        raise ValueError("Unknown bridge candidate")
    candidate = candidates[0]
    if candidate["relationship"] == "related":
        raise ValueError("A related concept needs a concrete transport contract before a bridge run")
    snapshot = evidence["reference"]
    return {"obligations": [{"id": candidate["id"], "kind": "bridge", "statement": candidate["statement"],
            "bridge": {"local": {"module": candidate["local_module"], "declaration": candidate["local_declaration"]},
                       "external": {"library": evidence["library"], "revision": snapshot["revision"] or snapshot["files_sha256"],
                                    "files_sha256": snapshot["files_sha256"],
                                    "module": candidate["external_module"], "declaration": candidate["external_declaration"]}}}]}
