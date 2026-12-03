"""Article annotations against an immutable revision of one shared Lean checkout."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import time
import tomllib
import uuid

from formalization_viewer import articles as reader_articles
from formalization_viewer.articles import snippet_outline, source_title
from formalization_viewer.git_source import blob, git, read_article, relative_path

from . import agents, catalog, library_imports, verify
from .article_review import match_article
from .cache import pinned_dependencies
from .locking import worker_lock
from .files import GIT_COMMAND, atomic_json, digest, external_state, is_project_file, project_files, sqlite_uri
from .lean_preview import declaration_preview
from .lake_project import archived_module_paths, configured_modules, module_files


def settings(config):
    spec = config.get("library")
    if not isinstance(spec, dict) or any(not isinstance(spec.get(k), str) or not spec[k].strip()
                                         for k in ("name", "project")):
        raise ValueError("Configure library.name and library.project in your local settings")
    project = Path(spec["project"]).expanduser().resolve()
    repositories = article_repositories(spec)
    for root in (project, *repositories.values()):
        if Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
            raise ValueError("Use the root of the Git checkout: " + str(root))
    return spec["name"], project, repositories


def require_writable(spec):
    if spec and spec.get("read_only"):
        raise ValueError("This workspace is a read-only archive")


def article_repositories(spec):
    entries = spec.get("articles")
    if isinstance(entries, str) and entries.strip():
        root = Path(entries).expanduser().resolve()
        entries = {root.name: entries}
    if not isinstance(entries, dict) or not entries or any(
        not isinstance(key, str) or not key.strip() or not isinstance(path, str) or not path.strip()
        for key, path in entries.items()
    ):
        raise ValueError("Configure library.articles as a checkout path or a map of repository names to paths")
    repositories = {key: Path(path).expanduser().resolve() for key, path in entries.items()}
    if len(set(repositories.values())) != len(repositories):
        raise ValueError("Give each article checkout one repository name")
    for key, path in repositories.items():
        if path.name in repositories and path.name != key:
            raise ValueError("A repository name conflicts with another checkout's basename: " + path.name)
    return repositories


def select_repository(repositories, key=None):
    if key is None and len(repositories) == 1:
        key = next(iter(repositories))
    if key not in repositories:
        raise ValueError("Choose an article repository (" + ", ".join(sorted(repositories)) + ")")
    return key, repositories[key]


def repository_key(repositories, owner):
    if owner in repositories:
        return owner
    if owner is None and len(repositories) == 1:
        return next(iter(repositories))
    matches = [key for key, path in repositories.items() if path.name == owner]
    return matches[0] if len(matches) == 1 else None


@contextmanager
def workspace_lock(project, *, wait=False):
    common = Path(git(project, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
    with worker_lock(common / "autoformalizer-library.lock", wait=wait, busy="The shared library workspace is in use"):
        yield


def clean_revision(project):
    if git(project, "status", "--porcelain", "--untracked-files=all", "--", ".", ":(top,exclude).lake"):
        raise ValueError("The shared library has uncommitted inputs. Publish against a clean commit.")
    return git(project, "rev-parse", "HEAD").decode().strip()


def check_committed_files(project, revision, files):
    """Check the raw worktree bytes against the build receipt and Git blobs."""
    git_hash = git(project, "rev-parse", "--show-object-format").decode().strip()
    blobs = {}
    for entry in git(project, "ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        path = name.decode()
        if is_project_file(PurePosixPath(path)):
            mode, _, identity = header.decode().split()
            if mode not in ("100644", "100755"):
                raise ValueError("Expected a committed regular build input: " + path)
            blobs[path] = identity
    if blobs.keys() != files.keys():
        raise ValueError("The committed build inputs differ from the checked file list")
    for path, checksum in files.items():
        data = (project / path).read_bytes()
        blob_hash = hashlib.new(git_hash, f"blob {len(data)}\0".encode())
        blob_hash.update(data)
        if hashlib.sha256(data).hexdigest() != checksum or blob_hash.hexdigest() != blobs[path]:
            raise ValueError("The committed build input differs from the checked bytes: " + path)


def article_checkout(spec, article):
    revision = article.get("revision")
    if not (spec and spec.get("articles") and isinstance(revision, str)
            and re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", revision)):
        return None
    repositories = article_repositories(spec)
    owner = repository_key(repositories, article.get("repository"))
    return (repositories[owner], revision) if owner is not None else None


def article_bibliography(spec, article):
    return reader_articles.article_bibliography(article_checkout(spec, article), article)


def article_figures(spec, article, *, preview_state=None):
    return reader_articles.article_figures(article_checkout(spec, article), article, preview_state=preview_state)


def article_figure(spec, article, source_id, *, preview_state=None):
    return reader_articles.article_figure(article_checkout(spec, article), article, source_id, preview_state=preview_state)


def snippet_projects(repository, manifest, *, revision="HEAD", project=None, snippet=None):
    """List project relationships from a versioned manifest of snippet labels and paths."""
    repository = Path(repository).expanduser().resolve()
    if Path(git(repository, "rev-parse", "--show-toplevel").decode().strip()).resolve() != repository:
        raise ValueError("Use the root of the snippet Git checkout")
    revision = git(repository, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
    record = json.loads(blob(repository, revision, manifest))
    projects = record.get("projects") if isinstance(record, dict) else None
    if not isinstance(projects, dict):
        raise ValueError("A project manifest needs a projects object")
    if project is not None and project not in projects:
        raise ValueError("Unknown snippet project: " + project)
    if snippet is not None and not relative_path(snippet):
        raise ValueError("Choose a repository-relative snippet path")
    members = []
    checked = set()
    for name, entries in projects.items():
        if not name.strip() or not isinstance(entries, list):
            raise ValueError("Each named project needs a list of snippets")
        pairs = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip() or (
                not relative_path(entry.get("path"))
            ):
                raise ValueError("Each project snippet needs a source id and repository-relative path")
            label, path = entry["id"], entry["path"]
            if (label, path) in pairs:
                raise ValueError("Duplicate snippet membership in " + name + ": " + label)
            pairs.add((label, path))
            if path not in checked:
                blob(repository, revision, path)
                checked.add(path)
            if (project is None or project == name) and (snippet is None or snippet == path):
                members.append({"project": name, "id": label, "path": path})
    return {"revision": revision, "memberships": members}


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS statement_comments(
        id TEXT PRIMARY KEY, library TEXT NOT NULL, revision TEXT NOT NULL, module TEXT NOT NULL,
        declaration TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS comments_by_statement
        ON statement_comments(library,revision,module,declaration,created_at)""")
    db.execute("""CREATE TABLE IF NOT EXISTS article_annotations(
        id TEXT PRIMARY KEY, article TEXT NOT NULL, library TEXT NOT NULL, revision TEXT NOT NULL,
        document TEXT NOT NULL, evidence TEXT NOT NULL, created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_links(
        annotation TEXT NOT NULL, source_id TEXT NOT NULL, module TEXT NOT NULL, declaration TEXT NOT NULL,
        PRIMARY KEY(annotation,source_id,module,declaration))""")
    db.execute("CREATE INDEX IF NOT EXISTS annotation_uses ON annotation_links(declaration,annotation)")
    db.execute("CREATE TABLE IF NOT EXISTS library_heads(name TEXT PRIMARY KEY, revision TEXT NOT NULL)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS annotation_successors(previous TEXT PRIMARY KEY, successor TEXT NOT NULL)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS annotation_previous ON annotation_successors(successor)")
    db.execute("CREATE INDEX IF NOT EXISTS review_by_record ON human_reviews(artifact_id)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS annotation_review_baselines(annotation TEXT PRIMARY KEY,decision TEXT,through_row INTEGER)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS retained_annotations(
        annotation TEXT PRIMARY KEY, preamble TEXT, missing_preamble INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS retained_lean_sources(
        library TEXT NOT NULL, revision TEXT NOT NULL, module TEXT NOT NULL,
        path TEXT NOT NULL, source TEXT NOT NULL, package TEXT,
        PRIMARY KEY(library,revision,module))""")


def human_decision(db, identity):
    baseline = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_review_baselines'").fetchone():
        baseline = db.execute(
            "SELECT decision,through_row FROM annotation_review_baselines WHERE annotation=?", (identity,)
        ).fetchone()
    decision, through_row = baseline or ("pending", 0)
    latest = db.execute(
        "SELECT decision FROM human_reviews WHERE artifact_id=? AND rowid>? ORDER BY rowid DESC LIMIT 1",
        (identity, through_row),
    ).fetchone()
    return latest[0] if latest else decision


def insert_annotation(db, document, evidence, *, previous=None, created_at=None):
    catalog.validate_admission(document["article"]["sources"], document["correspondence"], document["verification"],
                               allow_context_only=True)
    return store_annotation(db, document, evidence, previous=previous, created_at=created_at)


def store_annotation(db, document, evidence, *, previous=None, created_at=None):
    article, library = document["article"], document["library"]
    identity = digest(document)
    db.execute(
        "INSERT OR IGNORE INTO article_annotations VALUES(?,?,?,?,?,?,?)",
        (
            identity,
            article["id"],
            library["name"],
            library["revision"],
            json.dumps(document, ensure_ascii=False),
            str(evidence),
            time.time() if created_at is None else created_at,
        ),
    )
    db.executemany(
        "INSERT OR IGNORE INTO annotation_links VALUES(?,?,?,?)",
        [
            (identity, m["source_id"], m["module"], m["declaration"])
            for m in document["correspondence"]["matches"]
        ],
    )
    if previous and previous != identity:
        link_successor(db, previous, identity)
    return identity


def link_successor(db, previous, identity):
    linked = db.execute("SELECT successor FROM annotation_successors WHERE previous=?", (previous,)).fetchone()
    if linked and linked[0] != identity:
        raise ValueError("This annotation already has a successor. Recheck the current version.")
    db.execute("INSERT OR IGNORE INTO annotation_successors VALUES(?,?)", (previous, identity))


def insert_successor(db, document, evidence, previous, *, reserved=()):
    """Keep earlier reviews and close duplicate active records of the replaced edition."""
    if previous is None:
        article = document["article"]
        prior_editions = []
        for row in db.execute("""SELECT a.id,a.document FROM article_annotations a
                JOIN retained_annotations r ON r.annotation=a.id
                WHERE a.article=? AND NOT EXISTS (SELECT 1 FROM annotation_successors s WHERE s.previous=a.id)
                ORDER BY a.created_at DESC,a.rowid DESC""", (article["id"],)):
            edition = json.loads(row["document"])["article"]
            if not edition.get("repository"):
                edition["repository"] = source_repository(db, row["id"]).get("source_repository")
            prior_editions.append((row["id"], edition))
        previous = annotation_predecessor(prior_editions, article)
    prior = db.execute("SELECT document FROM article_annotations WHERE id=?", (previous,)).fetchone()
    replaced = {previous} if previous else set()
    if prior:
        old = json.loads(prior[0])
        replaced.update(row["id"] for row in current_annotation_rows(db, old["library"]["name"], old["article"]["id"])
                        if row["id"] not in reserved and json.loads(row["document"])["article"] == old["article"])
        document = {**document, "revision_of": previous}
    identity = insert_annotation(db, document, evidence)
    replaced.discard(identity)
    for old_id in sorted(replaced):
        link_successor(db, old_id, identity)
    return identity, replaced


def publish(database, document, evidence):
    with catalog.database(database) as db:
        ensure_schema(db)
        return insert_annotation(db, document, evidence)


def recorded_library_revision(database, name):
    path = Path(database)
    if path.is_file():
        with closing(sqlite3.connect(sqlite_uri(path.resolve()) + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='library_heads'").fetchone():
                row = db.execute(
                    "SELECT revision FROM library_heads WHERE name=?", (name,)
                ).fetchone()
                if row:
                    return row[0]
    return None


def published_revision(database, spec):
    return recorded_library_revision(database, spec["name"]) or git(spec["project"], "rev-parse", "HEAD").decode().strip()


def revision_for_artifact(database, name, artifact):
    if not Path(database).is_file():
        return None
    with closing(sqlite3.connect(sqlite_uri(Path(database).resolve()) + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='historical_annotations'").fetchone():
            row = db.execute("""SELECT a.revision FROM historical_annotations h
                JOIN article_annotations a ON a.id=h.annotation WHERE h.artifact=? AND a.library=?""",
                (artifact, name)).fetchone()
            return row[0] if row else None
    return None


def statement_comments(database, target):
    path = Path(database).resolve()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='statement_comments'").fetchone():
            return []
        return [dict(r) for r in db.execute("""SELECT id,author,body,created_at FROM statement_comments
            WHERE library=? AND revision=? AND module=? AND declaration=? ORDER BY created_at,rowid""", target)]


def add_statement_comment(database, target, author, body, request_id):
    if not isinstance(body, str) or not 0 < len(body.strip()) <= 3000:
        raise ValueError("Enter a comment of up to 3000 characters")
    if not isinstance(author, str) or len(author.strip()) > 120:
        raise ValueError("Enter a name of up to 120 characters")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("Invalid comment request ID")
    values = (*target, author.strip() or "Local reviewer", body.strip())
    with catalog.database(database) as db:
        ensure_schema(db)
        db.execute("""INSERT INTO statement_comments VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO NOTHING""", (request_id, *values, time.time()))
        saved = db.execute("""SELECT library,revision,module,declaration,author,body
            FROM statement_comments WHERE id=?""", (request_id,)).fetchone()
        if tuple(saved) != values:
            raise ValueError("This comment request was already used for different text or a different statement")


def annotations(database, *, identity=None, declaration=None):
    path = Path(database).resolve()
    if path.is_file():
        with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='article_annotations'").fetchone():
                if identity:
                    row = db.execute(
                        "SELECT document FROM article_annotations WHERE id=?", (identity,)
                    ).fetchone()
                    if row:
                        return annotation_document(db, identity, row["document"])
                elif declaration:
                    citations = []
                    for r in db.execute(
                            """SELECT a.id,a.article,a.library,a.revision,l.source_id,l.module,m.key AS match_index,
                               json_extract(m.value,'$.source_excerpt') AS source_excerpt,
                               json_extract(s.value,'$.text') AS source_text
                        FROM article_annotations a JOIN annotation_links l ON l.annotation=a.id
                        JOIN json_each(a.document,'$.correspondence.matches') m
                          ON json_extract(m.value,'$.source_id')=l.source_id AND json_extract(m.value,'$.module')=l.module
                          AND json_extract(m.value,'$.declaration')=l.declaration
                        LEFT JOIN json_each(a.document,'$.article.sources') s ON json_extract(s.value,'$.id')=l.source_id
                        WHERE l.declaration=? ORDER BY a.created_at DESC,m.key""",
                            (declaration,),
                        ):
                        citation = dict(r)
                        text = citation.pop("source_text") or ""
                        citation["source_title"] = source_title(text, citation["source_id"])
                        citation["source_is_context"] = bool(re.search(r'^%type:\s*"context"', text, re.M))
                        citations.append(citation)
                    return citations
                else:
                    return [
                        dict(r)
                        for r in db.execute(
                            "SELECT id,article,library,revision,created_at "
                            "FROM article_annotations ORDER BY created_at DESC"
                        )
                    ]
    if identity:
        raise ValueError("Unknown annotation")
    return []


def annotation_document(db, identity, document):
    return {**json.loads(document), "id": identity, **annotation_metadata(db, identity)}


def retained_annotation(database, identity):
    path = Path(database).resolve()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retained_annotations'").fetchone():
            row = db.execute("SELECT preamble,missing_preamble FROM retained_annotations WHERE annotation=?",
                             (identity,)).fetchone()
            if row is not None:
                return {"preamble": row[0], "missing_preamble": bool(row[1])}
    return None


def retained_lean_source(database, name, revision, module):
    path = Path(database).resolve()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retained_lean_sources'").fetchone():
            row = db.execute("""SELECT path,source,package FROM retained_lean_sources
                WHERE library=? AND revision=? AND module=?""", (name, revision, module)).fetchone()
            if row is not None:
                return {key: row[key] for key in row.keys() if row[key] is not None}
    return None


def current_annotation_rows(db, name, article=None):
    active = ""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_successors'").fetchone():
        active = "AND NOT EXISTS (SELECT 1 FROM annotation_successors s WHERE s.previous=a.id)"
    return db.execute(f"""SELECT a.id,a.document FROM article_annotations a
                          WHERE a.library=? AND (? IS NULL OR a.article=?) {active}
                          ORDER BY a.created_at DESC,a.rowid DESC""", (name, article, article))


def current_annotations(database, name):
    path = Path(database).resolve()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='article_annotations'").fetchone():
            return {}
        return {row["id"]: annotation_document(db, row["id"], row["document"])
                for row in current_annotation_rows(db, name)}


def annotation_predecessor(articles, article, repositories=None):
    """Keep an article's revision lineage when its manifest changes the passage list."""
    owner = article.get("repository")
    candidates = [(identity, old) for identity, old in articles
                  if old["id"] == article["id"] and (
                      (old.get("repository") is not None and repositories is not None
                       and repository_key(repositories, old["repository"]) == owner)
                      or old.get("repository") == owner
                  )]
    source_ids = [source["id"] for source in article["sources"]]
    same_selection = [(identity, old) for identity, old in candidates
                      if [source["id"] for source in old["sources"]] == source_ids]
    manifest = article.get("manifest")
    same_manifest = [(identity, old) for identity, old in candidates
                     if manifest and old.get("manifest") == manifest]
    exact = next((identity for identity, old in same_selection if old == article), None)
    return exact or next((identity for identity, _ in same_manifest + same_selection), None)


def external_evidence(spec, revision, matches, files, *, local=None):
    """Keep cited dependency sources readable after the active Lake cache changes."""
    from .library_index import external_source

    if local is None:
        local = committed_modules(Path(spec["project"]), revision, files) or archived_module_paths(files)
    evidence = {}
    for module in sorted({m["module"] for m in matches} - local.keys()):
        package, path, source, _ = external_source(spec, revision, module)
        evidence[module] = {"package": package, "path": path, "source": source}
    return evidence


def committed_modules(project, revision, files):
    if "lakefile.toml" in files:
        try:
            spec = tomllib.loads(blob(project, revision, "lakefile.toml").decode())
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            return None
        return module_files(spec, files)
    return None


def committed_module_paths(project, revision, module, *, indexed=None):
    if indexed is not None:
        return [indexed[module]] if module in indexed else []
    files = git(project, "ls-tree", "-rz", "--name-only", revision).decode().split("\0")
    configured = committed_modules(project, revision, files) or {}
    if module in configured:
        return [configured[module]]
    return archived_module_paths(files).get(module, [])


def declaration_source(spec, document, module, declaration, *, state=None, database=None):
    """Read the committed module even if the working checkout has since advanced."""
    if not any(
        m["module"] == module and m["declaration"] == declaration
        for m in document["correspondence"]["matches"]
    ):
        raise ValueError("Choose a declaration in this annotation")
    name, revision = document["library"]["name"], document["library"]["revision"]
    retained = (retained_lean_source(database, name, revision, module)
                if database is not None and retained_annotation(database, document["id"]) is not None
                else None)
    if not retained and (not spec or spec.get("name") != name):
        raise ValueError("The annotation's library checkout is unavailable")
    retained = retained or document.get("dependency_sources", {}).get(module)
    if retained:
        return {
            **retained,
            "revision": revision,
            "preview": declaration_preview(retained["source"], declaration),
        }
    project = Path(spec["project"])
    from .library_index import external_source, indexed_modules

    indexed = indexed_modules(state, spec["name"], revision) if state is not None else None
    files = committed_module_paths(project, revision, module, indexed=indexed)
    if not files:
        _, path, source, _ = external_source(spec, revision, module)
        return {
            "path": path,
            "revision": revision,
            "source": source,
            "preview": declaration_preview(source, declaration),
        }
    if len(files) != 1:
        raise ValueError("This declaration has no unique source module in the library repository")
    source = blob(project, revision, files[0]).decode()
    return {
        "path": files[0],
        "revision": revision,
        "source": source,
        "preview": declaration_preview(source, declaration),
    }


def annotate(config, manifest, selection=None, targets=(), agent=agents.run_agent, *, repository=None):
    from .library_updates import active_lake

    require_writable(config.get("library"))
    name, project, repositories = settings(config)
    key, checkout = select_repository(repositories, repository)
    article = read_article(checkout, manifest, selection, repository_key=key)
    import_priority = library_imports.preference(config)
    with workspace_lock(project):
        config = active_lake(config, project)
        revision = clean_revision(project)
        if revision != published_revision(config["database"],config["library"]):
            raise ValueError("Recover the pending library publication before annotating this checkout")
        pinned_dependencies(project)
        tracked = set(git(project, "ls-files", "-z").decode().split("\0"))
        initial_files = project_files(project)
        if initial_files.keys() - tracked:
            raise ValueError("The project includes unversioned build inputs")
        check_committed_files(project, revision, initial_files)
        evidence = external_state(config["state_dir"]) / "annotations" / uuid.uuid4().hex
        evidence.mkdir(parents=True)
        sources = article["sources"]
        atomic_json(evidence / "article.json", article)
        atomic_json(evidence / "sources.json", sources)
        def status(stage, **details):
            state = dict(status=stage, article=article["id"], library_revision=revision, evidence=str(evidence), **details)
            atomic_json(evidence / "status.json", state)
            print(json.dumps(state, ensure_ascii=False), flush=True)
            return state
        try:
            status("building")
            build = verify.build(config, project, evidence, targets=targets)
            if not build["passed"]:
                return status("build_failed")
            if build["files"] != initial_files or clean_revision(project) != revision:
                raise ValueError("Building changed the committed inputs. Commit the prepared library before annotating.")
            owned = configured_modules(config, project, initial_files)
            reuse_catalog = evidence / "reuse-catalog.json"
            library_imports.write_reuse_catalog(config, reuse_catalog, initial_files)
            guidance = library_imports.reuse_guidance(config, project, import_priority, reuse_catalog)
            status("matching")
            report, document = match_article(
                config, project, evidence, article, build, evidence / "build.json",
                "Locate precise declarations in the existing library. Return revise if more Lean mathematics is needed.",
                agent, guidance, before_audit=lambda: status("checking_axioms"), local=owned,
            )
            if document is None:
                return status("audit_failed" if "audit" in report else report["verdict"], summary=report["summary"])
            if clean_revision(project) != revision or project_files(project) != build["files"]:
                raise ValueError("The library changed during independent verification")
            pinned_dependencies(project)
            if json.loads((evidence / "sources.json").read_bytes()) != sources:
                raise ValueError("The source changed during independent verification")
            document["library"] = {"name": name, "revision": revision}
            dependencies = external_evidence({**config["library"], "lake": config["lake"]},
                                             revision, report["matches"], build["files"], local=owned)
            if dependencies:
                document["dependency_sources"] = dependencies
            with catalog.database(config["database"]) as db:
                ensure_schema(db)
                previous = annotation_predecessor(((r["id"], json.loads(r["document"])["article"])
                                                  for r in current_annotation_rows(db, name, article["id"])), article, repositories)
                identity, replaced = insert_successor(db, document, evidence, previous)
                for record, destination in archive_targets(db, repositories, replaced | {identity}).items():
                    archive_catalog_entry(db, destination, record)
            return status("published", annotation=identity)
        except (Exception, KeyboardInterrupt) as error:
            status("interrupted" if isinstance(error, KeyboardInterrupt) else "error", detail=str(error))
            raise


def snippet_targets(database, document, rows, spec=None):
    """Resolve references outside the displayed article to pinned, published passages."""
    labels = set(reader_articles.snippet_labels(rows))
    article = document["article"]
    labels.difference_update(source["id"] for source in article["sources"])
    if not labels:
        return {}
    repositories = article_repositories(spec) if spec and spec.get("articles") else {}
    source_owner = article.get("repository") or document.get("source_repository")
    with closing(sqlite3.connect(sqlite_uri(Path(database).resolve()) + "?mode=ro", uri=True)) as db:
        # Prefer the reader's source edition, then a dedicated article over an inclusion.
        candidates = db.execute("""
            SELECT json_extract(s.value,'$.id') AS label, a.id, json_extract(a.document,'$.article.repository')
            FROM article_annotations a, json_each(a.document,'$.article.sources') s
            WHERE a.library=? AND json_extract(s.value,'$.id') IN (SELECT value FROM json_each(?))
            ORDER BY (json_extract(a.document,'$.article.revision')=?) DESC,
                     (a.article=json_extract(s.value,'$.id')) DESC, a.created_at DESC, a.id
            """, (document["library"]["name"], json.dumps(sorted(labels)), article["revision"]))
        targets = {}
        for label, identity, owner in candidates:
            owner = owner or source_repository(db, identity).get("source_repository")
            if owner != source_owner and (not repositories or repository_key(repositories, owner) is None
                                         or repository_key(repositories, owner) != repository_key(repositories, source_owner)):
                continue
            targets.setdefault(label, identity)
        return targets


def inventory(database, *, current_only=False, include_snippets=False):
    """List article editions without serializing legacy project snapshots."""
    path = Path(database).resolve()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='article_annotations'").fetchone():
            return []
        old = (
            {r[0] for r in db.execute("SELECT previous FROM annotation_successors")}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_successors'").fetchone()
            else set()
        )
        assessments = {}
        retained = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retained_annotations'").fetchone():
            retained = {r[0] for r in db.execute("SELECT annotation FROM retained_annotations")}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_assessments'").fetchone():
            assessments = {
                r[0]: json.loads(r[1])
                for r in db.execute("SELECT annotation,report FROM annotation_assessments ORDER BY rowid")
            }
        rows = []
        for r in db.execute("SELECT id,library,article,revision,document,created_at FROM article_annotations ORDER BY created_at DESC"):
            if current_only and r["id"] in old:
                continue
            doc = json.loads(r["document"])
            art, report = doc["article"], doc["correspondence"]
            root = next((s for s in art["sources"] if s["id"] == art["id"]), art["sources"][0])
            sections = []
            for source in art["sources"]:
                if source["id"] != root["id"] and (
                    source["id"].startswith(("sec:", "subsec:"))
                    or re.search(r"^%type:\s*\"article\"", source["text"], re.M)
                ):
                    sections.append({"id": source["id"], "title": source_title(source["text"], source["id"])})
            rows.append(
                {k: r[k] for k in ("id", "article", "library", "revision", "created_at")}
                | ({"retained": True} if r["id"] in retained else {})
                | {
                    "title": art.get("title") or source_title(root["text"], art["id"]),
                    "sections": len(art["sources"]),
                    "section_links": sections,
                    "matched": len({m["source_id"] for m in report["matches"]}),
                    "context": len(report.get("context_only", [])),
                    "open": len(assessments.get(r["id"], report).get("unmatched", [])),
                    "verdict": assessments.get(r["id"], report)["verdict"],
                    "human_review": human_decision(db, r["id"]),
                    "source_revision": art["revision"],
                    "repository": art.get("repository") or source_repository(db, r["id"]).get("source_repository"),
                    "superseded": r["id"] in old,
                    "historical": bool(doc.get("legacy")),
                    "kind": root.get("kind", "snippet"),
                }
            )
            if include_snippets:
                rows[-1]["snippets"] = snippet_outline(art["sources"])
        return rows


def archive_annotation(repo, document, *, metadata=None):
    """Attach a portable export to its exact source edition without editing the paper."""
    identity = digest(document)
    ref = "refs/autoformalizer/annotations/" + identity
    existing = subprocess.run(
        [*GIT_COMMAND, "-C", str(repo), "rev-parse", "--verify", "--quiet", ref], capture_output=True
    )
    parent = document["article"]["revision"]
    require_source_commit(repo, parent)
    export = {
        **document,
        "id": identity,
        "human_review": "pending",
        "human_reviews": [],
        "pair_reviews": [],
        **(metadata or {}),
    }
    raw = (json.dumps(export, indent=2, ensure_ascii=False) + "\n").encode()
    if existing.returncode == 0:
        parent = existing.stdout.decode().strip()
        if blob(repo, parent, "annotations/by-id/" + identity + ".json") == raw:
            return ref
    stamp = git(repo, "show", "-s", "--format=%ct", parent).decode().strip()
    header = (
        f"commit {ref}\ncommitter Autoformalizer <autoformalizer@localhost> {stamp} +0000\n"
        f"data 18\nArticle annotation\nfrom {parent}\nM 100644 inline annotations/by-id/{identity}.json\ndata {len(raw)}\n"
    )
    proc = subprocess.run(
        [*GIT_COMMAND, "-C", str(repo), "fast-import", "--quiet", "--done"],
        input=header.encode() + raw + b"\n\ndone\n",
        capture_output=True,
    )
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace"))
    return ref


def archived_dependency_sources(db, identity):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='archived_dependency_sources'").fetchone():
        row = db.execute(
            "SELECT sources FROM archived_dependency_sources WHERE annotation=?", (identity,)
        ).fetchone()
        if row:
            return {"dependency_sources": json.loads(row[0])}
    return {}


def source_repository(db, identity):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_repositories'").fetchone():
        row = db.execute(
            "SELECT name FROM annotation_repositories WHERE annotation=?", (identity,)
        ).fetchone()
        if row:
            return {"source_repository": row[0]}
    return {}


def require_source_commit(repo, revision):
    try:
        actual = git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
    except ValueError as error:
        raise ValueError("Missing source edition " + revision + " in article checkout " + repo.name) from error
    if actual != revision:
        raise ValueError("An annotation must pin the full source commit in " + repo.name)


def archive_targets(db, repositories, identities):
    """Resolve and check every destination before updating a library or writing refs."""
    destinations = {}
    checked = set()
    for identity in sorted(set(identities)):
        row = db.execute("SELECT document FROM article_annotations WHERE id=?", (identity,)).fetchone()
        article = json.loads(row[0])["article"]
        owner = article.get("repository") or source_repository(db, identity).get("source_repository")
        key = repository_key(repositories, owner)
        if key is None:
            raise ValueError("Register the owning article repository for " + article["id"] +
                             (" (" + owner + ")" if owner else ""))
        repo = repositories[key]
        revision = article["revision"]
        if (repo, revision) not in checked:
            require_source_commit(repo, revision)
            checked.add((repo, revision))
        destinations[identity] = repo
    return destinations


def archive_catalog_entry(db, repo, identity):
    record = db.execute("SELECT document FROM article_annotations WHERE id=?", (identity,)).fetchone()
    return archive_annotation(repo,json.loads(record[0]),metadata=annotation_metadata(db,identity))


def annotation_metadata(db, identity):
    reviews = [
        dict(r)
        for r in db.execute(
            "SELECT decision,reviewer,note,created_at FROM human_reviews "
            "WHERE artifact_id=? ORDER BY rowid",
            (identity,),
        )
    ]
    history = []
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='annotation_successors'"
    ).fetchone():
        history = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM annotation_successors WHERE previous=? OR successor=?",
                (identity, identity),
            )
        ]
    assessments = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_assessments'").fetchone():
        assessments = [
            {"revision": a[0], "report": json.loads(a[1]), "provenance": json.loads(a[2])}
            for a in db.execute(
                "SELECT revision,report,provenance FROM annotation_assessments WHERE annotation=? ORDER BY rowid",
                (identity,),
            )
        ]
    return {
        **archived_dependency_sources(db, identity),
        **source_repository(db, identity),
        "assessments": assessments,
        "human_reviews": reviews,
        "pair_reviews": catalog.pair_reviews(db, identity),
        "component_reviews": catalog.component_reviews(db, identity),
        "history": history,
        "human_review": human_decision(db, identity),
    }
