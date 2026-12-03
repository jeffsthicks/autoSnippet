"""Produce a read-only, artifact-bound index using the project's pinned Lean and Lake."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from . import catalog
from .cache import prune_after_completion
from .locking import worker_lock
from .files import project_files, run_lock
from .process import execute_lean
from .verify import ALLOWED_AXIOMS, lake_environment, lean_name


def review_library_roots(project, manifest):
    # Trust the pinned upstream and the package that supplied the compiled module.
    upstreams = {"https://github.com/leanprover-community/mathlib4": "Mathlib",
                 "https://github.com/taucetiproject/tauceti": "Tau Ceti"}
    roots = {}
    for package in manifest.get("packages", []):
        url = (package.get("url") or "").rstrip("/").removesuffix(".git").lower()
        if package.get("type") == "git" and package.get("rev") and url in upstreams:
            root = project / manifest.get("packagesDir", ".lake/packages") / package["name"]
            roots[root.resolve()] = upstreams[url]
    return roots


def prepare(directory, expected_artifact=None):
    directory = Path(directory).resolve()
    with worker_lock(directory / "explorer.lock", busy="Explorer preparation is already running for this run"):
        with run_lock(directory):
            return _prepare(directory, expected_artifact)


def _prepare(directory, expected_artifact):
    state = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    if expected_artifact and state.get("artifact") != expected_artifact:
        raise ValueError("The run artifact changed before indexing")
    if not state.get("artifact"):
        raise ValueError("The run needs an admitted artifact")
    config = json.loads((directory / "config.local.json").read_text(encoding="utf-8"))
    artifact = catalog.export(config["database"], state["artifact"])
    project = directory / "project"
    frozen = artifact["verification"]["build"]["files"]
    if project_files(project) != frozen:
        raise ValueError("The run project differs from the admitted build")
    manifest = json.loads(artifact["project"].get("lake-manifest.json", {}).get("content", "{}"))
    library_roots = review_library_roots(project, manifest)
    matches = artifact["correspondence"]["matches"]
    modules = sorted({m["module"] for m in matches})
    roots = sorted({m["declaration"] for m in matches})
    if not all(lean_name(n) for n in roots + modules):
        raise ValueError("Invalid Lean name in the correspondence report")
    local = [p[:-5].replace("/", ".") for p in frozen if p.endswith(".lean")]
    with tempfile.TemporaryDirectory(dir=directory, prefix="explorer-") as tmp:
        tmp = Path(tmp)
        code = (Path(__file__).with_name("Explorer.lean")).read_text(encoding="utf-8")
        code = "".join("import " + m + "\n" for m in modules) + code
        extra = directory / "explorer-specializations.lean"
        extra_roots = ""
        if extra.is_file():
            source = extra.read_text(encoding="utf-8")
            if not source.startswith("-- artifact: " + artifact["id"] + "\n"):
                raise ValueError("Explorer specializations must identify the displayed artifact")
            code += "\n" + source + "\n"
            allowed = json.dumps(sorted(ALLOWED_AXIOMS))
            extra_roots = " ++ (← FormalizationExplorer.specializations #" + allowed + ")"
        code += "\nrun_meta do\n  FormalizationExplorer.extract (#" + json.dumps(roots, ensure_ascii=False) + extra_roots + ")"
        code += " #" + json.dumps(local, ensure_ascii=False) + "\n"
        script = tmp / "Inspect.lean"
        script.write_text(code, encoding="utf-8", newline="")
        for args, log in [(["build", *("+" + m for m in modules)], "lake.log"),
                          (["env", "lean", str(script)], "index.log")]:
            log = tmp / log
            if execute_lean(
                config, [config["lake"], *args], cwd=project, log=log,
                timeout=config["build_timeout_seconds"], env=lake_environment(config),
            ):
                raise ValueError("Lean explorer extraction failed: " + log.read_text(encoding="utf-8")[-2500:])
        database = tmp / "explorer.sqlite"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE metadata(artifact TEXT NOT NULL)")
            db.execute("INSERT INTO metadata VALUES(?)", (artifact["id"],))
            db.execute("CREATE TABLE nodes(name TEXT PRIMARY KEY, node TEXT NOT NULL)")
            module_libraries = {}
            relations = {}
            with log.open(encoding="utf-8") as output:
                for line in output:
                    if line.startswith("AF_SPECIALIZATION "):
                        relation = json.loads(line.removeprefix("AF_SPECIALIZATION "))
                        relations.setdefault(relation["source"], []).append(relation)
                    elif line.startswith("AF_MODULE "):
                        module, filename = json.loads(line.removeprefix("AF_MODULE "))
                        compiled = (project / filename).resolve()
                        for root, library in library_roots.items():
                            if compiled.is_relative_to(root):
                                module_libraries[module] = library
                    elif line.startswith("AF_NODE "):
                        node = json.loads(line.removeprefix("AF_NODE "))
                        if node["name"] in relations:
                            node["specializations"] = relations[node["name"]]
                        if node["module"] in module_libraries:
                            node["review_library"] = module_libraries[node["module"]]
                        db.execute("INSERT INTO nodes VALUES(?,?)", (node["name"], json.dumps(node)))
            found = {row[0] for row in db.execute("SELECT name FROM nodes")}
            targets = {r["target"] for group in relations.values() for r in group}
            if not (set(roots) | relations.keys() | targets) <= found:
                raise ValueError("Some matched declarations are absent from the compiled environment")
        if project_files(project) != frozen:
            raise ValueError("The reviewed files changed during indexing")
        if json.loads((directory / "run.json").read_text(encoding="utf-8")).get("artifact") != artifact["id"]:
            raise ValueError("The run artifact changed during indexing")
        database.replace(directory / "explorer.sqlite")
    prune_after_completion(project, config)
    return {"artifact": artifact["id"], "declarations": len(found)}
