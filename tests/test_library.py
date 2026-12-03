import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import catalog, library, verify

LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


def commit(repo, message):
    library.git(repo, "add", ".")
    library.git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", message)
    return library.git(repo, "rev-parse", "HEAD").decode().strip()


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "library"
        self.articles = self.root / "articles"
        for p in (self.project, self.articles):
            p.mkdir()
            library.git(p, "init", "-q")
            library.git(p, "config", "core.autocrlf", "false")
        self.config = {"library": {"name": "Proofs", "project": str(self.project), "articles": str(self.articles)},
                       "database": str(self.root / "catalog.sqlite"), "state_dir": str(self.root / "state"),
                       "matcher_model": "fixture", "reasoning_effort": "fixture", "lake": LAKE,
                       "build_timeout_seconds": 60}
        records = []
        for key in ("first", "second"):
            raw = f"The article {key} asserts reflexivity for every natural number.\r\n".encode()
            (self.articles / (key + ".tex")).write_bytes(raw)
            records.append({"id": key, "sources": [{"id": "claim", "path": key + ".tex",
                                                    "sha256": hashlib.sha256(raw).hexdigest()}]})
        (self.articles / "papers.json").write_text(json.dumps(records), encoding="utf-8")
        self.source_commit = commit(self.articles, "Two articles")

    def test_exact_source_and_selection_come_from_git(self):
        (self.articles / "first.tex").write_text("unpublished edits", encoding="utf-8")
        source = library.read_article(self.articles, "papers.json", "first")
        self.assertEqual(source["revision"], self.source_commit)
        self.assertTrue(source["sources"][0]["text"].endswith("\r\n"))
        self.assertIn("reflexivity", source["sources"][0]["text"])
        with self.assertRaisesRegex(ValueError, "unique article"):
            library.read_article(self.articles, "papers.json")
        for path in ("../secret", "/outside", "absent", ".git/config"):
            with self.assertRaises(ValueError):
                library.blob(self.articles, self.source_commit, path)
        commit(self.articles, "Change text without changing manifest")
        with self.assertRaisesRegex(ValueError, "differs"):
            library.read_article(self.articles, "papers.json", "first")

    def test_git_objects_round_trip_in_deep_workspace_paths(self):
        repo = self.root
        while len(str(repo)) < 220:
            repo = repo / "nested-workspace"
        repo.mkdir(parents=True)
        library.git(repo, "init", "-q")
        (repo / "Proof.lean").write_bytes(b"theorem witness : True := True.intro\n")
        revision = commit(repo, "Check a long Git object path")
        self.assertEqual(library.blob(repo, revision, "Proof.lean"), (repo / "Proof.lean").read_bytes())

    def test_relative_git_pin_resolves_from_an_isolated_worktree(self):
        helper = self.root / "helpers"
        helper.mkdir()
        library.git(helper, "init", "-q")
        (helper / "README.md").write_text("Helpers\n", encoding="utf-8")
        revision = commit(helper, "Helper package")
        manifest = {"packages": [{"name": "helpers", "type": "git", "url": "../helpers", "rev": revision}]}
        (self.project / "lake-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        draft = self.root / "cache" / "worktree"
        draft.mkdir(parents=True)
        library.git(draft, "init", "-q")
        env = verify.lake_environment({**self.config, "lake": LAKE or "lake"})
        subprocess.run(["git", "fetch", "--quiet", "--", "../helpers", revision], cwd=draft, env=env, check=True)
        self.assertEqual(library.git(draft, "rev-parse", "FETCH_HEAD").decode().strip(), revision)

    def test_statement_comments_are_scoped_and_retries_are_idempotent(self):
        db = self.config["database"]
        target = ("Proofs", "a" * 40, "Proofs.One", "claim")
        note = ("Reviewer", "Please name the domain in the statement.", "c" * 32)
        self.assertEqual(library.statement_comments(db, target), [])
        library.add_statement_comment(db, target, *note)
        library.add_statement_comment(db, target, *note)
        self.assertEqual([r["body"] for r in library.statement_comments(db, target)], [note[1]])
        for other in [("Other", *target[1:]), (target[0], "b" * 40, *target[2:]),
                      (*target[:2], "Proofs.Two", target[3]), (*target[:3], "another")]:
            self.assertEqual(library.statement_comments(db, other), [])
            with self.assertRaises(ValueError):
                library.add_statement_comment(db, other, *note)

    def test_workspace_lock_covers_all_articles_and_does_not_create_a_catalog(self):
        with library.workspace_lock(self.project):
            with self.assertRaisesRegex(ValueError, "in use"), library.workspace_lock(self.project):
                self.fail("Second worker entered the same library")
        self.assertEqual(library.annotations(self.config["database"]), [])
        self.assertFalse(Path(self.config["database"]).exists())

    @unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
    def test_two_articles_one_library_cache_and_audited_declaration(self):
        (self.project / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc3\n", encoding="utf-8")
        (self.project / ".gitignore").write_text(".lake/\n", encoding="utf-8")
        (self.project / "lakefile.toml").write_text('name = "fixture"\ndefaultTargets = ["Proofs"]\n[[lean_lib]]\nname = "Proofs"\n', encoding="utf-8")
        (self.project / "Proofs.lean").write_text("theorem reflNat (n : Nat) : n = n := rfl\n", encoding="utf-8")
        subprocess.run([LAKE, "build"], cwd=self.project, env=verify.lake_environment(self.config), capture_output=True, check=True)
        revision = commit(self.project, "Library baseline")
        def matcher(config, project, role, directory, prompt):
            self.assertEqual((role, project), ("matcher", self.project))
            self.assertIn(str(self.project), prompt)
            self.assertIn('["Snippets", "Black boxes"]', prompt)
            self.assertIn(str(directory.parent / "reuse-catalog.json"), prompt)
            return {"verdict": "match", "summary": "Reflexivity for each natural number.", "context_only": [], "unmatched": [],
                    "matches": [{"source_id": "claim", "module": "Proofs", "declaration": "reflNat",
                                 "source_excerpt": "reflexivity", "explanation": "The natural number is universally quantified."}]}
        for key in ("first", "second"):
            result = library.annotate(self.config, "papers.json", key, ["Proofs"], matcher)
            self.assertEqual(result["status"], "published")
            self.assertFalse((Path(result["evidence"]) / "project").exists())
        self.assertEqual(json.loads((Path(result["evidence"]) / "reuse-catalog.json").read_bytes()), [
            {"module": "Proofs", "declaration": "reflNat", "revision": revision, "kind": "snippet"},
        ])
        db = self.config["database"]
        rows = library.annotations(db, declaration="reflNat")
        self.assertEqual({r["article"] for r in rows}, {"first", "second"})
        self.assertEqual({r["revision"] for r in rows}, {revision})
        self.assertTrue((self.project / ".lake/build/lib/lean/Proofs.olean").is_file())
        self.assertEqual(library.clean_revision(self.project), revision)
        identity = result["annotation"]
        doc = library.annotations(db, identity=identity)
        self.assertEqual(doc["verification"]["axioms"]["axioms"], {"reflNat": []})
        self.assertEqual(doc["verification"]["axioms"]["declaration_modules"], {"reflNat": "Proofs"})
        self.assertEqual(doc["human_review"], "pending")
        catalog.record_human_review(db, identity, "approve", "Test reviewer", "Checked this article")
        self.assertEqual(library.annotations(db, identity=identity)["human_review"], "approve")
        other = next(r["id"] for r in rows if r["id"] != identity)
        self.assertEqual(library.annotations(db, identity=other)["human_review"], "pending")
        (self.project / "Proofs").mkdir()
        (self.project / "Proofs/Importer.lean").write_text("import Proofs\n", encoding="utf-8")
        commit(self.project, "Add an importing module")
        def incorrect_origin(*args):
            result = matcher(*args)
            result["matches"][0]["module"] = "Proofs.Importer"
            return result
        wrong = library.annotate(self.config, "papers.json", "first", ["Proofs"], incorrect_origin)
        self.assertEqual(wrong["status"], "audit_failed")
        self.assertIn("Expected reflNat in Proofs.Importer", (Path(wrong["evidence"]) / "axioms.log").read_text(encoding="utf-8"))
        self.assertEqual(len(library.annotations(db, declaration="reflNat")), 2)
        (self.project / "Proofs.lean").write_text("-- Later change\n", encoding="utf-8")
        commit(self.project, "Next version")
        old = library.declaration_source(self.config["library"], doc, "Proofs", "reflNat")
        self.assertIn("theorem reflNat", old["source"])
        def revised(*args):
            return dict(matcher(*args), verdict="revise")
        self.assertEqual(library.annotate(self.config, "papers.json", "first", ["Proofs"], revised)["status"], "revise")
        self.assertEqual(len(library.annotations(db)), 2)
