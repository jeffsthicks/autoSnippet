"""Local view of runs, retained evidence, and explicit human reviews."""

from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
import hashlib
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

from formalization_viewer import server as viewer_server
from formalization_viewer.manifest import load_library
from formalization_viewer.reader import Reader

from . import catalog, contributions, explorer, library, library_updates, passage_search, portable, workspace_git
from . import workspaces as workspace_registry
from .dashboard_actions import DashboardActions
from .files import IGNORED, is_link, sqlite_uri
from .lean_preview import declaration_index, declaration_preview
from .tex_preamble import document_parts, presentation
from .reader_context import article, bibliography, validate_context
from .lake_layout import artifact_modules, retained_modules
from .locking import worker_active
from .process import log_tail

ASSETS = Path(__file__).with_name("web")
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = 16 * 1024
LOCAL_ARTICLE_ID = r"[a-z0-9]+(?:-[a-z0-9]+)*"
LOCAL_ARTICLE_PAYLOAD = re.compile(rb'<script type="application/json" id="article-payload">(.*?)</script>', re.S)
LOCAL_ARTICLE_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data:; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
)
LOGS = {
    "build": "build.log", "axioms": "axioms.log",
    "author": "author/response.md", "matcher": "matcher/response.json",
    "author-events": "author/events.jsonl", "matcher-events": "matcher/events.jsonl",
    "author-errors": "author/stderr.log", "matcher-errors": "matcher/stderr.log",
}


def file_stamp(path):
    try:
        value = path.stat()
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    except FileNotFoundError:
        return None


def safe_path(root, name):
    """Only ordinary files beneath this root; never follow an agent-created link."""
    parts = Path(name).parts
    if not parts or Path(name).anchor or any(p in (".", "..") or p.startswith(".") for p in parts):
        raise FileNotFoundError("Unknown file")
    path = root
    for part in parts:
        path = path / part
        if is_link(path):
            raise FileNotFoundError("Linked files are not available")
    if not path.resolve().is_relative_to(root.resolve()):
        raise FileNotFoundError("Unknown file")
    return path


def read_json(root, name, default=None):
    path = safe_path(root, name)
    if not path.exists():
        return default
    if path.stat().st_size > MAX_EVIDENCE_BYTES:
        raise ValueError("Evidence file is too large to display")
    return json.loads(path.read_bytes())


def read_text(path, limit=512 * 1024, tail=False):
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if tail:
            stream.seek(max(0, size - limit))
        content = stream.read(limit)
    return {"text": content.decode("utf-8", errors="replace"), "truncated": size > limit}


def fine_correspondence(directory, artifact):
    """Validate optional presentation annotations without changing reviewed evidence."""
    missing = object()
    overlay = read_json(directory, "fine-correspondence.json", missing)
    if overlay is missing:
        return None
    if not isinstance(overlay, dict) or not artifact or overlay.get("artifact") != artifact["id"]:
        raise ValueError("Annotation must identify the exact stored artifact")
    report = overlay.get("report")
    if not isinstance(report, dict) or not isinstance(report.get("matches"), list) or not report["matches"]:
        raise ValueError("Annotation requires a nonempty matches list")
    if not isinstance(overlay.get("provenance"), dict):
        raise ValueError("Annotation requires provenance metadata")
    original = artifact["correspondence"]["matches"]
    def identity(match):
        return tuple(match[k] for k in ("source_id", "module", "declaration"))
    allowed = {identity(match) for match in original}
    verified = artifact["verification"]["axioms"]["axioms"]
    sources = {s["id"]: s["text"] for s in artifact["sources"]}
    covered, seen, matches = set(), set(), []
    for match in report["matches"]:
        fields = ("source_id", "module", "declaration", "source_excerpt", "explanation")
        if not isinstance(match, dict) or any(not isinstance(match.get(k), str) or not match[k].strip() for k in fields):
            raise ValueError("Every annotation requires source, declaration, exact excerpt and explanation")
        key = identity(match)
        if key not in allowed or match["declaration"] not in verified:
            raise ValueError("Annotation changes an original verified source/declaration mapping")
        excerpt, source = match["source_excerpt"], sources[match["source_id"]]
        offset = source.find(excerpt)
        if offset < 0 or source.find(excerpt, offset + 1) >= 0:
            raise ValueError("Annotation excerpt must occur exactly once in the retained source")
        if (*key, excerpt) in seen:
            raise ValueError("Duplicate passage annotation")
        seen.add((*key, excerpt))
        covered.add(key)
        matches.append({**{k: match[k] for k in fields}, "annotation_origin": "secondary_model"})
    matches.extend(match for match in original if identity(match) not in covered)
    return {"status": "available", "artifact": artifact["id"], "provenance": overlay["provenance"],
            "matches": matches, "kind": "secondary_model_annotation"}


class Dashboard:
    def __init__(self, state_dir, database=None):
        self.state = Path(state_dir).expanduser().resolve()
        self.runs = self.state / "runs"
        self.database = Path(database).expanduser().resolve() if database else self.state / "catalog.sqlite"
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._cache_lock = threading.RLock()
        self._explorer_lock = threading.Lock()
        self._explorer_jobs = {}
        self._passage_search_lock = threading.Lock()

    def cached(self, key, load):
        # Slow reads must not block unrelated dashboard requests.
        with self._cache_lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key][0]
        value = load()
        size = len(json.dumps(value, ensure_ascii=False).encode())
        with self._cache_lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key][0]
            if size <= 32 * 1024 * 1024:
                while self._cache and (self._cache_bytes + size > 32 * 1024 * 1024 or len(self._cache) >= 256):
                    _, (_, removed) = self._cache.popitem(last=False)
                    self._cache_bytes -= removed
                self._cache[key] = (value, size)
                self._cache_bytes += size
        return value

    def catalog_stamp(self):
        return (file_stamp(self.database), file_stamp(Path(str(self.database) + "-wal")))

    def has_artifact(self, identity):
        if not identity or not self.database.is_file():
            return False
        try:
            with closing(sqlite3.connect(sqlite_uri(self.database) + "?mode=ro", uri=True)) as db:
                version = db.execute("SELECT version FROM autoformalizer_meta").fetchone()
                if version is None or version[0] not in (1, 2):
                    return False
                return db.execute("SELECT 1 FROM artifacts WHERE id=?", (identity,)).fetchone() is not None
        except sqlite3.Error:
            return False

    def run(self, identity):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identity):
            raise FileNotFoundError("Unknown run")
        path = safe_path(self.runs, identity)
        if not path.is_dir():
            raise FileNotFoundError("Unknown run")
        return path

    def run_state(self, identity):
        return read_json(self.run(identity), "run.json")

    def rounds(self, directory):
        return sorted(p.name for p in directory.iterdir()
                      if re.fullmatch(r"round-\d+", p.name) and p.is_dir() and not is_link(p))

    def summary(self, directory):
        state = read_json(directory, "run.json")
        if not isinstance(state, dict) or not isinstance(state.get("status"), str):
            raise ValueError("Run status is missing or invalid")
        result = {k: state.get(k) for k in ("status", "created_at", "updated_at", "rounds", "artifact")}
        result.update(id=directory.name, worker_active=worker_active(safe_path(directory, "run.lock")))
        source_path = safe_path(directory, "sources.json")
        def source_summary():
            sources = read_json(directory, "sources.json", [])
            lead = next((s for s in sources if document_parts(s)[1].strip()), None)
            return {"source_ids": [s["id"] for s in sources],
                    "title_source_id": lead["id"] if lead else directory.name,
                    "title": library.source_title(lead["text"], lead["id"]) if lead else directory.name,
                    "request_kinds": sorted({s.get("kind", "snippet") for s in sources})}
        result.update(deepcopy(self.cached(("summary", str(directory), file_stamp(source_path)), source_summary)))
        return result

    def changes(self, identity):
        """Inspect metadata without decoding the artifact or mathematical sources."""
        directory = self.run(identity)
        state = self.summary(directory)
        stamps = []
        latest_output = None
        for name in ("run.json", "sources.json", "fine-correspondence.json", "reader-context.local.json", "explorer.sqlite"):
            try:
                stamp = file_stamp(safe_path(directory, name))
            except FileNotFoundError:
                stamp = "unavailable"
            stamps.append((name, stamp))
        for name in self.rounds(directory):
            for file in ("build.json", "correspondence.json", "axioms.json", *LOGS.values()):
                try:
                    stamp = file_stamp(safe_path(directory, name + "/" + file))
                except FileNotFoundError:
                    stamp = None
                stamps.append((name + "/" + file, stamp))
                if stamp and file in LOGS.values():
                    latest_output = max(latest_output or 0, stamp[3] / 1e9)
        code_stamps = [(name, file_stamp(safe_path(directory, "project/" + name)))
                       for name in self.project_names(directory)] if not self.has_artifact(state.get("artifact")) else []
        code_revision = hashlib.sha256(json.dumps(code_stamps).encode()).hexdigest()
        with self._explorer_lock:
            job = dict(self._explorer_jobs.get(identity, {}))
        if job.get("artifact") != state.get("artifact"):
            job = {}
        revision = hashlib.sha256(json.dumps((stamps, self.catalog_stamp(), code_revision, state["worker_active"], job)).encode()).hexdigest()
        return {"revision": revision, "code_revision": code_revision, "explorer_revision": dict(stamps)["explorer.sqlite"], "explorer_job": job, "worker_active": state["worker_active"],
                "seconds_since_output": max(0, round(time.time() - latest_output)) if latest_output else None}

    def list_runs(self):
        result = []
        if not self.runs.exists():
            return result
        for directory in sorted(self.runs.iterdir(), reverse=True):
            if not directory.is_dir() or is_link(directory) or directory.name.startswith("."):
                continue
            try:
                result.append(self.summary(directory))
            except (OSError, ValueError, KeyError, TypeError) as error:
                result.append({"id": directory.name, "status": "unavailable", "worker_active": False,
                               "source_ids": [], "error": str(error)})
        return result

    def local_article(self, edition):
        if not re.fullmatch(LOCAL_ARTICLE_ID, edition):
            raise FileNotFoundError("Unknown local article")
        doc = read_json(self.state, f"article-editions/{edition}.local.json")
        if doc is None:
            raise FileNotFoundError("Unknown local article")
        path = safe_path(self.state, doc["file"])
        if path.suffix != ".html" or not path.is_file():
            raise FileNotFoundError("Local article HTML is unavailable")
        if not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"]):
            raise ValueError("Local article requires a SHA-256 digest")
        row = {key: doc[key] for key in ("article", "title", "matched")}
        row.update(id=edition, href=f"/articles/local/{edition}", local_edition=True,
                   created_at=path.stat().st_mtime, human_review="pending")
        return row, path, doc["sha256"], doc.get("explorer")

    def local_article_html(self, path, digest):
        with path.open("rb") as stream:
            data = stream.read(MAX_EVIDENCE_BYTES + 1)
        if len(data) > MAX_EVIDENCE_BYTES or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Local article HTML differs from its registered edition")
        return data

    def local_snippets(self, path, digest):
        def outline():
            data = self.local_article_html(path, digest)
            if payload := LOCAL_ARTICLE_PAYLOAD.search(data):
                reader = json.loads(payload[1])["data"]
                return library.snippet_outline(reader["sources"], rows=reader["article"])
            return []
        return self.cached(("local-snippets", path, digest, file_stamp(path)), outline)

    def list_articles(self, *, include_snippets=False):
        rows = library.inventory(self.database, include_snippets=include_snippets)
        suffix = ".local.json"
        for entry in (self.state / "article-editions").glob(f"*{suffix}"):
            try:
                row, path, digest, _ = self.local_article(entry.name.removesuffix(suffix))
                if include_snippets:
                    row["snippets"] = self.local_snippets(path, digest)
                rows.append(row)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if not self.database.is_file():
            return sorted(rows, key=lambda row: row["created_at"], reverse=True)
        with closing(sqlite3.connect(sqlite_uri(self.database) + "?mode=ro", uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "artifacts" not in tables:
                return rows
            archived = ("WHERE NOT EXISTS (SELECT 1 FROM historical_annotations h WHERE h.artifact=a.id)"
                        if "historical_annotations" in tables else "")
            retained = {identity: (created, review, matched) for identity, created, review, matched in db.execute(f"""
                SELECT a.id, a.created_at, a.human_review,
                       (SELECT count(DISTINCT source_id) FROM matches WHERE artifact_id=a.id)
                FROM artifacts a {archived}
            """)}
        for run in self.list_runs():
            if "snippet" not in run.get("request_kinds", []) or run.get("artifact") not in retained:
                continue
            created, review, matched = retained.pop(run["artifact"])
            rows.append({"id": run["artifact"], "run_id": run["id"], "article": run["title_source_id"],
                         "title": run["title"], "created_at": run["created_at"] or created, "human_review": review,
                         "matched": matched})
            if include_snippets:
                artifact = self.artifact(run["artifact"], run_id=run["id"])
                sources = artifact["sources"] if artifact else []
                rows[-1]["snippets"] = library.snippet_outline(sources, rows=article(sources))
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def artifact(self, identity, project=False, *, run_id=None):
        key = ("artifact", identity, project, run_id, self.catalog_stamp())
        return deepcopy(self.cached(key, lambda: self._artifact(identity, project, run_id)))

    def _artifact(self, identity, project, run_id):
        if not identity or not self.database.is_file():
            return None
        return catalog.read_artifact(self.database, identity, project=project, run_id=run_id)

    def project_names(self, directory):
        root = safe_path(directory, "project")
        result = []
        for current, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if os.path.normcase(d) not in IGNORED and not d.startswith(".") and not is_link(Path(current) / d)]
            for name in files:
                if name.endswith(".lean") and not name.startswith("."):
                    path = Path(current) / name
                    if not is_link(path):
                        result.append(path.relative_to(root).as_posix())
        return sorted(result)

    def detail(self, identity):
        changes = self.changes(identity)
        directory = self.run(identity)
        result = self.summary(directory)
        state = read_json(directory, "run.json")
        result.update(directory=str(directory), sources=read_json(directory, "sources.json", []),
                      error=state.get("error"), feedback=state.get("feedback"), warnings=[])
        result["revision_scope"] = state.get("revision_scope", [])
        artifact = None
        try:
            artifact = self.artifact(result["artifact"], project=True, run_id=identity)
        except (sqlite3.Error, ValueError) as error:
            result["warnings"].append("Catalog could not be read: " + str(error))
        if result["artifact"] and artifact is None:
            result["warnings"].append("Stored artifact is unavailable in this catalog. Showing retained run evidence.")
        result["file_origin"] = "artifact" if artifact else "working_copy"
        if artifact:
            project = artifact.pop("project")
            result["files"] = sorted(k for k, v in project.items() if k.endswith(".lean") and v["encoding"] == "utf-8")
            result["sources"] = artifact["sources"]
            names = [m["declaration"] for m in artifact["correspondence"]["matches"]]
            try:
                with self.explorer_index(directory, artifact["id"]) as index:
                    result["pair_libraries"] = dict(index.execute(
                        """SELECT name, json_extract(node,'$.review_library') FROM nodes
                           WHERE name IN (SELECT value FROM json_each(?))
                           AND json_extract(node,'$.review_library') IS NOT NULL""",
                        (json.dumps(names),))) if index else {}
            except (OSError, ValueError, sqlite3.Error) as error:
                result["warnings"].append("Library review defaults unavailable: " + str(error))
            modules = artifact_modules(project, artifact["verification"])
        else:
            result["files"] = self.project_names(directory)
            modules = None
        result["article"] = article(result["sources"])
        result["presentation"] = presentation(result["sources"])
        result["reader_context"] = None
        try:
            overlay = read_json(directory, "reader-context.local.json")
            if overlay is not None:
                context = validate_context(overlay, state, result["sources"])
                preambles = [{"id": f"context:reader:{i}:preamble", "text": d["text"]}
                             for i, d in enumerate(context["documents"]) if d["role"] == "math_preamble"]
                result["presentation"] = presentation(preambles + result["sources"])
                context["bibliography"] = {}
                for doc in context["documents"]:
                    if doc["role"] == "bibliography":
                        context["bibliography"].update(bibliography(doc["text"]))
                result["reader_context"] = context
        except (OSError, ValueError, KeyError, TypeError) as error:
            result["warnings"].append("Reader context rejected: " + str(error))
        result["obligations"] = [s for s in result["sources"] if s.get("kind") in ("black_box", "bridge")]
        result["catalog"] = artifact
        result["human_review"] = artifact["human_review"] if artifact else "unavailable" if result["artifact"] else "pending"
        if result["status"] == "context_only":
            result["human_review"] = "not_applicable"
        try:
            result["fine_correspondence"] = fine_correspondence(directory, artifact)
        except (OSError, ValueError, KeyError, TypeError) as error:
            result["fine_correspondence"] = {"status": "rejected", "error": str(error)}
            result["warnings"].append("Fine passage annotation rejected; showing original mappings: " + str(error))
        result["evidence"] = []
        latest_output = None
        for name in self.rounds(directory):
            evidence = {"name": name, "logs": []}
            if state.get("revision_of"):
                try:
                    downstream = []
                    for group in read_json(directory, name + "/revision-scope.json", []):
                        parent = group["predecessor"]
                        if group["role"] == "downstream" and re.fullmatch("[a-f0-9]{64}", parent):
                            prefix = f"{name}/downstream/{parent}/"
                            downstream.append({"predecessor": parent,
                                               "correspondence": read_json(directory, prefix + "correspondence.json"),
                                               "axioms": read_json(directory, prefix + "axioms.json")})
                    evidence["downstream"] = downstream
                except (OSError, ValueError, TypeError, KeyError) as error:
                    result["warnings"].append(f"{name} downstream evidence: {error}")
            for key, file in (("build", "build.json"), ("correspondence", "correspondence.json"), ("axioms", "axioms.json")):
                try:
                    evidence[key] = read_json(directory, name + "/" + file)
                except (OSError, ValueError) as error:
                    evidence[key] = None
                    result["warnings"].append(name + "/" + file + ": " + str(error))
            for key, file in LOGS.items():
                try:
                    path = safe_path(directory, name + "/" + file)
                    if path.is_file():
                        evidence["logs"].append(key)
                        stamp = path.stat().st_mtime
                        latest_output = max(latest_output or stamp, stamp)
                except OSError:
                    pass
            result["evidence"].append(evidence)
            if not artifact and evidence.get("build") and evidence["build"].get("passed"):
                modules = evidence["build"].get("module_sources")
        if modules is None:
            try:
                config_file = safe_path(directory, "project/lakefile.toml")
                use_toml = config_file.is_file() and not safe_path(directory, "project/lakefile.lean").is_file()
                config_text = config_file.read_text(encoding="utf-8-sig") if use_toml else None
                modules = retained_modules(result["files"], config_text)
            except (OSError, ValueError) as error:
                result["warnings"].append("Could not read the working project layout: " + str(error))
                modules = retained_modules(result["files"])
        visible = set(result["files"])
        result["module_sources"] = {module: path for module, path in modules.items() if path in visible}
        result["seconds_since_output"] = max(0, round(time.time() - latest_output)) if latest_output else None
        result.update(revision=changes["revision"], code_revision=changes["code_revision"],
                      explorer_revision=changes["explorer_revision"], explorer_job=changes["explorer_job"])
        return result

    def code(self, identity, name):
        directory = self.run(identity)
        state = read_json(directory, "run.json")
        try:
            artifact = self.artifact(state.get("artifact"), project=True)
        except (sqlite3.Error, ValueError):
            artifact = None
        if artifact:
            file = artifact["project"].get(name)
            if not file and any(m["module"].replace(".", "/") + ".lean" == name
                                for m in artifact["correspondence"]["matches"]):
                manifest = artifact["project"].get("lake-manifest.json", {})
                if manifest.get("encoding") == "utf-8":
                    return self.dependency_code(directory, name, json.loads(manifest["content"]))
            if not file or not name.endswith(".lean") or file["encoding"] != "utf-8":
                raise FileNotFoundError("Unknown Lean file")
            return {"text": file["content"][:512 * 1024], "truncated": len(file["content"]) > 512 * 1024, "origin": "artifact"}
        if name not in self.project_names(directory):
            raise FileNotFoundError("Unknown Lean file")
        return dict(read_text(safe_path(directory, "project/" + name)), origin="working_copy")

    def dependency_code(self, directory, name, manifest):
        project = safe_path(directory, "project")
        packages_dir = project / manifest.get("packagesDir", ".lake/packages")
        for pkg in manifest.get("packages", []):
            package, revision = pkg.get("name"), pkg.get("rev")
            if (pkg.get("type") != "git" or not re.fullmatch(r"[\w-][\w.-]*", package or "")
                    or not re.fullmatch(r"[0-9a-f]{40}", revision or "")):
                continue
            root = packages_dir / package
            git_dir = root / ".git"
            if not root.is_relative_to(project) or root != root.resolve() or git_dir.is_symlink() or not git_dir.is_dir():
                continue
            subdir = Path(pkg.get("subDir") or ".")
            try:
                text = library.blob(root, revision, (subdir / name).as_posix()).decode()
            except ValueError:
                if name.split("/")[0].casefold() != package.casefold():
                    continue
                try:
                    paths = library.git(root, "ls-tree", "-r", "-z", "--name-only", revision, "--",
                                        subdir.as_posix()).decode().split("\0")
                    matches = [path for path in paths if path.endswith("/" + name)]
                    if len(matches) != 1:
                        continue
                    text = library.blob(root, revision, matches[0]).decode()
                except ValueError:
                    continue
            return {"text": text[:512 * 1024], "truncated": len(text) > 512 * 1024,
                    "origin": "dependency", "package": package, "revision": revision}
        raise FileNotFoundError("Pinned source for this dependency is unavailable")

    def declarations(self, identity):
        changes = self.changes(identity)
        key = ("declarations", identity, changes["code_revision"], self.catalog_stamp(),
               file_stamp(safe_path(self.run(identity), "run.json")))
        return deepcopy(self.cached(key, lambda: self._declarations(identity)))

    def _declarations(self, identity):
        """Textual candidates from the same stored project used for code previews."""
        directory = self.run(identity)
        state = read_json(directory, "run.json")
        try:
            artifact = self.artifact(state.get("artifact"), project=True)
        except (sqlite3.Error, ValueError):
            artifact = None
        if artifact:
            files = ((name, value["content"], False) for name, value in artifact["project"].items()
                     if name.endswith(".lean") and value.get("encoding") == "utf-8"
                     and len(value.get("content", "")) <= 512 * 1024)
        else:
            def working_files():
                for name in self.project_names(directory):
                    data = read_text(safe_path(directory, "project/" + name))
                    yield name, data["text"], data["truncated"]
            files = working_files()
        candidates = []
        for name, text, truncated in files:
            for item in declaration_index(text, truncated):
                candidates.append({**item, "file": name})
        return {"declarations": sorted(candidates, key=lambda item: (item["name"], item["file"], item["line"])),
                "origin": "artifact" if artifact else "working_copy"}

    def previews(self, identity, name, declarations):
        if not 0 < len(declarations) <= 32 or any(not declaration or len(declaration) > 1000 for declaration in declarations):
            raise ValueError("Request between 1 and 32 declaration names")
        code = self.code(identity, name)
        index = None
        def excerpt(source, declaration):
            checksum = hashlib.sha256(source["text"].encode()).hexdigest()
            key = ("preview", checksum, source["truncated"], declaration)
            return self.cached(key, lambda: declaration_preview(source["text"], declaration, source["truncated"]))

        previews = {}
        for declaration in declarations:
            preview = excerpt(code, declaration)
            if not preview["available"] and code["origin"] == "artifact" and not code["truncated"]:
                if index is None:
                    index = self.declarations(identity)["declarations"]
                candidates = [candidate["file"] for candidate in index if candidate["name"] == declaration]
                if len(candidates) == 1 and candidates[0] != name:
                    alternate = excerpt(self.code(identity, candidates[0]), declaration)
                    if alternate["available"]:
                        preview = {**alternate, "file": candidates[0]}
            previews[declaration] = deepcopy(preview)
        return {**{key: code[key] for key in ("origin", "package", "revision") if key in code}, "previews": previews}

    @contextmanager
    def explorer_index(self, directory, artifact):
        index = safe_path(directory, "explorer.sqlite")
        if not index.is_file():
            yield None
            return
        with closing(sqlite3.connect(sqlite_uri(index) + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("SELECT artifact FROM metadata").fetchone() != (artifact,):
                raise ValueError("This explorer index belongs to another artifact")
            yield db

    def start_explorer(self, identity, artifact):
        directory = self.run(identity)
        state = read_json(directory, "run.json")
        if not artifact or artifact != state.get("artifact") or not self.artifact(artifact):
            raise ValueError("The stored artifact has changed or is unavailable")
        config = read_json(directory, "config.local.json")
        if not config or Path(config["database"]).resolve() != self.database:
            raise ValueError("The run's catalog does not match the dashboard catalog")
        return self.start_index_job(identity, {"artifact": artifact},
                                    lambda: explorer.prepare(directory, expected_artifact=artifact))

    def index_job(self, key):
        with self._explorer_lock:
            return dict(self._explorer_jobs.get(key, {"status": "idle"}))

    def start_index_job(self, key, metadata, prepare):
        with self._explorer_lock:
            job = self._explorer_jobs.get(key, {})
            if job.get("status") == "running":
                return job
            job = {**metadata, "status": "running"}
            self._explorer_jobs[key] = job

        def work():
            try:
                outcome = {**metadata, **prepare(), "status": "complete"}
            except Exception as error:
                outcome = {**metadata, "status": "error", "error": str(error)}
            with self._explorer_lock:
                self._explorer_jobs[key] = outcome

        threading.Thread(target=work, daemon=True).start()
        return job

    def explorer_node(self, identity, name):
        directory = self.run(identity)
        artifact = read_json(directory, "run.json").get("artifact")
        if not self.has_artifact(artifact):
            raise ValueError("This run has no admitted artifact")
        with self.explorer_index(directory, artifact) as db:
            if db is None:
                return {"artifact": artifact, "indexed": False}
            row = db.execute("SELECT node FROM nodes WHERE name=?", (name,)).fetchone()
        return {"artifact": artifact, "indexed": True, "node": json.loads(row[0]) if row else None}

    def search_passage(self, identity, request):
        directory = self.run(identity)
        artifact_id = request.get("artifact")
        if not isinstance(artifact_id, str) or artifact_id != read_json(directory, "run.json").get("artifact"):
            raise ValueError("The stored artifact has changed. Refresh before searching")
        selection, source_id = request.get("selection"), request.get("source_id")
        if not isinstance(selection, str) or not 1 <= len(selection.strip()) <= 2000 or not isinstance(source_id, str):
            raise ValueError("Select between 1 and 2000 characters from the source")
        artifact = self.artifact(artifact_id, project=True)
        if not artifact:
            raise ValueError("Stored artifact is unavailable")
        source = next((s for s in artifact["sources"] if s["id"] == source_id), None)
        if not source:
            raise ValueError("Unknown source in this artifact")
        config = read_json(directory, "config.local.json")
        if not config or Path(config["database"]).resolve() != self.database:
            raise ValueError("The run catalog does not match this dashboard")
        if not self._passage_search_lock.acquire(blocking=False):
            raise ValueError("Another passage search is already running")
        try:
            with self.explorer_index(directory, artifact_id) as db:
                nodes = [json.loads(row[0]) for row in db.execute("SELECT node FROM nodes ORDER BY name")] if db else []
            mappings = [m for m in artifact["correspondence"]["matches"] if m["source_id"] == source_id]
            declarations = self.declarations(identity)["declarations"]
            choices = passage_search.candidates(selection, mappings, declarations, artifact["project"], nodes)
            result = passage_search.search(config, source["text"], selection.strip(), choices)
        finally:
            self._passage_search_lock.release()
        if read_json(directory, "run.json").get("artifact") != artifact_id:
            raise ValueError("The stored artifact changed during search")
        return {"artifact": artifact_id, "source_id": source_id, **result}

    def log(self, identity, round_name, kind):
        directory = self.run(identity)
        if round_name not in self.rounds(directory) or kind not in LOGS:
            raise FileNotFoundError("Unknown log")
        return read_text(safe_path(directory, round_name + "/" + LOGS[kind]), limit=64 * 1024, tail=True)


class Workspace:
    def __init__(self, title, prefix, config_path, settings):
        self.title = title
        self.prefix = prefix
        self.config_path = config_path
        self.retained_selection = (settings.get("library") or {}).get("retained_articles")
        state = settings.get("state_dir") or Path.home() / ".local/state/autoformalizer"
        spec = settings.get("library")
        if spec and settings.get("lake"):
            spec = {**spec, "lake": settings["lake"]}
        self.actions = DashboardActions(Dashboard(state, settings.get("database")), spec, config_path)
        self.companion = None


def import_activity(log):
    try:
        tail = log_tail(log, 4096)
    except OSError:
        return None
    # Show Lake's package and target names without publishing raw output or URLs.
    for line in reversed(tail.splitlines()):
        if match := re.match(r"info: ([A-Za-z0-9_-]+): (fetching|checking out) revision ", line):
            return f"{match[2].capitalize()} {match[1]}"
        if match := re.search(r"\[\d+/\d+\] Built ([A-Za-z0-9_.'-]+)(?: \(|$)", line):
            return f"Built {match[1]}"
    return None


def local_article_explorer(registration, workspaces):
    workspace = next((item for item in workspaces if item.title == registration["workspace"]), None)
    revision = registration["revision"]
    if not workspace or not workspace.actions.spec or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise ValueError("Local article Explorer requires a library workspace and an exact commit")
    target = json.dumps({"path": workspace.prefix + "/explorer", "revision": revision}).encode()
    script = viewer_server.static_asset("local-article-explorer.js")
    return b"<script>" + script + b"(" + target + b");</script>"


def make_server(state_dir=None, database=None, port=3401, library_spec=None, config_path=None, *, workspaces=()):
    primary = workspaces[0] if workspaces else Workspace(
        "Autoformalizer", "", config_path, {"state_dir": state_dir, "database": database, "library": library_spec}
    )
    workspaces = tuple(workspaces) or (primary,)
    retained = {workspace: retained_articles(workspace, workspaces) for workspace in workspaces}
    registry = primary.config_path
    workspace_lock = threading.Lock()
    progress_lock = threading.Lock()
    active_imports = {}

    def can_initialize(workspace):
        return workspace_registry.local_config(registry) and not (workspace.actions.spec or {}).get("read_only")

    def has_git_controls(workspace):
        spec = workspace.actions.spec or {}
        return spec.get("project") and not spec.get("read_only")

    companion_sessions = ExitStack()

    def initialize(fields, report):
        nonlocal workspaces
        if set(fields) - {"title", "project", "directory", "remote", "branch"}:
            raise ValueError("Unknown workspace field")
        with workspace_lock, ExitStack() as session:
            companion = None

            def open_companion(checkout):
                nonlocal companion
                companion = repository_workspace(checkout, session).actions

            result = workspace_registry.initialize(registry, fields.get("title"), project=fields.get("project"),
                                                   directory=fields.get("directory"), remote=fields.get("remote"),
                                                   branch=fields.get("branch"), prepare_companion=open_companion,
                                                   report=report)
            child = Path(result["config"])
            created = Workspace(result["title"], "/" + result["slug"], child, workspace_registry.read_settings(child))
            created.companion = companion
            companion_sessions.enter_context(session.pop_all())
            workspaces += (created,)
        return result

    def create_workspace(fields):
        token = fields.pop("progress_id", None)
        if token is None:
            return initialize(fields, lambda *_: None)
        if (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
                or not fields.get("remote")):
            raise ValueError("Invalid Git import progress ID")

        def report(stage, log=None):
            with progress_lock:
                active_imports[token] = (stage, log)

        with progress_lock:
            if token in active_imports:
                raise ValueError("This Git import is already running")
            active_imports[token] = ("waiting", None)
        try:
            return initialize(fields, report)
        finally:
            with progress_lock:
                del active_imports[token]

    def workspace_route(path):
        prefix, _, rest = path[1:].partition("/")
        mount = "/" + prefix
        for workspace in workspaces:
            if mount == workspace.prefix:
                return workspace, "/" + unquote(rest), mount
        return primary, unquote(path), ""

    def workspace_menu(current):
        create = can_initialize(current)
        git_controls = has_git_controls(current)
        if len(workspaces) < 2 and not (create or git_controls):
            return b""
        links = "".join(
            f'<a href="{workspace.prefix}/snippets"'
            + (' aria-current="true"' if workspace is current else "") + f'>{escape(workspace.title)}</a>'
            for workspace in workspaces
        )
        if git_controls:
            links += f'<a href="{current.prefix}/workspace-git.html">Git</a>'
        if create:
            links += f'<a href="{current.prefix}/new-workspace.html">New workspace</a>'
        return (f'<details class="workspace-menu"><summary>{escape(current.title)}</summary>'
                f'<div>{links}</div></details>').encode()
    assets = {"/activity": ("index.html", "text/html; charset=utf-8"),
              "/snippets": ("annotations.html", "text/html; charset=utf-8"),
              "/paper-reader.css": ("paper-reader.css", "text/css; charset=utf-8"),
              "/paper-reader.js": ("paper-reader.js", "text/javascript; charset=utf-8"),
              "/library": ("library.html", "text/html; charset=utf-8"),
              "/explorer": ("library.html", "text/html; charset=utf-8"),
              "/library.js": ("library.js", "text/javascript; charset=utf-8"),
              "/library-updates.js": ("library-updates.js", "text/javascript; charset=utf-8"),
              "/board.js": ("board.js", "text/javascript; charset=utf-8"),
              "/library-explorer.js": ("library-explorer.js", "text/javascript; charset=utf-8"),
              "/service.js": ("service.js", "text/javascript; charset=utf-8"),
              "/workspace-git.html": ("workspace-git.html", "text/html; charset=utf-8"),
              "/workspace-git.js": ("workspace-git.js", "text/javascript; charset=utf-8"),
              "/new-workspace.html": ("new-workspace.html", "text/html; charset=utf-8"),
              "/new-workspace.js": ("new-workspace.js", "text/javascript; charset=utf-8"),
              "/activity.js": ("activity.js", "text/javascript; charset=utf-8"),
              "/articles": ("annotations.html", "text/html; charset=utf-8"),
              "/annotations.js": ("annotations.js", "text/javascript; charset=utf-8"),
              "/mathjax-config.js": ("mathjax-config.js", "text/javascript; charset=utf-8"),
              "/explorer.js": ("explorer.js", "text/javascript; charset=utf-8"),
              "/article.js": ("article.js", "text/javascript; charset=utf-8"),
              "/vendor/tex-svg.js": ("vendor/tex-svg.js", "text/javascript; charset=utf-8"),
              "/app.js": ("app.js", "text/javascript; charset=utf-8"),
              "/style.css": ("style.css", "text/css; charset=utf-8"),
              "/favicon.svg": ("favicon.svg", "image/svg+xml")}

    class Handler(BaseHTTPRequestHandler):
        # Keep connections reusable and let browsers retain validated assets.
        protocol_version = "HTTP/1.1"
        unread_body = False

        def discard_rejected_body(self):
            # Closing with unread data can reset the socket before the client sees the error.
            deadline = time.monotonic() + 1
            try:
                remaining = min(int(self.headers.get("Content-Length", "0")), MAX_REQUEST_BYTES)
                while remaining > 0:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        return
                    self.connection.settimeout(timeout)
                    data = self.rfile.read1(remaining)
                    if not data:
                        return
                    remaining -= len(data)
            except (OSError, ValueError):
                pass

        def send(self, code, body, content_type="application/json; charset=utf-8", download=False, etag=None,
                 *, content_security_policy=None, location=None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            if code >= 400:
                # A rejected POST may still have an unread request body.
                self.close_connection = True
                self.send_header("Connection", "close")
            self.send_header("Content-Type", content_type)
            if code != 304:
                self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, no-cache" if etag else "no-store")
            if etag:
                self.send_header("ETag", etag)
            if location:
                self.send_header("Location", location)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", content_security_policy or "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            if download:
                self.send_header("Content-Disposition", 'attachment; filename="autoformalizer-artifact.json"')
            try:
                self.end_headers()
                self.wfile.write(data)
                if code >= 400 and self.unread_body:
                    self.discard_rejected_body()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # Closing/navigating a tab cancels its outstanding requests.
                self.close_connection = True

        def do_GET(self):
            port = self.server.server_port
            host = self.headers.get("Host")
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.send(403, {"error": "Use the local dashboard address"})
                return
            request = urlsplit(self.path)
            workspace, route, mount = workspace_route(request.path)
            # An isolated article has an opaque origin even on the same dashboard.
            explorer_navigation = (route == "/explorer"
                                   and self.headers.get("Sec-Fetch-Mode") == "navigate"
                                   and self.headers.get("Sec-Fetch-Dest") == "document"
                                   and self.headers.get("Sec-Fetch-User") == "?1")
            if self.headers.get("Sec-Fetch-Site") == "cross-site" and not explorer_navigation:
                self.send(403, {"error": "Cross-site requests are not supported"})
                return
            if mount and request.path == mount:
                suffix = "?" + request.query if request.query else ""
                self.send(308, b"", location=mount + "/" + suffix)
                return
            actions = workspace.actions
            companion = workspace.companion
            dashboard, library_spec = actions.dashboard, actions.spec
            archive_workspace, retained_ids = retained.get(workspace, (None, ()))
            archive = archive_workspace.actions if archive_workspace else None
            query = parse_qs(request.query)
            try:
                if route == "/" or route in assets:
                    if route == "/new-workspace.html" and not can_initialize(workspace):
                        raise FileNotFoundError("Workspace creation is unavailable")
                    if route == "/workspace-git.html" and not has_git_controls(workspace):
                        raise FileNotFoundError("Git controls are unavailable")
                    if route == "/":
                        name = "annotations.html" if library_spec else "index.html"
                        mime = "text/html; charset=utf-8"
                    else:
                        name, mime = assets[route]
                    data = (viewer_server.static_asset(name) if (viewer_server.ASSETS / name).is_file()
                            else (ASSETS / name).read_bytes())
                    if name.endswith(".html"):
                        data = data.replace(b'<nav class="service-nav">',
                                            b'<nav class="service-nav">' + workspace_menu(workspace), 1)
                        if library_spec and library_spec.get("read_only"):
                            data = data.replace(b"<body>", b'<body data-read-only="true">', 1)
                    etag = '"' + hashlib.sha256(data).hexdigest() + '"'
                    if self.headers.get("If-None-Match") == etag:
                        self.send(304, b"", mime, etag=etag)
                    else:
                        self.send(200, data, mime, etag=etag)
                    return
                if edition := re.fullmatch(rf"/articles/local/({LOCAL_ARTICLE_ID})", route):
                    _, path, digest, explorer_link = dashboard.local_article(edition[1])
                    data = dashboard.local_article_html(path, digest)
                    additions = b""
                    if LOCAL_ARTICLE_PAYLOAD.search(data):
                        css = viewer_server.static_asset("paper-reader.css")
                        layout = viewer_server.static_asset("paper-reader.js")
                        additions = (b"<style>" + css + b"</style><script>" + layout
                                     + b"preparePaperReader(document);</script>")
                    if explorer_link is not None:
                        additions += local_article_explorer(explorer_link, workspaces)
                    if additions:
                        body, closing_tag, rest = data.rpartition(b"</body>")
                        if not closing_tag:
                            raise ValueError("Local article HTML is missing its closing body tag")
                        data = body + additions + closing_tag + rest
                    self.send(200, data, "text/html; charset=utf-8", content_security_policy=LOCAL_ARTICLE_CSP)
                    return
                download = False
                if route == "/api/runs":
                    result = {"runs": dashboard.list_runs()}
                elif route == "/api/articles":
                    include_snippets = query.get("outline") == ["1"]
                    result = dashboard.list_articles(include_snippets=include_snippets)
                    if companion:
                        public_rows = companion.dashboard.list_articles(include_snippets=include_snippets)
                        public_articles = {row["article"] for row in public_rows}
                        result = [row for row in result if not (
                            row.get("local_edition") and row["article"] in public_articles
                        )] + public_rows
                    for row in result:
                        if row.get("local_edition"):
                            row["href"] = mount + row["href"]
                    if archive:
                        result += [dict(row, retained=True) for row in library.inventory(
                                   archive.database, include_snippets=include_snippets)
                                   if row["article"] in retained_ids]
                    if library_spec and library_spec.get("articles"):
                        repositories = library.article_repositories(library_spec)
                        for row in result:
                            if owner := row.get("repository"):
                                row["repository"] = library.repository_key(repositories, owner) or owner
                elif route == "/api/article-repositories":
                    result = sorted(library.article_repositories(library_spec)) if library_spec and library_spec.get("articles") else []
                elif route == "/api/annotations":
                    result = library.annotations(dashboard.database, declaration=query.get("declaration", [None])[0])
                elif route == "/api/library/index" and library_spec:
                    result = actions.index_status()
                elif route == "/api/workspace/git" and has_git_controls(workspace):
                    result = workspace_git.status(library_spec, actions.database)
                elif route == "/api/library/imports" and library_spec:
                    result = actions.imports()
                elif route == "/api/library/updates" and library_spec:
                    result = actions.updates()
                elif library_spec and (update := re.fullmatch(r"/api/library/updates/([0-9a-f]{32})", route)):
                    result = actions.update(update[1])
                elif route == "/api/library/comments":
                    result = actions.comments({key: value[0] for key, value in query.items()})
                elif route in ("/api/library", "/api/library/explorer"):
                    try:
                        result = actions.browse_library(query, explorer=route == "/api/library/explorer")
                    except ValueError:
                        if not companion:
                            raise
                        result = companion.browse_library(query, explorer=route == "/api/library/explorer")
                elif route == "/api/contributions":
                    result = actions.contributions()
                elif job := re.fullmatch(r"/api/contributions/([0-9a-f]{32})(/partial)?", route):
                    result = actions.contribution(job[1], partial=bool(job[2]), source=query.get("article", [None])[0])
                elif annotation := re.fullmatch(r"/api/annotations/([0-9a-f]{64})(/source|/presentation|/passage|/figure)?", route):
                    reader = actions
                    try:
                        document = library.annotations(dashboard.database, identity=annotation[1])
                    except ValueError:
                        reader = companion or archive
                        if not reader:
                            raise
                        try:
                            document = library.annotations(reader.database, identity=annotation[1])
                        except ValueError as error:
                            raise FileNotFoundError("Unknown annotation") from error
                        if reader is archive and document["article"]["id"] not in retained_ids:
                            raise FileNotFoundError("Unknown annotation")
                    preview_state = dashboard.state if reader is companion else reader.state
                    if annotation[2] == "/figure":
                        raw = library.article_figure(reader.spec, document["article"], query.get("source_id", [""])[0],
                                                     preview_state=preview_state)
                        self.send(200, raw, "image/svg+xml", content_security_policy=
                                  "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'")
                        return
                    result = reader.annotation(document, annotation[2], query, preview_state=preview_state)
                    if annotation[2] is None and "download" not in query and reader.spec and reader.spec.get("read_only"):
                        result = {**result, "read_only": True}
                        if reader is archive:
                            result["library_base"] = archive_workspace.prefix + "/"
                elif (tracking := re.fullmatch(r"/api/workspaces/imports/([0-9a-f]{32})", route)) and can_initialize(workspace):
                    with progress_lock:
                        status = active_imports.get(tracking[1])
                    if status is None:
                        raise FileNotFoundError("No active Git import with this ID")
                    stage, log = status
                    result = {"stage": stage, "activity": import_activity(log) if log else None}
                elif run := re.fullmatch(r"/api/runs/([^/]+)(?:/(code|log|artifact|declarations|previews|changes|explorer))?", route):
                    result = actions.run(run[1], run[2], query)
                    download = run[2] == "artifact"
                else:
                    raise FileNotFoundError("Unknown page")
                self.send(200, result, download=download)
            except FileNotFoundError as error:
                self.send(404, {"error": str(error)})
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
                message = {"/api/workspace/git": "Unable to read Git status",
                           "/api/library/imports": "Unable to read library imports"}.get(route, "Unable to read run evidence")
                self.send(422, {"error": message + ": " + str(error)})

        def log_message(self, *_):
            pass

        def do_POST(self):
            self.unread_body = True
            port = self.server.server_port
            host = self.headers.get("Host")
            if (host not in (f"127.0.0.1:{port}", f"localhost:{port}")
                    or self.headers.get("Origin") != f"http://{host}"
                    or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")):
                self.send(403, {"error": "Requests must come from the local dashboard"})
                return
            workspace, path, _ = workspace_route(urlsplit(self.path).path)
            actions = workspace.actions
            library_spec = actions.spec
            if library_spec and library_spec.get("read_only"):
                message = "This companion is read only" if library_spec.get("portable") else "This workspace is a read-only archive"
                self.send(403, {"error": message})
                return
            match = re.fullmatch(r"/api/runs/([^/]+)/(review|pair-review|component-review|prepare-explorer|search-passage)", path)
            annotation = re.fullmatch(r"/api/annotations/([0-9a-f]{64})/(review|pair-review|suggest)", path)
            job = re.fullmatch(r"/api/contributions(?:/([0-9a-f]{32})/resume)?", path)
            shared_index = path == "/api/library/index" and library_spec
            imports = path == "/api/library/imports" and library_spec
            update = path == "/api/library/updates" and library_spec
            comment = path == "/api/library/comments"
            create = path == "/api/workspaces" and can_initialize(workspace)
            git_action = path == "/api/workspace/git" and has_git_controls(workspace)
            if not any((match, annotation, job, shared_index, comment, imports, update, create, git_action)):
                self.send(404, {"error": "Unknown page"})
                return
            try:
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Expected a JSON request")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_REQUEST_BYTES:
                    raise ValueError("Invalid request size")
                self.unread_body = False
                review = json.loads(self.rfile.read(length))
                if not isinstance(review, dict):
                    raise ValueError("Expected a JSON object")
                code = 200
                if create:
                    result, code = create_workspace(review), 201
                elif git_action:
                    result = workspace_git.apply(library_spec, review)
                elif imports:
                    result = actions.save_import_order(review)
                elif update:
                    result, code = actions.start_update(review), 202
                elif comment:
                    result = actions.comments(review, save=True)
                elif shared_index:
                    result, code = actions.start_index(review), 202
                elif job:
                    result = actions.submit_contribution(review, job[1])
                    if result.get("id"):
                        code = 202
                elif annotation:
                    result = actions.review_annotation(annotation[1], annotation[2], review)
                else:
                    result = actions.review_run(match[1], match[2], review)
                    if match[2] == "prepare-explorer":
                        code = 202
                self.send(code, result)
            except FileNotFoundError as error:
                self.send(404, {"error": str(error)})
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
                if create:
                    message = "Unable to create workspace"
                elif git_action:
                    message = "Git action failed"
                elif imports:
                    message = "Unable to save library priority"
                elif update:
                    message = "Unable to start library update"
                else:
                    message = "Unable to search passage" if match and match[2] == "search-passage" else "Unable to record review"
                self.send(422, {"error": message + ": " + str(error)})

        def unsupported(self):
            self.unread_body = True
            self.send(405, {"error": "Method not supported"})

        do_PUT = do_PATCH = do_DELETE = unsupported

    class Server(ThreadingHTTPServer):
        def server_close(self):
            try:
                super().server_close()
            finally:
                companion_sessions.close()

    return Server(("127.0.0.1", port), Handler)


def repository_workspace(repository, stack, *, title=None, prefix=""):
    state = Path(stack.enter_context(portable.temporary_state()))
    edition = load_library(repository)
    name, settings = portable.store(edition, state / "catalog.sqlite")
    workspace = Workspace(title or name, prefix, None, {**settings, "state_dir": state})
    workspace.actions.reader = Reader(edition)
    return workspace


def workspace_settings(config, *, stack=None):
    path = Path(config).expanduser().resolve() if config else None
    root = workspace_registry.load_registry(path)
    entries = []
    for entry in workspace_registry.registrations(path, root):
        if entry.companion:
            if stack is None:
                raise ValueError("A repository companion needs a dashboard session")
            entries.append(repository_workspace(entry.companion, stack, title=entry.title, prefix=entry.prefix))
        else:
            entries.append(Workspace(entry.title, entry.prefix, entry.config, entry.settings))
    for entry in entries:
        spec = entry.actions.spec or {}
        if spec.get("repository_companion"):
            if stack is None:
                raise ValueError("A repository companion needs a dashboard session")
            entry.companion = repository_workspace(spec["project"], stack).actions
    return entries


def retained_articles(workspace, entries):
    selection = workspace.retained_selection
    if selection is None:
        return None, ()
    if (not isinstance(selection, dict) or not isinstance(selection.get("articles"), list)
            or not selection["articles"] or any(not isinstance(value, str) or not value.strip()
                                                for value in selection["articles"])):
        raise ValueError("Retained articles require an archive workspace and article IDs")
    source = next((entry for entry in entries if entry.title == selection.get("workspace")), None)
    spec = (source.actions.spec or {}) if source else {}
    if not spec.get("read_only") or source is workspace:
        raise ValueError("Retained articles must come from a separate read-only workspace")
    return source, frozenset(selection["articles"])


def serve(config=None, port=3401, *, repository=None):
    if repository is not None:
        return viewer_server.serve(repository, port)
    with ExitStack() as stack:
        workspaces = workspace_settings(config, stack=stack)
        server = stack.enter_context(make_server(port=port, workspaces=workspaces))
        for workspace in workspaces:
            actions = workspace.actions
            if not actions.spec or actions.spec.get("read_only"):
                continue
            recovery = {"library": actions.spec, "state_dir": actions.state, "database": actions.database}
            for recover in (library_updates.recover_publication, contributions.recover_publication):
                try:
                    recover(recovery)
                except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
                    print("Library publication recovery: " + str(error), flush=True)
        for workspace in workspaces:
            print(f"{workspace.title} dashboard: http://127.0.0.1:{server.server_port}{workspace.prefix}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Dashboard stopped.", flush=True)
