from contextlib import closing, contextmanager
import base64
import json
from pathlib import Path
import sqlite3
import time

from .files import digest, external_state, project_files, sqlite_uri
from .verify import bridge_endpoints, validate_matches


# The v1 table kept the first explanation when multiple passages mapped the
# same source to the same declaration. The full report retains every passage.
_MATCH_ROWS = """
    WITH entries AS (
        SELECT a.id AS artifact_id, m.key AS position,
               CAST(json_extract(m.value, '$.source_id') AS TEXT) AS source_id,
               CAST(json_extract(m.value, '$.module') AS TEXT) AS module,
               CAST(json_extract(m.value, '$.declaration') AS TEXT) AS declaration,
               CAST(json_extract(m.value, '$.explanation') AS TEXT) AS explanation
        FROM artifacts AS a CROSS JOIN json_each(a.correspondence, '$.matches') AS m
    ), ranked AS (
        SELECT entries.*, row_number() OVER (
            PARTITION BY artifact_id, source_id, module, declaration ORDER BY position
        ) AS occurrence
        FROM entries
    )
    SELECT artifact_id, source_id, module, declaration, explanation
    FROM ranked WHERE occurrence = 1
"""


def _create_matches_view(db):
    db.execute("CREATE VIEW matches AS " + _MATCH_ROWS)
    # SQLite defers resolving a view's functions until its first query.
    db.execute("SELECT * FROM matches LIMIT 0")


def _migrate_v1(db):
    legacy_only = db.execute(
        "SELECT * FROM matches EXCEPT SELECT * FROM (" + _MATCH_ROWS + ") LIMIT 1"
    ).fetchone()
    if legacy_only is not None:
        raise ValueError("Cannot migrate catalog because the stored report does not reproduce the legacy match "
                         f"for artifact {legacy_only['artifact_id']}, source {legacy_only['source_id']}, "
                         f"module {legacy_only['module']}, declaration {legacy_only['declaration']}")
    db.execute("DROP TABLE matches")
    _create_matches_view(db)
    db.execute("UPDATE autoformalizer_meta SET version = 2")


@contextmanager
def database(path, *, mode="rwc"):
    path = Path(path).expanduser().resolve() if mode == "ro" else external_state(path)
    if mode == "rwc":
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        raise FileNotFoundError(f"Catalog does not exist: {path}")
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=" + mode, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
        tables = {x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "autoformalizer_meta" not in tables:
            raise ValueError("This is another application's database; choose a separate autoformalizer catalog")
        if "autoformalizer_meta" in tables:
            version = db.execute("SELECT version FROM autoformalizer_meta").fetchone()
            if version is None or version[0] not in (1, 2):
                raise ValueError("Unsupported autoformalizer catalog version")
            if version[0] == 1 and mode != "ro":
                _migrate_v1(db)
        elif mode == "rwc":
            db.execute("CREATE TABLE autoformalizer_meta(version INTEGER NOT NULL)")
            db.execute("INSERT INTO autoformalizer_meta VALUES(2)")
            db.execute("""CREATE TABLE artifacts(
                    id TEXT PRIMARY KEY, created_at REAL NOT NULL, run_id TEXT NOT NULL,
                    sources TEXT NOT NULL, project TEXT NOT NULL,
                    correspondence TEXT NOT NULL, verification TEXT NOT NULL,
                    provenance TEXT NOT NULL, human_review TEXT NOT NULL DEFAULT 'pending')""")
            db.execute("""CREATE TABLE human_reviews(
                    artifact_id TEXT NOT NULL, created_at REAL NOT NULL,
                    decision TEXT NOT NULL, reviewer TEXT NOT NULL, note TEXT NOT NULL)""")
            _create_matches_view(db)
        else:
            raise ValueError("Missing autoformalizer catalog schema")
        yield db


def admit(path, *, run_id, project, sources, correspondence, verification, provenance):
    validate_admission(sources, correspondence, verification)
    project_json = snapshot(project, verification["build"]["files"])
    with database(path) as db:
        return _insert_artifact(db, run_id, sources, correspondence, verification, provenance,
                                project_json)


def snapshot(project, expected):
    if project_files(project) != expected:
        raise ValueError("The reviewed project changed before admission")
    files = {}
    for name, checksum in expected.items():
        data = (Path(project) / name).read_bytes()
        try:
            content, encoding = data.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            content, encoding = base64.b64encode(data).decode("ascii"), "base64"
        files[name] = {"sha256": checksum, "encoding": encoding, "content": content}
    if project_files(project) != expected:
        raise ValueError("Project changed while collecting the database artifact")
    return json.dumps(files, ensure_ascii=False)


def validate_admission(sources, correspondence, verification, *, allow_context_only=False):
    validate_matches(correspondence, sources)
    covered = correspondence["matches"] or (allow_context_only and correspondence.get("context_only"))
    if (correspondence["verdict"] != "match" or not covered
            or not verification["build"]["passed"] or not verification["axioms"]["passed"]):
        raise ValueError("Admission requires both exact correspondence and successful Lean/axiom checks")
    declaration_names = {m["declaration"] for m in correspondence["matches"]}
    if set(verification["axioms"]["axioms"]) != declaration_names:
        raise ValueError("Axiom evidence does not cover the matched declarations")
    endpoints = bridge_endpoints(sources)
    if endpoints and verification["axioms"].get("checked_bridge_endpoints") != endpoints:
        raise ValueError("Bridge admission requires Lean checks of both definition endpoints")


def _insert_artifact(db, run_id, sources, correspondence, verification, provenance, project_json, predecessor=None):
    identity_data = {"sources": sources, "project": verification["build"]["files"], "matches": correspondence["matches"]}
    if correspondence.get("context_only"):
        identity_data["context_only"] = correspondence["context_only"]
    if predecessor is not None:
        identity_data["revision_of"] = predecessor
    identity = digest(identity_data)
    now = time.time()
    evidence = tuple(json.dumps(value, ensure_ascii=False) for value in (correspondence, verification, provenance))
    inserted = db.execute("INSERT OR IGNORE INTO artifacts(id,created_at,run_id,sources,project,correspondence,verification,provenance) VALUES(?,?,?,?,?,?,?,?)",
                          (identity, now, run_id, json.dumps(sources, ensure_ascii=False), project_json, *evidence))
    if not inserted.rowcount and db.execute("SELECT run_id FROM artifacts WHERE id=?", (identity,)).fetchone()[0] != run_id:
        db.execute("""CREATE TABLE IF NOT EXISTS artifact_verifications(
            artifact_id TEXT NOT NULL, run_id TEXT NOT NULL, created_at REAL NOT NULL,
            correspondence TEXT NOT NULL, verification TEXT NOT NULL, provenance TEXT NOT NULL,
            PRIMARY KEY (artifact_id,run_id))""")
        db.execute("INSERT OR IGNORE INTO artifact_verifications VALUES(?,?,?,?,?,?)",
                   (identity, run_id, now, *evidence))
    return identity


def has_revisions(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifact_revisions'").fetchone() is not None


def revision_links(db, artifact):
    if not has_revisions(db):
        return []
    return [dict(row) for row in db.execute("""
        SELECT predecessor,successor,revision_run,p.run_id AS previous_run,s.run_id AS successor_run
        FROM artifact_revisions r JOIN artifacts p ON p.id=r.predecessor JOIN artifacts s ON s.id=r.successor
        WHERE predecessor=? OR successor=?""", (artifact, artifact))]


def admit_revision(path, revision_run, project, build, entries):
    project_json = snapshot(project, build["files"])
    with database(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS artifact_revisions(
            predecessor TEXT PRIMARY KEY, successor TEXT UNIQUE NOT NULL, revision_run TEXT NOT NULL)""")
        for entry in entries:
            parent = entry["predecessor"]
            row = db.execute("SELECT sources FROM artifacts WHERE id=?", (parent,)).fetchone()
            if row is None or json.loads(row["sources"]) != entry["sources"]:
                raise ValueError("Revision sources differ from their catalog predecessor: " + parent)
            if db.execute("SELECT 1 FROM artifact_revisions WHERE predecessor=?", (parent,)).fetchone():
                raise ValueError("Artifact already has a successor. Start from the current version: " + parent)
            verification = {"build": build, "axioms": entry["axioms"]}
            validate_admission(entry["sources"], entry["report"], verification)
            identity = _insert_artifact(db, entry["run_id"], entry["sources"], entry["report"], verification,
                                        entry["provenance"], project_json, predecessor=parent)
            db.execute("INSERT INTO artifact_revisions VALUES(?,?,?)", (parent, identity, revision_run))


def artifact_record(db, artifact, *, project=True, run_id=None, require_run=False):
    columns = "id,created_at,run_id,sources,correspondence,verification,provenance,human_review"
    if project:
        columns += ",project"
    row = db.execute(f"SELECT {columns} FROM artifacts WHERE id=?", (artifact,)).fetchone()
    if row is None:
        return None
    value = dict(row)
    runs = [{"run_id": row["run_id"], "created_at": row["created_at"]}]
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='artifact_verifications'").fetchone():
        runs.extend(dict(r) for r in db.execute("""SELECT run_id,created_at FROM artifact_verifications
                       WHERE artifact_id=? ORDER BY rowid""", (artifact,)))
    selected = run_id or runs[-1]["run_id"]
    if selected != row["run_id"]:
        if any(r["run_id"] == selected for r in runs):
            value.update(db.execute("""SELECT run_id,created_at,correspondence,verification,provenance
                           FROM artifact_verifications WHERE artifact_id=? AND run_id=?""", (artifact, selected)).fetchone())
        elif require_run:
            raise ValueError("No verification evidence for this artifact and run")
    for key in ("sources", "project", "correspondence", "verification", "provenance"):
        if key in value:
            value[key] = json.loads(value[key])
    value["verification_runs"] = runs
    value["revision_links"] = revision_links(db, artifact)
    value["pair_reviews"] = pair_reviews(db, artifact)
    value["component_reviews"] = component_reviews(db, artifact)
    value["format"] = "autoformalizer.artifact.v1"
    value["human_reviews"] = [dict(x) for x in db.execute("SELECT * FROM human_reviews WHERE artifact_id=? ORDER BY created_at", (artifact,))]
    return value


def read_artifact(path, artifact, *, project=True, run_id=None, require_run=False):
    with database(path, mode="ro") as db:
        return artifact_record(db, artifact, project=project, run_id=run_id, require_run=require_run)


def export(path, artifact, *, run_id=None):
    value = read_artifact(path, artifact, run_id=run_id, require_run=True)
    if value is None:
        raise ValueError("Unknown artifact")
    return value


def human_review(path, artifact):
    try:
        with database(path, mode="ro") as db:
            row = db.execute("SELECT human_review FROM artifacts WHERE id=?", (artifact,)).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        return "unavailable"
    return row[0] if row else "unavailable"


def record_human_review(path, artifact, decision, reviewer, note):
    if decision not in ("approve", "request_changes") or not reviewer.strip() or not note.strip():
        raise ValueError("A human decision, reviewer and note are required")
    with database(path, mode="rw") as db:
        old = db.execute("SELECT 1 FROM artifacts WHERE id=?", (artifact,)).fetchone()
        if not old and not (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='article_annotations'").fetchone()
                            and db.execute("SELECT 1 FROM article_annotations WHERE id=?", (artifact,)).fetchone()):
            raise ValueError("Unknown artifact")
        db.execute("INSERT INTO human_reviews VALUES(?,?,?,?,?)", (artifact, time.time(), decision, reviewer, note))
        db.execute("UPDATE artifacts SET human_review=? WHERE id=?", (decision, artifact))


def pair_reviews(db, artifact):
    # Older catalogs remain readable without a schema write on a dashboard GET.
    reviews = []
    for table, extra in (("pair_reviews", ""), ("passage_reviews", ",match_index")):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            reviews.extend(
                dict(row)
                for row in db.execute(
                    f"SELECT source_id,module,declaration,decision,reviewer,note,created_at{extra} FROM {table} WHERE artifact_id=? ORDER BY rowid",
                    (artifact,),
                )
            )
    return sorted(reviews, key=lambda r: r["created_at"])


def record_pair_review(
    path, artifact, source_id, module, declaration, decision, reviewer, note, *, match_index=None
):
    if decision not in ("approve", "request_changes", "pending") or not reviewer.strip():
        raise ValueError("Choose a decision and enter a reviewer name")
    if decision == "request_changes" and not note.strip():
        raise ValueError("Describe the change needed")
    with database(path, mode="rw") as db:
        pair = (artifact, source_id, module, declaration)
        if match_index is not None:
            if type(match_index) is not int or match_index < 0:
                raise ValueError("Invalid passage match")
            row = db.execute("SELECT document FROM article_annotations WHERE id=?", (artifact,)).fetchone()
            matches = json.loads(row[0])["correspondence"]["matches"] if row else []
            if (
                match_index >= len(matches)
                or tuple(matches[match_index][k] for k in ("source_id", "module", "declaration")) != pair[1:]
            ):
                raise ValueError("The selected passage does not match the declaration")
            db.execute("""CREATE TABLE IF NOT EXISTS passage_reviews(artifact_id TEXT,source_id TEXT,module TEXT,declaration TEXT,
                decision TEXT,reviewer TEXT,note TEXT,created_at REAL,match_index INTEGER)""")
            db.execute(
                "INSERT INTO passage_reviews VALUES(?,?,?,?,?,?,?,?,?)",
                (*pair, decision, reviewer.strip(), note.strip(), time.time(), match_index),
            )
            return
        known = db.execute(
            "SELECT 1 FROM matches WHERE artifact_id=? AND source_id=? AND module=? AND declaration=?", pair
        ).fetchone()
        if not known and db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_links'").fetchone():
            known = db.execute(
                "SELECT 1 FROM annotation_links WHERE annotation=? AND source_id=? AND module=? AND declaration=?",
                pair,
            ).fetchone()
        if not known:
            raise ValueError("This source and declaration do not form a matched pair in this artifact")
        db.execute("""CREATE TABLE IF NOT EXISTS pair_reviews(
            artifact_id TEXT NOT NULL, source_id TEXT NOT NULL, module TEXT NOT NULL, declaration TEXT NOT NULL,
            decision TEXT NOT NULL, reviewer TEXT NOT NULL, note TEXT NOT NULL, created_at REAL NOT NULL)""")
        db.execute(
            "INSERT INTO pair_reviews VALUES(?,?,?,?,?,?,?,?)",
            (artifact, source_id, module, declaration, decision, reviewer.strip(), note.strip(), time.time()),
        )


def component_reviews(db, artifact):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='component_reviews'"
    ).fetchone():
        return []
    return [
        dict(row)
        for row in db.execute(
            "SELECT module,declaration,decision,reviewer,created_at FROM component_reviews "
            "WHERE artifact_id=? ORDER BY rowid",
            (artifact,),
        )
    ]


def record_component_review(path, artifact, module, declaration, decision, reviewer):
    if decision not in ("approve", "pending") or not reviewer.strip():
        raise ValueError("Invalid component review")
    with database(path, mode="rw") as db:
        if not db.execute("SELECT 1 FROM artifacts WHERE id=?", (artifact,)).fetchone():
            raise ValueError("Unknown artifact")
        db.execute("""CREATE TABLE IF NOT EXISTS component_reviews(
            artifact_id TEXT NOT NULL, module TEXT NOT NULL, declaration TEXT NOT NULL,
            decision TEXT NOT NULL, reviewer TEXT NOT NULL, created_at REAL NOT NULL)""")
        db.execute("INSERT INTO component_reviews VALUES(?,?,?,?,?,?)",
                   (artifact, module, declaration, decision, reviewer.strip(), time.time()))
