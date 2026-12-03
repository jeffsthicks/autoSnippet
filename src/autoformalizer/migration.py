"""Import prior admissions without changing a source checkout or its historical judgments."""

import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess

from . import catalog, library
from .files import GIT_COMMAND, digest


def archive(repo, identity, files, timestamp):
    """Create an immutable Git snapshot under a separate ref. No checkout or shared index writes."""
    ref = "refs/autoformalizer/archive/" + identity
    found = subprocess.run(
        [*GIT_COMMAND, "-C", str(repo), "rev-parse", "--verify", "--quiet", ref], capture_output=True
    )
    if found.returncode == 0:
        return found.stdout.decode().strip()

    def data(value):
        return b"data " + str(len(value)).encode() + b"\n" + value + b"\n"

    payload = [
        f"commit {ref}\ncommitter Autoformalizer <autoformalizer@localhost> {int(timestamp)} +0000\n".encode(),
        data(("Preserve historical evidence " + identity).encode()),
    ]
    for filename, raw in sorted(files.items()):
        path = PurePosixPath(filename)
        if (
            path.is_absolute()
            or any(p in ("..", ".git") for p in path.parts)
            or any(ord(c) < 32 for c in filename)
        ):
            raise ValueError("Unsafe historical path")
        payload.extend(
            [b"M 100644 inline " + json.dumps(filename, ensure_ascii=False).encode() + b"\n", data(raw)]
        )
    proc = subprocess.run(
        [*GIT_COMMAND, "-C", str(repo), "fast-import", "--quiet", "--done"],
        input=b"".join(payload) + b"\ndone\n",
        capture_output=True,
    )
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace"))
    return library.git(repo, "rev-parse", ref).decode().strip()


def migrate(config, *, repository=None):
    library.require_writable(config.get("library"))
    name, project, repositories = library.settings(config)
    key, repo = library.select_repository(repositories, repository)
    database = config["database"]
    with library.workspace_lock(project), catalog.database(database) as db:
        library.ensure_schema(db)
        db.execute(
            "CREATE TABLE IF NOT EXISTS historical_annotations(artifact TEXT PRIMARY KEY, annotation TEXT NOT NULL UNIQUE)"
        )
        # Retain the source Git revision actually associated with each portable selection.
        index_file = project / "verification/catalog/index.json"
        pointer = json.loads(index_file.read_bytes()).get("snippets_commit") if index_file.is_file() else None
        manifest = "collections/formalized-selections.json"
        selections = json.loads(library.blob(repo, pointer, manifest)) if pointer else []
        selections = {s["artifact"]: s for s in selections}
        published = list(db.execute("SELECT id,document FROM article_annotations"))
        existing = [(r["id"], json.loads(r["document"])) for r in published]
        migrated = {}
        for row in db.execute("SELECT * FROM artifacts ORDER BY created_at"):
            old = row["id"]
            already = db.execute(
                "SELECT annotation FROM historical_annotations WHERE artifact=?", (old,)
            ).fetchone()
            if already:
                migrated[old] = already[0]
                continue
            sources, project_data, verification = (
                json.loads(row[k]) for k in ("sources", "project", "verification")
            )
            files = {}
            for filename, entry in project_data.items():
                if filename.endswith(".lean") or filename in (
                    "lean-toolchain",
                    "lakefile.toml",
                    "lake-manifest.json",
                ):
                    value = (
                        entry["content"].encode()
                        if entry["encoding"] == "utf-8"
                        else base64.b64decode(entry["content"], validate=True)
                    )
                    if hashlib.sha256(value).hexdigest() != verification["build"]["files"].get(filename):
                        raise ValueError("Historical Lean input differs from its admitted evidence")
                    files[filename] = value
            revision = archive(project, old, files, row["created_at"])
            selection = selections.get(old)
            descriptors = {s["id"]: s for s in selection["sources"]} if selection else {}
            article_files = {}
            passages = []
            for i, s in enumerate(sources):
                raw = s["text"].encode()
                checksum = hashlib.sha256(raw).hexdigest()
                item = descriptors.get(s["id"])
                if item:
                    if item.get("kind", "snippet") == "snippet":
                        if item["sha256"] != checksum or library.blob(repo, pointer, item["path"]) != raw:
                            raise ValueError("Historical source text disagrees with its committed selection")
                filename = item["path"] if item else f"passages/{i + 1}.tex"
                passages.append(
                    {k: v for k, v in s.items() if k != "origin"} | {"path": filename, "sha256": checksum}
                )
                article_files[filename] = raw
            root = selection["root"] if selection else sources[0]["id"]
            if selection and all(s.get("kind", "snippet") == "snippet" for s in passages):
                source_rev = pointer
                manifest_path = manifest
            else:
                manifest_path = "article.json"
                article_files[manifest_path] = json.dumps(
                    {"id": root, "sources": [{k: s[k] for k in ("id", "path", "sha256")} for s in passages]},
                    ensure_ascii=False,
                ).encode()
                source_rev = archive(repo, old, article_files, row["created_at"])
            doc = {
                "format": "autoformalizer.article.v1",
                "article": {
                    "id": root,
                    "repository": key,
                    "revision": source_rev,
                    "manifest": manifest_path,
                    "sources": passages,
                },
                "library": {"name": name, "revision": revision},
                "legacy": {
                    "artifact": old,
                    "run": row["run_id"],
                    "project_sha256": verification["build"].get("project_sha256"),
                },
                "correspondence": json.loads(row["correspondence"]),
                "verification": {
                    "build": {k: v for k, v in verification["build"].items() if k != "files"},
                    "axioms": verification["axioms"],
                },
                "matcher": {"origin": "historical admission"},
            }
            provenance = json.loads(row["provenance"])
            doc["matcher"].update(
                {
                    k: provenance[k]
                    for k in ("matcher_model", "reasoning_effort", "round", "correspondence_sha256")
                    if k in provenance
                }
            )
            doc["legacy"]["provenance_sha256"] = digest(provenance)
            evidence = Path(config["state_dir"]) / "runs" / row["run_id"]
            new = library.insert_annotation(db, doc, evidence, created_at=row["created_at"])
            db.execute("INSERT INTO historical_annotations VALUES(?,?)", (old, new))
            db.execute(
                """INSERT INTO human_reviews SELECT ?,created_at,decision,reviewer,note FROM human_reviews WHERE artifact_id=?""",
                (new, old),
            )
            if catalog.pair_reviews(db, old):
                db.execute(
                    """INSERT INTO pair_reviews SELECT ?,source_id,module,declaration,decision,reviewer,note,created_at
                              FROM pair_reviews WHERE artifact_id=?""",
                    (new, old),
                )
            if catalog.component_reviews(db, old):
                db.execute(
                    """INSERT INTO component_reviews SELECT ?,module,declaration,decision,reviewer,created_at FROM component_reviews WHERE artifact_id=?""",
                    (new, old),
                )
            for successor, d in existing:
                if (
                    not d.get("legacy")
                    and d["article"]["id"] == root
                    and [(s["id"], s["text"]) for s in d["article"]["sources"]]
                    == [(s["id"], s["text"]) for s in passages]
                ):
                    db.execute("INSERT OR IGNORE INTO annotation_successors VALUES(?,?)", (new, successor))
                    break
            migrated[old] = new
        # Legacy resets changed the active status while retaining old approval events.
        # Later decisions on the new annotation must still supersede that imported status.
        db.execute("""INSERT OR IGNORE INTO annotation_review_baselines(annotation,decision,through_row)
            SELECT h.annotation,a.human_review,COALESCE((SELECT max(n.rowid) FROM human_reviews n
              JOIN human_reviews o ON o.artifact_id=h.artifact AND o.created_at=n.created_at
                AND o.decision=n.decision AND o.reviewer=n.reviewer AND o.note=n.note
              WHERE n.artifact_id=h.annotation),0)
            FROM historical_annotations h JOIN artifacts a ON a.id=h.artifact""")
        if catalog.has_revisions(db):
            for a, b in db.execute("SELECT predecessor,successor FROM artifact_revisions"):
                if a in migrated and b in migrated:
                    db.execute(
                        "INSERT OR IGNORE INTO annotation_successors VALUES(?,?)", (migrated[a], migrated[b])
                    )
        # Later independent rematches are evidence on the original assessment,
        # including negative verdicts. Never reinterpret them as human decisions.
        db.execute("""CREATE TABLE IF NOT EXISTS annotation_assessments(annotation TEXT,revision TEXT,report TEXT,provenance TEXT,
                    PRIMARY KEY(annotation,revision))""")
        for record in sorted((project / "verification/checkpoints").glob("*/rematch.json")):
            metadata = json.loads(record.read_bytes())
            for section, held in metadata["sections"].items():
                raw = (record.parent / (section + ".json")).read_bytes()
                report = json.loads(raw)
                if held["original_artifact"] not in migrated:
                    continue
                if held["report_sha256"] not in (hashlib.sha256(raw).hexdigest(), digest(report)):
                    raise ValueError("Historical rematch checksum differs")
                db.execute(
                    "INSERT OR IGNORE INTO annotation_assessments VALUES(?,?,?,?)",
                    (
                        migrated[held["original_artifact"]],
                        metadata["library_commit"],
                        json.dumps(report),
                        json.dumps({k: v for k, v in metadata.items() if k != "sections"}),
                    ),
                )
        db.execute(
            "CREATE TABLE IF NOT EXISTS archived_dependency_sources(annotation TEXT PRIMARY KEY,sources TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS annotation_repositories(annotation TEXT PRIMARY KEY,name TEXT NOT NULL)"
        )
        for row in db.execute("SELECT id,document FROM article_annotations WHERE library=?", (name,)):
            doc = json.loads(row["document"])
            owner = doc["article"].get("repository") or library.source_repository(db, row["id"]).get("source_repository")
            if owner is None and len(repositories) == 1:
                db.execute(
                    "INSERT OR IGNORE INTO annotation_repositories VALUES(?,?)", (row["id"], key)
                )
            elif library.repository_key(repositories, owner) != key:
                continue
            if doc.get("legacy") and not library.archived_dependency_sources(db, row["id"]):
                revision = doc["library"]["revision"]
                files = (
                    library.git(project, "ls-tree", "-r", "-z", "--name-only", revision).decode().split("\0")
                )
                sources = library.external_evidence(
                    {**config["library"], "lake": config["lake"]},
                    revision,
                    doc["correspondence"]["matches"],
                    files,
                )
                if sources:
                    db.execute(
                        "INSERT INTO archived_dependency_sources VALUES(?,?)",
                        (row["id"], json.dumps(sources)),
                    )
            library.archive_catalog_entry(db, repo, row["id"])
        return {"library": name, "historical_records": len(migrated)}
