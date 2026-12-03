"""One incremental declaration index for a Git library and its published revisions."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile
import zlib

from formalization_viewer.explorer_index import (
    INDEX_FILENAME, INDEX_VERSION, callers, indexed_inventory, indexed_node, source_range,
)

from . import library, verify
from .files import digest, external_state, project_files, sqlite_uri
from .lake_traces import read_trace_metadata
from .lake_project import layout, run as lake
from .lean_preview import declaration_preview

PROBE = Path(__file__).with_name("LibraryIndex.lean")
SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions(library TEXT, revision TEXT, package TEXT, PRIMARY KEY(library,revision));
CREATE TABLE IF NOT EXISTS modules(library TEXT, revision TEXT, module TEXT, version TEXT, path TEXT, PRIMARY KEY(library,revision,module));
CREATE TABLE IF NOT EXISTS display(version TEXT,name TEXT,fragments TEXT,explicit_type TEXT,PRIMARY KEY(version,name));
CREATE TABLE IF NOT EXISTS source_links(version TEXT PRIMARY KEY, spans BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS external_nodes(library TEXT,revision TEXT,module TEXT,name TEXT,data TEXT, PRIMARY KEY(library,revision,module,name));
CREATE TABLE IF NOT EXISTS snapshots(version TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS declarations(version TEXT,name TEXT,kind TEXT,signature TEXT,location TEXT,axioms TEXT,fields TEXT,PRIMARY KEY(version,name));
CREATE TABLE IF NOT EXISTS edges(version TEXT,caller TEXT,target TEXT,target_module TEXT, PRIMARY KEY(version,caller,target,target_module));
CREATE INDEX IF NOT EXISTS callers ON edges(target,target_module);
CREATE INDEX IF NOT EXISTS names ON declarations(name);
"""


def probe_source():
    return (
        PROBE.with_name("Explorer.lean").read_text(encoding="utf-8") + "\n" + PROBE.read_text(encoding="utf-8").removeprefix("import Lean\n")
    )


def pack(text):
    return zlib.compress(text.encode(), 3) if len(text) > 512 else text




def constant_references(ilean):
    references = ilean["references"]
    if isinstance(references, list):
        # Version 6 stores alternating tagged reference keys and values.
        entries = iter(references)
        for key, refs in zip(entries, entries, strict=True):
            if key[0] == 0:
                _, module, name = key
                yield module, name, refs["usages"]
    else:
        for key, refs in references.items():
            if target := json.loads(key).get("c"):
                yield target["m"], target["n"], refs["usages"]


def source_links(source, ilean):
    """Map compiler occurrences to UTF-16 offsets within the exact declaration excerpt."""
    lines = [0]
    for line in source.splitlines(keepends=True):
        lines.append(lines[-1] + len(line.encode("utf-16-le")) // 2)
    spans = {}
    for module, name, usages in constant_references(ilean):
        for use in usages:
            if len(use) < 5 or not isinstance(use[4], str):
                continue
            caller = use[4]
            loc = ilean["decls"].get(caller)
            if not loc or caller == name or not (loc[:2] <= use[:2] < use[2:4] <= loc[2:4]):
                continue
            if not 0 <= loc[0] <= use[0] <= use[2] < len(lines):
                continue
            origin = lines[loc[0]] + loc[1]
            spans.setdefault(caller, []).append([
                lines[use[0]] + use[1] - origin, lines[use[2]] + use[3] - origin, module, name,
            ])
    return spans


def database(state):
    return Path(state) / "library-index.sqlite"


def connect(state):
    path = database(state)
    if not path.is_file():
        raise ValueError("The library index is being prepared. Run index-library for this library.")
    db = sqlite3.connect(sqlite_uri(path.resolve()) + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def export_index(state, name, revision, output):
    output = Path(output).expanduser().resolve()
    if output.exists() or output.suffix.lower() != ".zip":
        raise ValueError("Choose a new .zip archive for the Lean index")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        path = Path(directory)
        snapshot = path / INDEX_FILENAME
        with closing(sqlite3.connect(snapshot, uri=True)) as db, db:
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version={INDEX_VERSION}")
            db.execute("ATTACH DATABASE ? AS source", (database(state).resolve().as_uri() + "?mode=ro",))
            args = name, revision
            db.execute("INSERT INTO revisions SELECT * FROM source.revisions WHERE library=? AND revision=?", args)
            db.execute("INSERT INTO modules SELECT * FROM source.modules WHERE library=? AND revision=?", args)
            if not db.execute("SELECT 1 FROM modules LIMIT 1").fetchone():
                raise ValueError("No Lean modules indexed for " + revision)
            for table in ("declarations", "edges", "display", "source_links", "snapshots"):
                db.execute(f"INSERT INTO {table} SELECT * FROM source.{table} WHERE version IN (SELECT version FROM modules)")
        staged = path / "index.zip"
        with ZipFile(staged, "w", compression=ZIP_DEFLATED) as archive:
            archive.write(snapshot, INDEX_FILENAME)
        output.hardlink_to(staged)
    return str(output)


def indexed_modules(state, library_name, revision):
    if database(state).is_file():
        with closing(connect(state)) as db:
            rows = dict(db.execute("SELECT module,path FROM modules WHERE library=? AND revision=?",
                                   (library_name, revision)))
            if rows:
                return rows
    return None


def prepare(config, *, locked=False, build_default=False, report=lambda *_: None, work_dir=None, expected_revision=None):
    from contextlib import nullcontext
    from .library_updates import active_lake

    name, project, _ = library.settings(config)
    state = external_state(config["state_dir"])
    state.mkdir(parents=True, exist_ok=True)
    with (
        nullcontext() if locked else library.workspace_lock(project),
        nullcontext(work_dir) if work_dir is not None else tempfile.TemporaryDirectory(dir=state) as work,
    ):
        revision = library.clean_revision(project)
        if expected_revision is not None and revision != expected_revision:
            raise ValueError("The imported checkout revision changed before indexing")
        return index_checkout(active_lake(config, project), project, name, revision, Path(work),
                              build_default=build_default, report=report)


def index_checkout(config, project, name, revision, tmp, *, build_default=False, report=lambda *_: None):
    """Build a candidate's index before its publication pointer can advance."""
    files = project_files(project)
    library.check_committed_files(project, revision, files)
    library.pinned_dependencies(project)
    if build_default:
        build_log = tmp / "workspace-build.log"
        report("building", build_log)
        lake(config, project, ["build"], build_log)
        if "lake-manifest.json" not in files and (project / "lake-manifest.json").is_file():
            raise ValueError("Commit the Lake-generated lake-manifest.json on the source branch before importing")
        if library.clean_revision(project) != revision or project_files(project) != files:
            raise ValueError("Library checkout changed during its default Lake build")
    package, modules, out = layout(config, project, files, scratch=tmp)
    build_log = tmp / "library-build.log"
    report("building_modules", build_log)
    lake(config, project, ["build", *("+" + m for m in sorted(modules))], build_log)
    report("indexing")
    probe = probe_source()
    probe_hash = hashlib.sha256(probe.encode()).hexdigest()
    lake(config, project, ["env", "lean", "--version"], tmp / "lean-version.log")
    compiler = (tmp / "lean-version.log").read_text(encoding="utf-8").strip()
    records, changed = [], []
    with closing(sqlite3.connect(database(config["state_dir"]), timeout=60)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        for mod, file in sorted(modules.items()):
            prefix = out.joinpath(*mod.split("."))
            trace = read_trace_metadata(Path(str(prefix) + ".trace"))
            version = digest(
                [
                    mod,
                    files[file],
                    compiler,
                    trace.get("schemaVersion"),
                    trace.get("depHash"),
                    trace.get("inputs"),
                    trace.get("outputs"),
                    probe_hash,
                ]
            )
            records.append((name, revision, mod, version, file))
            metadata = Path(str(prefix) + ".ilean")
            if not db.execute("SELECT 1 FROM snapshots WHERE version=?", (version,)).fetchone():
                changed.append((mod, version, metadata))
            if not db.execute("SELECT 1 FROM source_links WHERE version=?", (version,)).fetchone():
                spans = source_links((project / file).read_bytes().decode(), json.loads(metadata.read_bytes()))
                with db:
                    db.execute("INSERT OR IGNORE INTO source_links VALUES(?,?)",
                               (version, pack(json.dumps(spans, ensure_ascii=False, separators=(",", ":")))))
        for start in range(0, len(changed), 32):
            batch = changed[start : start + 32]
            names = [m for m, _, _ in batch]
            script = tmp / "LibraryScan.lean"
            script.write_text(
                "".join("import " + m + "\n" for m in names)
                + probe
                + "\nset_option maxHeartbeats 0 in\nrun_meta Autoformalizer.LibraryIndex.extract #"
                + json.dumps(names, ensure_ascii=False)
                + "\n", encoding="utf-8", newline=""
            )
            log = tmp / "library-scan.log"
            # Lake resolves individual imports even when two packages share a module prefix.
            lake(config, project, ["lean", str(script)], log)
            formats = {m: (v, json.loads(p.read_bytes())) for m, v, p in batch}
            found = set()
            with db, log.open(encoding="utf-8") as stream:
                for line in stream:
                    if line.startswith("AF_MODULE "):
                        found.add(json.loads(line[10:]))
                    if not line.startswith("AF_DECL "):
                        continue
                    d = json.loads(line[8:])
                    version, ilean = formats[d["module"]]
                    n = d["name"]
                    db.execute(
                        "INSERT OR REPLACE INTO declarations VALUES(?,?,?,?,?,?,?)",
                        (
                            version,
                            n,
                            d["kind"],
                            d["type"],
                            json.dumps(ilean["decls"].get(n)),
                            json.dumps(d["axioms"]),
                            json.dumps(d["fields"]),
                        ),
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO display VALUES(?,?,?,?)",
                        (
                            version,
                            n,
                            pack(json.dumps(d["signature"], ensure_ascii=False)),
                            pack(d["explicit"]),
                        ),
                    )
                    db.executemany(
                        "INSERT OR IGNORE INTO edges VALUES(?,?,?,?)",
                        ((version, n, target, module) for module, target in d["deps"] if target != n),
                    )
                if found != set(names):
                    raise ValueError("Compiler extraction missed a library module")
                for version, ilean in formats.values():
                    for module, target, usages in constant_references(ilean):
                        db.executemany(
                            "INSERT OR IGNORE INTO edges VALUES(?,?,?,?)",
                            (
                                (version, u[4], target, module)
                                for u in usages
                                if len(u) > 4 and isinstance(u[4], str) and u[4] != target
                            ),
                        )
                    db.execute("INSERT OR IGNORE INTO snapshots VALUES(?)", (version,))
        if library.clean_revision(project) != revision or project_files(project) != files:
            raise ValueError("Library checkout changed during indexing")
        library.pinned_dependencies(project)
        with db:
            replaced = {
                r[0]
                for r in db.execute(
                    "SELECT version FROM modules WHERE library=? AND revision=?", (name, revision)
                )
            }
            db.execute("DELETE FROM modules WHERE library=? AND revision=?", (name, revision))
            db.execute("INSERT OR REPLACE INTO revisions VALUES(?,?,?)", (name, revision, package))
            db.executemany("INSERT OR REPLACE INTO modules VALUES(?,?,?,?,?)", records)
            for version in replaced - {r[3] for r in records}:
                if not db.execute("SELECT 1 FROM modules WHERE version=?", (version,)).fetchone():
                    for table in ("edges", "declarations", "display", "source_links", "snapshots"):
                        db.execute(f"DELETE FROM {table} WHERE version=?", (version,))

        return {
            "library": name,
            "revision": revision,
            "modules": len(records),
            "rebuilt": len(changed),
            "declarations": db.execute(
                "SELECT count(*) FROM declarations d JOIN modules m ON m.version=d.version WHERE m.library=? AND m.revision=?",
                (name, revision),
            ).fetchone()[0],
        }


def current_revision(spec, catalog_path):
    return library.published_revision(catalog_path, spec)


def browse(
    state, catalog_path, spec, *, revision="", search="", module="", namespace="", offset=0, declaration="", explorer=False
):
    if not spec:
        raise ValueError("Configure a shared library to browse it")
    spec = {**spec, "state_dir": state}
    current = current_revision(spec, catalog_path)
    revision = revision or current
    if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise ValueError("Invalid library commit")
    if spec.get("portable"):
        if revision != current:
            raise ValueError("Open the companion checkout for that revision")
        return historical(catalog_path, spec, revision, declaration, module, current, search, namespace,
                          offset, retained_name=spec["name"])
    retained_name = retained_library(catalog_path, revision) if revision != current else None
    if retained_name:
        page = historical(catalog_path, spec, revision, declaration, module, current, search, namespace,
                          offset, retained_name=retained_name)
        if declaration:
            if current_match := current_declaration(state, spec, current, module, declaration):
                page["current_module"] = current_match["module"]
            page["successors"] = successor_citations(catalog_path, revision, page["node"]["citations"])
        return page
    with closing(connect(state)) as db:
        name = spec["name"]
        args = (name, revision)
        rev = db.execute("SELECT package FROM revisions WHERE library=? AND revision=?", args).fetchone()
        if not rev:
            page = historical(
                catalog_path, spec, revision, declaration, module, current, search, namespace, offset
            )
            if declaration:
                page.update(current_location(db, name, current, page["node"], revision))
                page["successors"] = successor_citations(catalog_path, revision, page["node"]["citations"])
            return page
        if revision != current:
            library.git(spec["project"], "merge-base", "--is-ancestor", revision, current)
        result = dict(library=name, revision=revision, current=current, package=rev[0])
        if declaration:
            node = indexed_node(db, args, module, declaration,
                                lambda path: library.blob(Path(spec["project"]), revision, path).decode(),
                                explorer=explorer)
            if not node:
                return external_node(spec, result, module, declaration, db, args, catalog_path)
            node["citations"] = citations(catalog_path, name, declaration, node["module"])
            successors = (
                successor_citations(catalog_path, revision, node["citations"]) if current != revision else []
            )
            return {
                **result,
                "node": node,
                "successors": successors,
                **current_location(db, name, current, node, revision),
            }
        return {**result, **indexed_inventory(db, args, search, module, namespace, offset)}


def citations(database, name, declaration, module):
    return [
        r
        for r in library.annotations(database, declaration=declaration)
        if r["library"] == name and r["module"] == module
    ]


def successor_citations(catalog_path, revision, citations):
    if not citations:
        return []
    result = []
    with closing(sqlite3.connect(sqlite_uri(Path(catalog_path).resolve()) + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_successors'").fetchone():
            return result
        db.row_factory = sqlite3.Row
        for citation in citations:
            if citation["revision"] == revision:
                result.extend(
                    dict(r)
                    for r in db.execute(
                        """SELECT a.id,a.article,a.revision,l.source_id,l.module,l.declaration AS name
                    FROM annotation_successors s JOIN article_annotations a ON a.id=s.successor
                    JOIN annotation_links l ON l.annotation=a.id WHERE s.previous=? AND l.source_id=?""",
                        (citation["id"], citation["source_id"]),
                    )
                )
    return result


def current_location(db, library_name, current, node, revision):
    if revision == current:
        return {}
    row = db.execute(
        """SELECT m.module FROM declarations d JOIN modules m ON m.version=d.version
        WHERE m.library=? AND m.revision=? AND d.name=?""",
        (library_name, current, node["name"]),
    ).fetchone()
    return {"current_module": row[0] if row else None}


def current_declaration(state, spec, revision, module, declaration):
    if not database(state).is_file():
        return None
    with closing(connect(state)) as db:
        locations = db.execute("""SELECT m.module FROM declarations d JOIN modules m ON m.version=d.version
            WHERE m.library=? AND m.revision=? AND d.name=? LIMIT 2""",
            (spec["name"], revision, declaration)).fetchall()
    if len(locations) == 1:
        return {"revision": revision, "module": locations[0][0], "declaration": declaration}
    if not locations and module:
        try:
            _, _, _, compiled = external_source({**spec, "state_dir": state}, revision, module)
            if compiled and declaration in json.loads(compiled.read_bytes()).get("decls", {}):
                return {"revision": revision, "module": module, "declaration": declaration}
        except (OSError, ValueError):
            pass
    return None


def retained_library(catalog_path, revision):
    path = Path(catalog_path).resolve()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retained_lean_sources'").fetchone():
            names = db.execute("SELECT DISTINCT library FROM retained_lean_sources WHERE revision=? LIMIT 2",
                               (revision,)).fetchall()
            if len(names) == 1:
                return names[0][0]
    return None




def historical(database, spec, rev, declaration, module, current, search="", namespace="", offset=0,
               *, retained_name=None):
    # Original admissions retained sources and audited names, but no caller index.
    name = retained_name or spec["name"]
    portable = bool(spec.get("portable"))
    base = dict(library=name, revision=rev, current=current, package=name, archived=True, portable=portable)
    if not Path(database).is_file():
        raise ValueError("Unknown published library revision")
    with closing(sqlite3.connect(sqlite_uri(Path(database).resolve()) + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='article_annotations'").fetchone():
            raise ValueError("Unknown published library revision")
        if not db.execute(
            "SELECT 1 FROM article_annotations WHERE library=? AND revision=?", (name, rev)
        ).fetchone():
            raise ValueError("Unknown published library revision")
        if not declaration:
            rows = db.execute(
                """SELECT DISTINCT l.module,l.declaration FROM annotation_links l
                JOIN article_annotations a ON a.id=l.annotation WHERE a.library=? AND a.revision=?
                ORDER BY l.declaration""",
                (name, rev),
            ).fetchall()
            selected = [
                {"module": m, "name": n, "kind": "Audited declaration", "signature": ""}
                for m, n in rows
                if (not module or m == module)
                and (not namespace or n.startswith(namespace + "."))
                and search.casefold() in n.casefold()
            ]
            start = max(0, int(offset))
            return {
                **base,
                "modules": sorted({m for m, _ in rows}),
                "total": len(selected),
                "results": selected[start : start + 80],
            }
    uses = citations(database, name, declaration, module)
    held = next((r for r in uses if r["revision"] == rev), None)
    evidence = library.annotations(database, identity=held["id"]) if held else None
    if retained_name:
        if not evidence:
            raise ValueError("Choose a declaration linked to this retained revision")
        resolved = library.declaration_source(spec, evidence, module, declaration, database=database)
        source, filename = resolved["source"], resolved["path"]
    else:
        project = Path(spec["project"])
        files = library.committed_module_paths(project, rev, module)
        if len(files) == 1:
            source = library.blob(project, rev, files[0]).decode()
            filename = files[0]
        elif evidence:
            resolved = library.declaration_source(spec, evidence, module, declaration)
            source, filename = resolved["source"], resolved["path"]
        else:
            raise ValueError("Declaration module is unavailable at this revision")
    preview = declaration_preview(source, declaration)
    if not preview["available"] and not any(c["revision"] == rev for c in uses):
        raise ValueError("Unknown declaration at this revision")
    axioms = evidence["verification"]["axioms"]["axioms"].get(declaration) if evidence else None
    return dict(
        **base,
        node=dict(
            name=declaration,
            module=module,
            path=filename,
            kind="Published declaration" if portable else "Archived declaration",
            signature=preview.get("text", ""),
            source=source,
            excerpt="",
            line=preview.get("line"),
            dependencies=[],
            callers=[],
            citations=uses,
            fields=[],
            axioms=axioms,
        ),
    )


def external_node(spec, result, module, name, db, args, catalog_path):
    if not module or not verify.lean_name(module):
        raise ValueError("Unknown declaration at this revision")
    project = Path(spec["project"])
    rev = result["revision"]
    args4 = (*args, module, name)
    known = db.execute("SELECT 1 FROM sqlite_master WHERE name='external_nodes'").fetchone()
    cached = (
        db.execute(
            "SELECT data FROM external_nodes WHERE library=? AND revision=? AND module=? AND name=?", args4
        ).fetchone()
        if known
        else None
    )
    if cached:
        package, node = json.loads(cached[0])
    else:
        held = None
        try:
            package, path, source, ilean = external_source(spec, rev, module)
        except ValueError:
            for item in citations(catalog_path, result["library"], name, module):
                if item["revision"] == rev:
                    doc = library.annotations(catalog_path, identity=item["id"])
                    held = doc.get("dependency_sources", {}).get(module)
                    if held:
                        break
            if not held:
                raise
            package, path, source, ilean = held["package"], held["path"], held["source"], None
        preview = declaration_preview(source, name)
        loc = json.loads(ilean.read_bytes())["decls"].get(name) if ilean and ilean.is_file() else None
        node = dict(
            name=name,
            module=module,
            path=path,
            kind="Dependency",
            signature=preview.get("text", ""),
            excerpt=source_range(source, loc),
            source=source,
            line=loc[0] + 1 if loc else preview.get("line"),
            axioms=None,
            fields=[],
            dependencies=[],
        )
        lake_bin = spec.get("lake")
        if held:
            node["axioms"] = doc["verification"]["axioms"]["axioms"].get(name)
        if not held and lake_bin and rev == library.published_revision(catalog_path, spec) and known:
            # Pinned source is available even during a competing library build.
            index_file = Path(db.execute("PRAGMA database_list").fetchone()[2])
            try:
                with (
                    library.workspace_lock(project),
                    tempfile.TemporaryDirectory(dir=index_file.parent) as work,
                ):
                    if library.clean_revision(project) == rev:
                        directory = Path(work)
                        script = directory / "Dependency.lean"
                        script.write_text(
                            "import "
                            + module
                            + "\n"
                            + probe_source()
                            + "\nset_option maxHeartbeats 0 in\nrun_meta Autoformalizer.LibraryIndex.one "
                            + json.dumps(module)
                            + " "
                            + json.dumps(name, ensure_ascii=False)
                            + "\n", encoding="utf-8", newline=""
                        )
                        log = directory / "probe.log"
                        lake(
                            {"lake": lake_bin, "build_timeout_seconds": 90},
                            project,
                            ["lean", str(script)],
                            log,
                        )
                        d = next(
                            json.loads(line[8:])
                            for line in log.read_text(encoding="utf-8").splitlines()
                            if line.startswith("AF_DECL ")
                        )
                        node.update(
                            kind=d["kind"],
                            signature=d["type"],
                            fragments=d["signature"],
                            explicit_type=d["explicit"],
                            axioms=d["axioms"],
                            fields=d["fields"],
                            dependencies=[{"name": n, "module": m} for m, n in d["deps"] if n != name],
                        )
                        with closing(sqlite3.connect(index_file)) as writer, writer:
                            writer.execute(
                                "INSERT OR REPLACE INTO external_nodes VALUES(?,?,?,?,?)",
                                (*args4, json.dumps([package, node], ensure_ascii=False)),
                            )
            except ValueError as error:
                if "workspace is in use" not in str(error):
                    raise
    node["callers"] = callers(db, args, module, name)
    node["citations"] = citations(catalog_path, result["library"], name, module)
    return {**result, "package": package, "node": node, "external": True}


def external_source(spec, revision, module):
    from .cache import local_dependency_path

    project = Path(spec["project"])
    manifest = json.loads(library.blob(project, revision, "lake-manifest.json"))
    relative = module.replace(".", "/") + ".lean"
    for pkg in manifest.get("packages", []):
        if pkg.get("type") == "path":
            directory = local_dependency_path(pkg)
            paths = library.git(project, "ls-tree", "-r", "-z", "--name-only", revision,
                                "--", directory.as_posix()).decode().split("\0")
            candidates = [p for p in paths if p.endswith("/" + relative)]
            if len(candidates) == 1:
                path = candidates[0]
                source = library.blob(project, revision, path).decode()
                compiled = project / directory / ".lake/build/lib/lean" / Path(relative).with_suffix(".ilean")
                if not compiled.is_file() or library.git(project, "rev-parse", "HEAD").decode().strip() != revision:
                    compiled = None
                return pkg["name"], path, source, compiled
            continue
        repo = project / ".lake/packages" / pkg["name"]
        if not repo.is_dir() or not pkg.get("rev"):
            continue
        subdir = Path(pkg.get("subDir") or ".")
        path = (subdir / relative).as_posix()
        # Lake packages with a srcDir keep the module name relative to that root.
        try:
            source = library.blob(repo, pkg["rev"], path).decode()
        except ValueError:
            candidates = (
                library.git(repo, "ls-tree", "-r", "-z", "--name-only", pkg["rev"], "--", subdir.as_posix())
                .decode()
                .split("\0")
            )
            candidates = [p for p in candidates if p.endswith("/" + relative)]
            if len(candidates) != 1:
                continue
            path = candidates[0]
            source = library.blob(repo, pkg["rev"], path).decode()
        compiled = repo / subdir / ".lake/build/lib/lean" / Path(relative).with_suffix(".ilean")
        # A location in a different dependency revision could identify another theorem.
        if library.git(repo, "rev-parse", "HEAD").decode().strip() != pkg["rev"]:
            compiled = None
        return pkg["name"], path, source, compiled
    toolchain = library.blob(project, revision, "lean-toolchain").decode().strip()
    if (
        module.split(".")[0] in ("Init", "Lean", "Std", "Lake")
        and library.blob(project, "HEAD", "lean-toolchain").decode().strip() == toolchain
    ):
        import shutil

        binary = spec.get("lake") or shutil.which("lake")
        if spec.get("state_dir"):
            from .library_updates import active_lake

            binary = active_lake({"library": spec, "state_dir": spec["state_dir"], "lake": binary}, project)["lake"]
        if binary:
            prefix = Path(binary).resolve().parent.parent
            for root in (prefix / "src/lean", prefix / "src/lean/lake"):
                if (root / relative).is_file():
                    return (
                        toolchain,
                        relative,
                        (root / relative).read_text(encoding="utf-8"),
                        prefix / "lib/lean" / Path(relative).with_suffix(".ilean"),
                    )
    raise ValueError("Pinned source for this external declaration is unavailable")


def suggestions(config, doc, source_id, selection):
    from . import passage_search

    sources = {s["id"]: s["text"] for s in doc["article"]["sources"]}
    if (
        source_id not in sources
        or not isinstance(selection, str)
        or not selection.strip()
        or len(selection) > 4000
    ):
        raise ValueError("Select text within a single article passage")
    spec = config["library"]
    with closing(connect(config["state_dir"])) as db:
        rows = db.execute(
            """SELECT d.name,m.module,d.signature FROM declarations d JOIN modules m ON m.version=d.version
            WHERE m.library=? AND m.revision=?""",
            (spec["name"], doc["library"]["revision"]),
        )
        prior = {m["declaration"] for m in doc["correspondence"]["matches"] if m["source_id"] == source_id}
        terms = passage_search.terms(selection)
        ranked = sorted(
            rows,
            key=lambda r: (
                len(terms & passage_search.terms(r["name"] + " " + r["signature"][:400])),
                r["name"] in prior,
            ),
            reverse=True,
        )
        choices = [
            dict(name=r["name"], module=r["module"], statement=r["signature"][:1200], origin="Compiler index")
            for r in ranked[:48]
        ]
    if not choices:
        for match in doc["correspondence"]["matches"]:
            if match["source_id"] == source_id:
                held = library.declaration_source(spec, doc, match["module"], match["declaration"], state=config["state_dir"])
                choices.append(
                    dict(
                        name=match["declaration"],
                        module=match["module"],
                        statement=held["preview"].get("text", held["source"])[:1200],
                        origin="Historical source",
                    )
                )
    return passage_search.search(config, sources[source_id], selection, choices)
