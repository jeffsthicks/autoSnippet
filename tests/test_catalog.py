from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import catalog
from autoformalizer.files import digest, project_files


V1_SCHEMA = """
    CREATE TABLE autoformalizer_meta(version INTEGER NOT NULL);
    INSERT INTO autoformalizer_meta VALUES(1);
    CREATE TABLE artifacts(
        id TEXT PRIMARY KEY, created_at REAL NOT NULL, run_id TEXT NOT NULL,
        sources TEXT NOT NULL, project TEXT NOT NULL, correspondence TEXT NOT NULL,
        verification TEXT NOT NULL, provenance TEXT NOT NULL, human_review TEXT NOT NULL DEFAULT 'pending');
    CREATE TABLE matches(
        artifact_id TEXT NOT NULL, source_id TEXT NOT NULL, module TEXT NOT NULL,
        declaration TEXT NOT NULL, explanation TEXT NOT NULL,
        PRIMARY KEY(artifact_id, source_id, module, declaration));
    CREATE TABLE human_reviews(
        artifact_id TEXT NOT NULL, created_at REAL NOT NULL, decision TEXT NOT NULL,
        reviewer TEXT NOT NULL, note TEXT NOT NULL);
"""


class CatalogStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.path = root / "catalog.sqlite"
        self.project = root / "project"
        self.project.mkdir()
        (self.project / "Proof.lean").write_text("theorem zero_eq : (0 : Nat) = 0 := rfl\n", encoding="utf-8")
        self.sources = [{"id": "lem:zéro", "text": "Zero equals zero. Equivalently, 0 = 0."}]
        match = {"source_id": "lem:zéro", "module": "Proof", "declaration": "zero_eq"}
        self.report = {"verdict": "match", "summary": "Two passages for one equality.", "unmatched": [],
                       "matches": [dict(match, source_excerpt="Zero equals zero.", explanation="First passage."),
                                   dict(match, source_excerpt="0 = 0", explanation="Second passage.")]}
        self.verification = {"build": {"passed": True, "files": project_files(self.project)},
                             "axioms": {"passed": True, "axioms": {"zero_eq": []}}}

    def admit(self, report=None):
        return catalog.admit(self.path, run_id="new", project=self.project, sources=self.sources,
                             correspondence=self.report if report is None else report,
                             verification=self.verification, provenance={"test": True})

    def test_catalog_uri_round_trips_reserved_characters_and_native_paths(self):
        path = self.path.with_name("library #100%.sqlite")
        if os.name == "nt":
            path = Path("//?/" + path.as_posix())
        with catalog.database(path):
            pass
        with catalog.database(path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT version FROM autoformalizer_meta").fetchone()[0], 2)

    def test_reviewed_exposition_alone_cannot_create_a_proof_artifact(self):
        sources = [{"id": "intro", "text": "Introduction."}]
        report = {"verdict": "match", "summary": "Heading only.", "matches": [], "unmatched": [],
                  "context_only": [{"source_id": "intro", "reason": "Names the section."}]}
        verification = {"build": self.verification["build"], "axioms": {"passed": True, "axioms": {}}}
        with self.assertRaisesRegex(ValueError, "Admission requires"):
            catalog.admit(self.path, run_id="heading", project=self.project, sources=sources,
                          correspondence=report, verification=verification, provenance={})
        self.assertFalse(self.path.exists())

    def create_v1(self):
        hashes = self.verification["build"]["files"]
        content = (self.project / "Proof.lean").read_bytes().decode("utf-8")
        files = {"Proof.lean": {"encoding": "utf-8", "content": content, "sha256": hashes["Proof.lean"]}}
        first, second = self.report["matches"]
        report = dict(self.report, matches=[dict(first, explanation="Original judgment."), second])
        identity = digest({"sources": self.sources, "project": hashes, "matches": report["matches"]})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(V1_SCHEMA)
            db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?)",
                       (identity, 1, "original", json.dumps(self.sources), json.dumps(files), json.dumps(report),
                        json.dumps(self.verification), '{"test": true}', "approve"))
            db.execute("INSERT INTO matches VALUES(?,?,?,?,?)", (identity, "lem:zéro", "Proof", "zero_eq", "Original judgment."))
            db.execute("INSERT INTO human_reviews VALUES(?,?,?,?,?)", (identity, 2, "approve", "Reviewer", "Original review"))
        return identity

    def schema(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return (db.execute("SELECT version FROM autoformalizer_meta").fetchone()[0],
                    db.execute("SELECT type FROM sqlite_master WHERE name='matches'").fetchone()[0])

    def test_fresh_catalog_exposes_read_only_matches_and_exports_every_passage(self):
        self.sources.append({"id": "another", "text": "Again, 0 = 0."})
        self.report["matches"].append(dict(self.report["matches"][1], source_id="another", explanation="Another source."))
        artifact = self.admit()
        self.assertEqual(self.schema(), (2, "view"))
        with catalog.database(self.path, mode="rw") as db:
            query = db.execute("SELECT * FROM matches WHERE declaration=?", ("zero_eq",))
            self.assertEqual([c[0] for c in query.description], ["artifact_id", "source_id", "module", "declaration", "explanation"])
            self.assertCountEqual([tuple(row) for row in query],
                                  [(artifact, "lem:zéro", "Proof", "zero_eq", "First passage."),
                                   (artifact, "another", "Proof", "zero_eq", "Another source.")])
            with self.assertRaisesRegex(sqlite3.OperationalError, "view"):
                db.execute("DELETE FROM matches WHERE artifact_id=?", (artifact,))
        self.assertEqual(catalog.export(self.path, artifact)["correspondence"], self.report)

    def test_legacy_reads_are_unchanged_and_concurrent_admissions_migrate_once(self):
        legacy = self.create_v1()
        original_bytes = self.path.read_bytes()
        original = catalog.export(self.path, legacy)
        self.assertEqual(catalog.human_review(self.path, legacy), "approve")
        self.assertEqual(self.path.read_bytes(), original_bytes)
        barrier = Barrier(2)

        def admit_concurrently(_):
            barrier.wait(timeout=10)
            return self.admit()

        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(admit_concurrently, range(2))
        self.assertEqual(first, second)
        self.assertEqual(self.schema(), (2, "view"))
        self.assertEqual(catalog.export(self.path, legacy), original)
        self.assertEqual(self.admit(original["correspondence"]), legacy)
        rechecked = catalog.export(self.path, legacy)
        self.assertEqual([run["run_id"] for run in rechecked["verification_runs"]], ["original", "new"])
        self.assertEqual(rechecked["human_reviews"], original["human_reviews"])
        historical = catalog.export(self.path, legacy, run_id="original")
        self.assertEqual({**historical, "verification_runs": original["verification_runs"]}, original)
        with catalog.database(self.path, mode="ro") as db:
            rows = db.execute("SELECT artifact_id, explanation FROM matches WHERE declaration='zero_eq'")
            self.assertCountEqual([tuple(row) for row in rows], [(legacy, "Original judgment."), (first, "First passage.")])

    def test_numeric_source_labels_keep_text_affinity_in_sql(self):
        self.sources[0]["id"] = "42"
        for match in self.report["matches"]:
            match["source_id"] = "42"
        artifact = self.admit()
        with catalog.database(self.path, mode="ro") as db:
            rows = db.execute("SELECT artifact_id, source_id FROM matches WHERE source_id=?", (42,))
            self.assertEqual([tuple(row) for row in rows], [(artifact, "42")])

    def test_review_and_schema_upgrade_commit_or_roll_back_together(self):
        legacy = self.create_v1()
        with self.assertRaisesRegex(ValueError, "Unknown artifact"):
            catalog.record_human_review(self.path, "missing", "request_changes", "Reviewer", "Second review")
        self.assertEqual(self.schema(), (1, "table"))
        catalog.record_human_review(self.path, legacy, "request_changes", "Reviewer", "Second review")
        self.assertEqual(self.schema(), (2, "view"))
        artifact = catalog.export(self.path, legacy)
        self.assertEqual(artifact["human_review"], "request_changes")
        self.assertEqual([r["note"] for r in artifact["human_reviews"]], ["Original review", "Second review"])

    def test_migration_preserves_unexpected_table_only_data(self):
        self.create_v1()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE matches SET explanation = 'External edit'")
        with self.assertRaisesRegex(ValueError, "Cannot migrate catalog"):
            self.admit()
        self.assertEqual(self.schema(), (1, "table"))
        with catalog.database(self.path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT explanation FROM matches").fetchone()[0], "External edit")
            self.assertEqual(db.execute("SELECT count(*) FROM artifacts").fetchone()[0], 1)
