import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import app, catalog, contributions, lake_project, revisions, verify
from autoformalizer.dashboard import Dashboard
from autoformalizer.files import project_files


LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


def report(module):
    return {"verdict": "match", "summary": "The complete statement matches.", "unmatched": [],
            "matches": [{"source_id": "claim", "module": module, "declaration": module + ".fact",
                         "explanation": "The assertion holds for every natural number."}]}


class Impact(unittest.TestCase):
    def test_scope_uses_configured_module_instead_of_other_matching_suffixes(self):
        with tempfile.TemporaryDirectory() as scratch:
            project = Path(scratch)
            (project / "lakefile.toml").write_text(
                'name = "example"\nsrcDir = "theories"\n[[lean_lib]]\nname = "Foo"\nsrcDir = "main"\n', encoding="utf-8"
            )
            owned = "theories/main/Foo/Base.lean"
            files = {owned: "proof", "notes/Foo/Base.lean": "example"}
            request = {"previous": "record", "module": "Foo.Base"}
            current = {"record": {"correspondence": report("Foo.Base")}}
            with patch.object(revisions, "importers", return_value={}) as scan:
                plan = contributions.scope_plan({}, project, request, current, files)
            self.assertEqual(plan["records"]["record"]["modules"], {owned: "Foo.Base"})
            self.assertEqual(scan.call_args.kwargs["modules"], {"Foo.Base": owned})

    def test_new_lake_library_does_not_affect_existing_annotations_without_imports(self):
        with tempfile.TemporaryDirectory() as scratch:
            project = Path(scratch) / "base"
            draft = Path(scratch) / "draft"
            project.mkdir()
            draft.mkdir()
            config = 'name = "example"\ndefaultTargets = ["Base"]\n[[lean_lib]]\nname = "Base"\n'
            addition = config.replace('["Base"]', '["Base", "NewTopic"]') + '[[lean_lib]]\nname = "NewTopic"\n'
            (project / "lakefile.toml").write_text(config, encoding="utf-8")
            (draft / "lakefile.toml").write_text(addition, encoding="utf-8")
            baseline = {"lakefile.toml": "original", "Base.lean": "same", "lake-manifest.json": "same"}
            candidate = {**baseline, "lakefile.toml": "new", "NewTopic.lean": "new", "NewTopic/A.lean": "new"}

            with patch.object(revisions, "importers", return_value={"NewTopic/A.lean": ["NewTopic.lean"]}):
                self.assertTrue(contributions.library_addition_preserves_imports({}, project, draft, baseline, candidate, {}))
                cited = {"existing": {"correspondence": {"matches": [{"module": "NewTopic.A"}]}}}
                self.assertFalse(contributions.library_addition_preserves_imports(
                    {}, project, draft, baseline, candidate, cited
                ))
                self.assertFalse(contributions.library_addition_preserves_imports(
                    {}, project, draft, baseline, {**candidate, "lake-manifest.json": "updated"}, {}
                ))
                (draft / "lakefile.toml").write_text(addition.replace(
                    'name = "NewTopic"', 'name = "NewTopic"\nmoreLeanArgs = ["--profile"]'
                ), encoding="utf-8")
                self.assertFalse(contributions.library_addition_preserves_imports(
                    {}, project, draft, baseline, candidate, {}
                ))

            (draft / "lakefile.toml").write_text(addition, encoding="utf-8")
            for imports in (None, {"NewTopic/A.lean": ["Base.lean"]}):
                with patch.object(revisions, "importers", return_value=imports):
                    self.assertFalse(contributions.library_addition_preserves_imports(
                        {}, project, draft, baseline, candidate, {}
                    ))

            plan = {"primary": "requested", "importers": {}, "records": {
                "requested": {"modules": {}}, "base": {"modules": ["Base.lean"]},
                "unrelated": {"modules": ["Unrelated.lean"]},
            }}
            candidate["Base.lean"] = "updated"
            with patch.object(revisions, "importers", return_value={}):
                self.assertTrue(contributions.library_addition_preserves_imports(
                    {}, project, draft, baseline, candidate, {}
                ))
                for_impact = {**candidate, "lakefile.toml": baseline["lakefile.toml"]}
                self.assertEqual(revisions.affected(plan, baseline, for_impact, config={"lake": "lake"}, project=draft),
                                 ["requested", "base"])

    def test_transitive_importers_and_unanticipated_helper_edits(self):
        modules = {"a": ["src/Base.lean"], "b": ["Use.lean"], "c": ["Consumer.lean"], "d": ["Other.lean"]}
        plan = {"primary": "a", "records": {k: {"modules": m} for k, m in modules.items()},
                "importers": {"src/Base.lean": ["Helper.lean"], "Helper.lean": ["Use.lean"],
                              "Use.lean": ["Consumer.lean"], "Second.lean": ["Other.lean"]}}
        baseline = {"Second.lean": "old", "lakefile.toml": "original"}
        self.assertEqual(revisions.affected(plan, baseline, baseline), ["a", "b", "c"])
        for current in ({}, {**baseline, "Second.lean": "updated"}, {**baseline, "generated.json": "new"}):
            self.assertEqual(revisions.affected(plan, baseline, current), ["a", "b", "c", "d"])
        self.assertEqual(revisions.affected(dict(plan, importers=None), baseline, baseline), ["a", "b", "c", "d"])
        self.assertEqual(lake_project.archived_module_paths(["src/Foo/Base.lean"])["Foo.Base"], ["src/Foo/Base.lean"])
        with patch.object(revisions, "importers", return_value={"New.lean": ["Other.lean"]}):
            self.assertEqual(revisions.affected(plan, baseline, {**baseline, "New.lean": "new"},
                                                config={"lake": "lake"}, project="."), ["a", "b", "c", "d"])
        plan["records"]["a"]["modules"].append("Leaf.lean")
        original = {**baseline, "Leaf.lean": "old"}
        edited = {**original, "Leaf.lean": "new"}
        self.assertEqual(revisions.affected(plan, original, edited), ["a"])
        self.assertEqual(revisions.affected(plan, original, edited, required=["b"]), ["a", "b"])


@unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
class RevisionIntegration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "integrated"
        self.project.mkdir()
        self.db = self.root / "catalog.sqlite"
        self.config = {"database": str(self.db), "state_dir": str(self.root / "state"), "lake": LAKE,
                       "max_rounds": 4, "build_timeout_seconds": 60, "author_model": "fixture-author",
                       "matcher_model": "fixture-matcher", "reasoning_effort": "fixture"}
        (self.project / "lean-toolchain").write_text("leanprover/lean4:v4.35.0-rc3\n", encoding="utf-8")
        (self.project / "lakefile.toml").write_text('name = "revision"\ndefaultTargets = ["Base"]\n'
            + "".join(f'[[lean_lib]]\nname = "{m}"\n' for m in ("Base", "Relay", "Use", "Other")), encoding="utf-8")
        self.base = "theorem Base.fact (n : Nat) : n = n := rfl\n"
        self.use = "import Relay\ntheorem Use.fact (n : Nat) : n = n := Base.fact n\n"
        for module, code in {"Base": self.base, "Relay": "import Base\n", "Use": self.use,
                             "Other": "theorem Other.fact (n : Nat) : n = n := rfl\n"}.items():
            (self.project / (module + ".lean")).write_text(code, encoding="utf-8")
        evidence = self.root / "original"
        evidence.mkdir()
        build = verify.build(self.config, self.project, evidence, modules=["Use", "Other"])
        self.assertTrue(build["passed"], (evidence / "build.log").read_text(encoding="utf-8"))
        self.parents = {}
        for module in ("Base", "Use", "Other"):
            item = [{"id": "claim", "text": "Reflexivity for natural numbers in " + module, "origin": module + ".tex"}]
            correspondence = report(module)
            axioms = verify.audit(self.config, self.project, evidence, correspondence["matches"], item)
            self.parents[module] = catalog.admit(self.db, run_id="original-" + module, project=self.project,
                sources=item, correspondence=correspondence, verification={"build": build, "axioms": axioms},
                provenance={"authority": "fixture"})
        self.primary = self.parents["Base"]
        catalog.record_pair_review(self.db, self.primary, "claim", "Base", "Base.fact", "request_changes",
                                   "Reviewer", "Expose the natural number as an implicit argument.")
        catalog.record_human_review(self.db, self.parents["Use"], "approve", "Reviewer", "Checked this version.")

    def test_revision_repairs_nondefault_consumer_and_publishes_reviewable_successors(self):
        before = project_files(self.project)
        preview = app.create_revision(self.config, self.project, self.primary, preview=True)
        self.assertEqual(preview["dependency_basis"], "Lean imports")
        self.assertEqual([r["artifact"] for r in preview["scope"]], [self.primary, self.parents["Use"]])
        self.assertFalse((self.root / "state").exists())
        run = app.create_revision(self.config, self.project, self.primary)
        conflict = app.create_revision(self.config, self.project, self.primary)
        calls = []
        def agent(config, project, role, destination, prompt):
            destination.mkdir(parents=True)
            if role == "author":
                calls.append(role)
                if len(calls) == 1:
                    scope = json.loads((destination.parent / "revision-scope.json").read_text(encoding="utf-8"))
                    self.assertIn("implicit argument", scope[0]["requests"][0])
                    self.assertEqual(len(scope), 2)
                    (project / "Base.lean").write_text(self.base.replace("(n : Nat)", "{n : Nat}"), encoding="utf-8")
                elif calls.count("author") == 2:
                    self.assertIn("Lake build failed", prompt)
                    (project / "Use.lean").write_text(self.use.replace("Base.fact n", "Base.fact"), encoding="utf-8")
                else:
                    self.assertIn("Name the downstream argument", prompt)
                    (project / "Use.lean").write_text(self.use.replace("Base.fact n", "Base.fact (n := n)"), encoding="utf-8")
                return ""
            module = "Use" if destination.parent.parent.name == "downstream" else "Base"
            calls.append(module)
            if module == "Base":
                self.assertIn("implicit argument", prompt)
            sources = json.loads((destination.parent / "sources.json").read_text(encoding="utf-8"))
            self.assertEqual(sources[0]["origin"], module + ".tex")
            if module == "Use" and calls.count("Use") == 1:
                self.assertEqual(catalog.export(self.db, self.primary)["revision_links"], [])
                return dict(report(module), verdict="revise", summary="Name the downstream argument")
            return report(module)

        # The catalog commit succeeded before a failure publishing dashboard directories.
        publish = revisions.publish
        def interrupt_after_commit(directory, config, state):
            if state["status"] == "admitting":
                raise OSError("publication interrupted")
            return publish(directory, config, state)
        with patch.object(revisions, "publish", interrupt_after_commit), self.assertRaisesRegex(OSError, "interrupted"):
            app.continue_run(run, agent)
        state = app.continue_run(run, lambda *args: self.fail("Committed checks must not be rerun"))
        self.assertEqual(state["status"], "model_matched")
        self.assertEqual(calls, ["author", "author", "Base", "Use", "author", "Base", "Use"])
        self.assertEqual(project_files(self.project), before)
        view = Dashboard(self.config["state_dir"], self.db)
        for module in ("Base", "Use"):
            parent = self.parents[module]
            old = catalog.export(self.db, parent)
            child = catalog.export(self.db, state["successors"][parent])
            self.assertEqual(child["sources"], old["sources"])
            self.assertEqual(child["human_review"], "pending")
            self.assertEqual(child["pair_reviews"], [])
            self.assertIn("Base.fact (n := n)", child["project"]["Use.lean"]["content"])
            self.assertEqual(old["revision_links"], child["revision_links"])
            self.assertEqual(child["revision_links"][0]["successor_run"], child["run_id"])
            data = view.detail(child["run_id"])
            self.assertEqual(data["catalog"]["revision_links"], old["revision_links"])
            self.assertTrue(data["evidence"][-1]["axioms"]["passed"])
            self.assertEqual(data["evidence"][-1]["correspondence"]["matches"][0]["module"], module)
        self.assertEqual(catalog.export(self.db, self.parents["Use"])["human_review"], "approve")
        self.assertEqual(catalog.export(self.db, self.parents["Other"])["revision_links"], [])
        again = app.create_revision(self.config, run / "project", state["artifact"], preview=True)
        self.assertEqual([x["artifact"] for x in again["scope"]],
                         [state["artifact"], state["successors"][self.parents["Use"]]])
        with self.assertRaisesRegex(ValueError, "already has a successor"):
            app.create_revision(self.config, self.project, self.primary)
        def competing_agent(config, project, role, dest, prompt):
            dest.mkdir(parents=True)
            return "" if role == "author" else report("Use" if dest.parent.parent.name == "downstream" else "Base")
        with self.assertRaisesRegex(ValueError, "already has a successor"):
            app.continue_run(conflict, competing_agent)
        with catalog.database(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM artifacts").fetchone()[0], 5)

    def test_blocked_downstream_preserves_all_predecessors(self):
        run = app.create_revision(self.config, self.project, self.primary)
        def agent(config, project, role, dest, prompt):
            dest.mkdir(parents=True)
            if role == "author":
                return ""
            if dest.parent.parent.name == "downstream":
                return dict(report("Use"), verdict="blocked", summary="Conflicting downstream assumptions.")
            return report("Base")
        self.assertEqual(app.continue_run(run, agent)["status"], "blocked")
        detail = Dashboard(self.config["state_dir"], self.db).detail(run.name)
        self.assertEqual(detail["evidence"][-1]["downstream"][0]["correspondence"]["verdict"], "blocked")
        with catalog.database(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM artifacts").fetchone()[0], 3)
            self.assertFalse(catalog.has_revisions(db))

    def test_late_admission_failure_rolls_back_earlier_successor(self):
        entries = []
        for module in ("Base", "Use"):
            old = catalog.export(self.db, self.parents[module])
            build = old["verification"]["build"]
            entries.append({"predecessor": old["id"], "sources": old["sources"], "report": old["correspondence"],
                            "run_id": "revision-" + module, "axioms": old["verification"]["axioms"], "provenance": {}})
        entries[1]["axioms"]["passed"] = False
        with self.assertRaisesRegex(ValueError, "axiom checks"):
            catalog.admit_revision(self.db, "revision", self.project, build, entries)
        with catalog.database(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM artifacts").fetchone()[0], 3)
            self.assertEqual(catalog.revision_links(db, self.primary), [])
