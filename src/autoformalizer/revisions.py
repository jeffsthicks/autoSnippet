"""Revise one private Lake project and retain separate evidence for each affected request."""

from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from . import catalog, verify
from .files import atomic_json, copy_project, digest, project_files, sqlite_uri
from .lake_project import archived_module_paths, configured_modules, module_imports


def importers(config, project, files, *, modules=None):
    if modules is None:
        modules = configured_modules(config, project, files)
    if modules is None:
        return None
    reverse = defaultdict(set)
    names = [f for f in files if f.endswith(".lean") and Path(f).name != "lakefile.lean"]
    try:
        for file, imports in module_imports(config, project, names):
            for module in imports:
                if dependency := modules.get(module):
                    reverse[dependency].add(file)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # Older toolchains may lack this format. Review all local records.
        return None
    return {file: sorted(users) for file, users in reverse.items()}


def outstanding_requests(db, row):
    notes = []
    if row["human_review"] == "request_changes":
        review = db.execute("SELECT note FROM human_reviews WHERE artifact_id=? AND decision='request_changes' "
                            "ORDER BY created_at DESC,rowid DESC LIMIT 1", (row["id"],)).fetchone()
        if review:
            notes.append(review["note"])
    pairs = {(r["source_id"], r["module"], r["declaration"]): r for r in catalog.pair_reviews(db, row["id"])}
    notes.extend(f"{source} ({module}, {decl}): {r['note']}" for (source, module, decl), r in pairs.items()
                 if r["decision"] == "request_changes")
    return notes


def plan(config, project, artifact, feedback=""):
    files = project_files(project)
    plans = {}
    live = configured_modules(config, project, files) or {}
    path = Path(config["database"]).resolve()
    if not path.is_file():
        raise ValueError("No catalog at " + str(path))
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='autoformalizer_meta'").fetchone() or (
                db.execute("SELECT version FROM autoformalizer_meta").fetchone()[0] not in (1, 2)):
            raise ValueError("Unsupported autoformalizer catalog")
        hidden = {r[0] for r in db.execute("SELECT predecessor FROM artifact_revisions")} if catalog.has_revisions(db) else set()
        if artifact in hidden:
            raise ValueError("Selected artifact already has a successor. Start from the current version.")
        for row in db.execute("SELECT id,run_id,human_review,sources,correspondence,verification FROM artifacts"):
            identity = row["id"]
            if identity in hidden:
                continue
            old_files = json.loads(row["verification"])["build"]["files"]
            modules = sorted({m["module"] for m in json.loads(row["correspondence"])["matches"]})
            old_paths = archived_module_paths(old_files)
            same_layout = all(old_files.get(name) == files.get(name) for name in ("lakefile.toml", "lakefile.lean"))
            local = {f: module for module in modules
                     for f in ([live[module]] if same_layout and live.get(module) in old_files else old_paths.get(module, ()))}
            present = {f: m for f, m in local.items() if f in files}
            if identity != artifact and not present:
                continue
            stale = sorted(f for f in local if files.get(f) != old_files[f])
            sources = json.loads(row["sources"])
            plans[identity] = {"run_id": row["run_id"], "sources": sources, "modules": present,
                               "baseline_differences": stale, "requests": outstanding_requests(db, row)}
            if any(s.get("kind") == "bridge" for s in sources):
                provenance = db.execute("SELECT provenance FROM artifacts WHERE id=?", (identity,)).fetchone()[0]
                plans[identity]["reference_hashes"] = {name: ref["files_sha256"] for name, ref in
                    json.loads(provenance).get("reference_libraries", {}).items()}
    if artifact not in plans:
        raise ValueError("Unknown revision artifact")
    if feedback.strip():
        plans[artifact]["requests"].append(feedback.strip())
    return {"primary": artifact, "records": plans, "importers": importers(config, project, files, modules=live or None),
            "baseline_sha256": digest(files)}


def affected_files(plan, baseline, current, *, config=None, project=None):
    root = plan["primary"]
    changed = {f for f in baseline.keys() | current.keys() if baseline.get(f) != current.get(f)}
    root_modules = set(plan["records"][root]["modules"])
    # Before an edit (or for a new wrapper), the old mappings bound the initial
    # scope. Once an existing mapped file changes, its actual consumers are known.
    pending = set(changed)
    if changed.isdisjoint(root_modules):
        pending.update(root_modules)
    graphs = [plan["importers"]]
    if config and any(f.endswith(".lean") for f in current.keys() - baseline.keys()):
        # A new local module can also satisfy an existing import. Keep the old
        # graph for callers of removed modules, and resolve the new layout too.
        graphs.append(importers(config, project, current))
    # Build configuration and non-Lean inputs can affect any elaborated module.
    all_records = None in graphs or any(not f.endswith(".lean") or Path(f).name == "lakefile.lean" for f in changed)
    reached = set(pending)
    while pending and not all_records:
        file = pending.pop()
        for reverse in graphs:
            for user in reverse.get(file, ()):
                if user not in reached:
                    pending.add(user)
                    reached.add(user)
    return None if all_records else reached


def affected(plan, baseline, current, *, config=None, project=None, required=()):
    reached = affected_files(plan, baseline, current, config=config, project=project)
    root = plan["primary"]
    return [root, *sorted(k for k, v in plan["records"].items() if k != root and
                          (reached is None or k in required or not reached.isdisjoint(v["modules"])))]


def describe(plan, identities):
    return [{"artifact": key, "run": plan["records"][key]["run_id"],
             "source": plan["records"][key]["sources"][0]["id"],
             "baseline_differences": plan["records"][key]["baseline_differences"],
             "role": "requested" if key == plan["primary"] else "downstream"} for key in identities]


def check_baseline(plan, keys):
    for key in keys:
        differences = plan["records"][key]["baseline_differences"]
        if differences:
            raise ValueError(f"Use an integrated project containing the admitted modules for {key}. "
                             "Differing or missing files: " + ", ".join(differences))


def check_references(record, references):
    for name, checksum in record.get("reference_hashes", {}).items():
        if references.get(name, {}).get("files_sha256") != checksum:
            raise ValueError("Bridge reference differs from the admitted revision baseline: " + name)


def scope(plan, keys, round_dir):
    # Original labels are scoped by artifact, even when two papers use the same label.
    index = []
    for key in keys:
        record = plan["records"][key]
        evidence = round_dir if key == plan["primary"] else round_dir / "downstream" / key
        path = evidence / "sources.json"
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != record["sources"]:
                raise ValueError("Original human mathematics changed during revision")
        else:
            atomic_json(path, record["sources"])
        index.append({"predecessor": key, "sources": str(path), "modules": sorted(set(record["modules"].values())),
                      "requests": record["requests"], "role": "requested" if key == plan["primary"] else "downstream"})
    atomic_json(round_dir / "revision-scope.json", index)
    return index


def publish(directory, config, state):
    """Finish dashboard run publication, including after interruption just after SQL commit."""
    with catalog.database(config["database"], mode="ro") as db:
        if not catalog.has_revisions(db):
            return None
        rows = list(db.execute("""SELECT a.id,a.run_id,a.created_at,a.sources,a.provenance,r.predecessor,
            json_extract(a.verification,'$.build.project_sha256') AS project_hash
            FROM artifact_revisions r JOIN artifacts a ON a.id=r.successor WHERE revision_run=?""", (directory.name,)))
    if not rows:
        return None
    root_id = next(row["id"] for row in rows if row["run_id"] == directory.name)
    for row in rows:
        target = directory.parent / row["run_id"]
        if target == directory:
            continue
        if target.exists():
            if json.loads((target / "run.json").read_text(encoding="utf-8")).get("artifact") != row["id"]:
                raise ValueError("Conflicting downstream run directory: " + str(target))
            continue
        provenance = json.loads(row["provenance"])
        evidence = Path(provenance["evidence_directory"])
        sources = json.loads(row["sources"])
        # Rename a complete directory so dashboard readers never see a partial run.
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            staged = Path(tmp) / "run"
            files = copy_project(directory / "project", staged / "project")
            build = json.loads((evidence.parent.parent / "build.json").read_text(encoding="utf-8"))
            if files != build["files"] or digest(files) != row["project_hash"]:
                raise ValueError("Integrated project differs from the admitted revision")
            review = staged / "round-0001"
            shutil.copytree(evidence, review)
            for name in ("build.json", "build.log"):
                shutil.copy2(evidence.parent.parent / name, review / name)
            atomic_json(staged / "sources.json", sources)
            atomic_json(staged / "config.local.json", config)
            atomic_json(staged / "run.json", {
                "id": row["run_id"], "status": "model_matched", "created_at": state["created_at"],
                "updated_at": row["created_at"], "rounds": 1, "artifact": row["id"], "human_review": "pending",
                "initial_project": files, "sources_sha256": digest(sources), "config_sha256": digest(config),
                "feedback": "", "revision_run": directory.name})
            staged.rename(target)
    run_ids = {r["predecessor"]: r["run_id"] for r in rows}
    return {"artifact": root_id, "successors": {r["predecessor"]: r["id"] for r in rows},
            "revision_scope": [dict(member, successor_run=run_ids[member["artifact"]]) for member in state["revision_scope"]]}
