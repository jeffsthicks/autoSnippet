import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import app, catalog, contributions, dashboard, library, library_index, library_updates, migration, releases, verify
from autoformalizer.files import is_link
from autoformalizer.process import LeanWorkerMemoryError

LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


class ExplorerSourceTests(unittest.TestCase):
    def test_source_links_use_utf16_offsets_relative_to_the_pinned_excerpt(self):
        source = "-- note\r\n  def 𝑓 :=\r\n    value\r\n"
        loc = [1, 2, 2, 9]
        link = json.dumps({"c": {"m": "Proofs.Base", "n": "value"}})
        refs = {"usages": [[2, 4, 2, 9, "𝑓"]]}
        excerpt = library_index.source_range(source, loc).encode("utf-16-le")
        for references in ({link: refs}, [[0, "Proofs.Base", "value"], refs]):
            with self.subTest(references=references):
                ilean = {"decls": {"𝑓": loc}, "references": references}
                start, end, module, name = library_index.source_links(source, ilean)["𝑓"][0]
                self.assertEqual(excerpt[2 * start : 2 * end].decode("utf-16-le"), "value")
                self.assertEqual((module, name), ("Proofs.Base", "value"))


class SnippetProjectTests(unittest.TestCase):
    def test_memberships_use_pinned_paths_and_can_cross_projects(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            library.git(repo, "init", "-q")
            library.git(repo, "config", "core.autocrlf", "false")
            library.git(repo, "config", "user.name", "Test")
            library.git(repo, "config", "user.email", "test@localhost")
            (repo / "shared.tex").write_text("%label:\"lem:common\"\nShared text.\n", encoding="utf-8")
            source = {"id": "lem:common", "path": "shared.tex"}
            manifest = repo / "projects.json"
            manifest.write_text(json.dumps({"projects": {"artin": [source], "cellular": [source]}}), encoding="utf-8")
            library.git(repo, "add", ".")
            library.git(repo, "commit", "-qm", "Both projects")
            revision = library.clean_revision(repo)
            manifest.write_text(json.dumps({"projects": {"artin": [source]}}), encoding="utf-8")
            library.git(repo, "commit", "-qam", "Drop cellular membership")
            earlier = library.snippet_projects(repo, "projects.json", revision=revision, snippet="shared.tex")
            self.assertEqual([row["project"] for row in earlier["memberships"]], ["artin", "cellular"])
            current = library.snippet_projects(repo, "projects.json", project="artin")
            self.assertEqual(current["memberships"], [{**source, "project": "artin"}])
            self.assertEqual((repo / "shared.tex").read_text(encoding="utf-8"), "%label:\"lem:common\"\nShared text.\n")


class UpdateDiscoveryTests(unittest.TestCase):
    def test_update_identifies_worker_exit_and_reads_only_the_end_of_a_large_log(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            library_updates.record(path, "prepare_running", phase="compatibility build")
            with library_updates.run_lock(path):
                state = library_updates.view(path)
                self.assertTrue(state["running"])
                self.assertFalse(state["interrupted"])
            state = library_updates.view(path)
            self.assertFalse(state["running"])
            self.assertTrue(state["interrupted"])
            self.assertEqual(state["phase"], "compatibility build")
            with (path / "build.log").open("wb") as log:
                log.seek(1024**3)
                log.write(("é" * 5000 + "Lean error").encode())
            self.assertEqual(library_updates.diagnostics(path), "é" * 4990 + "Lean error")

    def test_pin_check_requires_explicit_retirement_of_a_direct_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            (project / "lean-toolchain").write_text("fixture-toolchain\n", encoding="utf-8")
            target = {"name": "Upstream", "type": "git", "rev": "fixture", "inputRev": "fixture"}
            manifest = project / "lake-manifest.json"
            manifest.write_text(json.dumps({"packages": [target]}), encoding="utf-8")
            candidate = {"snapshot": {"lean_toolchain": "fixture-toolchain"}, "package": "Upstream",
                         "required": {"Upstream": target}, "base_pins": {"Old": {"type": "git"}}}
            with self.assertRaisesRegex(ValueError, "removed a published direct Lake dependency"):
                library_updates.verify_pins(project, candidate)
            planned = {**candidate, "retired": ["Old"]}
            library_updates.verify_pins(project, planned)
            manifest.write_text(json.dumps({"packages": [target, {"name": "Old", "type": "git", "inherited": True}]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "retire an existing direct dependency"):
                library_updates.verify_pins(project, planned)

    def test_candidate_preparation_uses_a_registered_toolchain(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT")) as temp:
            from autoformalizer.files import atomic_json

            root = Path(temp)
            config = {"state_dir": root / "state", "library": {"name": "Fixture"}, "lake": "/old/bin/lake"}
            candidate = {"base_toolchain": "leanprover/lean4:v4.35.0-rc3",
                         "snapshot": {"lean_toolchain": "leanprover/lean4:v4.37.0-rc1"}}
            installed = root / "lake"
            installed.touch()
            atomic_json(library_updates.toolchain_file(config, "leanprover/lean4:v4.37.0-rc1"), {"lake": str(installed)})
            with patch.object(library_updates.shutil, "which", side_effect=AssertionError("Elan is unnecessary")):
                self.assertEqual(library_updates.candidate_lake(config, root, root, candidate)["lake"], str(installed))

    def test_retained_prefixes_and_missing_endpoints_are_reconciled(self):
        annotation = "abcdef1" + "a" * 57
        records = [{"artifact": annotation, "sources": [{"id": name} for name in ("valid", "absent", "no-details")]}]
        coverage = [{"artifact": annotation[:7], "source_id": source["id"], "status": "candidates", "reason": "Possible reuse."}
                    for source in records[0]["sources"]]
        candidate = {"id": "usable", "artifact": annotation[:7], "source_id": "valid", "local_module": "Local",
                     "local_declaration": "localDef", "external_module": "Upstream", "external_declaration": "upstreamDef",
                     "relationship": "equivalence", "statement": "Same property.", "reason": "Same type.", "obstacles": "Check hypotheses."}
        report = {"summary": "Potential overlap.", "coverage": coverage, "candidates": [candidate,
                  dict(candidate, id="stale", source_id="absent", local_module="Archived")]}
        snapshot = {"files": {"Upstream.lean": "hash"}}
        checked, excluded, missing = library_updates.validate_update_overlaps(report, records, {}, snapshot, {"Local.lean": "hash"})
        self.assertEqual([entry["id"] for entry in checked["candidates"]], ["usable"])
        self.assertEqual([entry["artifact"] for entry in checked["coverage"]], [annotation] * 3)
        self.assertEqual([entry["status"] for entry in checked["coverage"]], ["candidates", "no_match", "no_match"])
        self.assertEqual([entry["id"] for entry in excluded], ["stale"])
        self.assertEqual(missing, 1)
        self.assertEqual(report["coverage"][0]["artifact"], "abcdef1")
        with self.assertRaisesRegex(ValueError, "unknown or ambiguous"):
            library_updates.validate_update_overlaps(report, [*records, dict(records[0], artifact="abcdef1" + "b" * 57)],
                                                     {}, snapshot, {"Local.lean": "hash"})


@unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for compiled library service tests")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "Proofs"
        self.articles = root / "Sources"
        for repo in (self.project, self.articles):
            repo.mkdir()
            library.git(repo, "init", "-q")
            library.git(repo, "config", "core.autocrlf", "false")
            library.git(repo, "config", "user.name", "Test")
            library.git(repo, "config", "user.email", "test@localhost")
        self.config = {
            "library": {"name": "Fixture", "project": str(self.project), "articles": str(self.articles)},
            "database": str(root / "catalog.sqlite"),
            "state_dir": str(root / "state"),
            "lake": LAKE,
            "build_timeout_seconds": 60,
            "max_rounds": 4,
            "matcher_model": "fixture",
            "reasoning_effort": "fixture",
        }
        (self.project / ".gitignore").write_text(".lake/\n", encoding="utf-8")
        version = subprocess.check_output([LAKE, "--version"], text=True).split("(Lean version ")[1].split(")")[0]
        (self.project / "lean-toolchain").write_text(f"leanprover/lean4:v{version}\n", encoding="utf-8")
        (self.project / "lakefile.toml").write_text(
            'name = "fixture"\ndefaultTargets = ["Proofs"]\n[[lean_lib]]\nname = "Proofs"\n', encoding="utf-8"
        )
        (self.project / "Proofs").mkdir()
        (self.project / "Proofs/Base.lean").write_text("def baseValue : Nat := 1\n", encoding="utf-8")
        (self.project / "Proofs/Middle.lean").write_text(
            "import Proofs.Base\ndef middleValue : Nat := baseValue\n", encoding="utf-8"
        )
        (self.project / "Proofs.lean").write_text(
            "import Proofs.Middle\ntheorem result : middleValue = 1 := rfl\n", encoding="utf-8"
        )
        subprocess.run(
            [LAKE, "build"],
            cwd=self.project,
            env=verify.lake_environment(self.config),
            capture_output=True,
            check=True,
        )
        library.git(self.project, "add", ".")
        library.git(self.project, "commit", "-qm", "Baseline")
        self.base = library.clean_revision(self.project)
        entries = []
        for i in ("one", "two", "new"):
            text = "The value equals one." if i != "new" else "Every number equals itself."
            (self.articles / (i + ".tex")).write_text(text, encoding="utf-8")
            entries.append({"id": i, "sources": [{"id": "claim", "path": i + ".tex"}]})
        (self.articles / "papers.json").write_text(json.dumps(entries), encoding="utf-8")
        library.git(self.articles, "add", ".")
        library.git(self.articles, "commit", "-qm", "Papers")
        self.roles = []
        self.action = "ok"

    def agent(self, config, project, role, evidence, prompt):
        self.roles.append(role)
        if role == "author":
            if self.action == "new":
                with (project / "Proofs.lean").open("a") as f:
                    f.write("theorem reflNat (n : Nat) : n = n := rfl\n")
            else:
                (project / "Proofs/Base.lean").write_text("def baseValue (n : Nat) : Nat := n\n", encoding="utf-8")
                (project / "Proofs/Middle.lean").write_text(
                    "import Proofs.Base\ndef middleValue : Nat := baseValue 1\n", encoding="utf-8"
                )
            return "Library code updated."
        art = json.loads((evidence.parent / "sources.json").read_text(encoding="utf-8"))[0]
        name = "reflNat" if "Every number" in art["text"] else "result"
        verdict = "match"
        if self.action == "blocked" or self.action == "block_downstream" and "downstream" in prompt:
            verdict = "blocked"
        elif self.action == "new" and "theorem reflNat" not in (project / "Proofs.lean").read_text(encoding="utf-8"):
            verdict = "revise"
        elif (
            self.action in ("revise", "block_downstream")
            and "(n : Nat)" not in (project / "Proofs/Base.lean").read_text(encoding="utf-8")
        ):
            verdict = "revise"
        return {
            "verdict": verdict,
            "summary": "Fixture checks the conclusion and its hypotheses.",
            "context_only": [],
            "unmatched": [],
            "matches": [
                {
                    "source_id": art["id"],
                    "module": "Proofs",
                    "declaration": name,
                    "source_excerpt": "",
                    "explanation": "Equality follows from the checked declaration.",
                }
            ],
        }

    def add(self, key):
        job = contributions.request(self.config, manifest="papers.json", selection=key)
        return contributions.run(self.config, job["id"], self.agent)

    def test_defers_downstream_until_primary_passes_and_compares_each_articles_last_review(self):
        one, = self.add("one")["annotations"]
        two, = self.add("two")["annotations"]
        job = contributions.request(self.config, annotation=one, feedback="Generalize the shared helper")
        reviews = []
        contexts = {}

        def reviewer(config, project, role, evidence, prompt):
            number = int(evidence.parents[1 if role == "matcher" else 0].name.removeprefix("round-"))
            if role == "author" and number == 2:
                self.assertIn("Primary finding", prompt)
            if role == "author" and number == 3:
                with (project / "Proofs.lean").open("a", encoding="utf-8", newline="") as source:
                    source.write("-- review revision\n")
            result = self.agent(config, project, role, evidence, prompt)
            if role == "author":
                return result
            key = evidence.parent.name
            reviews.append((number, key))
            snapshot = evidence.parent / "previous-review.json"
            self.assertIn(str(snapshot), prompt)
            contexts[number, key] = json.loads(snapshot.read_bytes())
            if key == one and number <= 2:
                return {**result, "verdict": "blocked" if number == 2 else "revise", "summary": "Primary finding"}
            if key == two and number == 3:
                return {**result, "verdict": "revise", "summary": "Earlier article finding"}
            return result

        set_status = contributions.status

        def interrupt_after_primary(path, stage, **fields):
            if stage == "revise":
                raise KeyboardInterrupt
            return set_status(path, stage, **fields)

        with patch.object(contributions, "status", interrupt_after_primary), self.assertRaises(KeyboardInterrupt):
            contributions.run(self.config, job["id"], reviewer)
        state = contributions.run(self.config, job["id"], reviewer)
        self.assertEqual(state["status"], "blocked")
        directory = contributions.directory(self.config, job["id"])
        activity = contributions.activity(directory)
        self.assertEqual([r["verdict"] for r in activity["reviews"]], ["blocked", "deferred"])
        self.assertEqual(set(contributions.docs(self.config)), {one, two})
        final = contributions.run(self.config, job["id"], reviewer, clarification="Use the original hypotheses.")
        self.assertEqual(final["status"], "published")
        self.assertEqual(len(final["annotations"]), 2)
        self.assertEqual(reviews, [(1, one), (2, one), (3, one), (3, two), (4, one), (4, two)])
        self.assertEqual(contexts[1, one]["published_revision"], self.base)
        self.assertEqual(contexts[2, one]["assessment"]["summary"], "Primary finding")
        self.assertEqual(contexts[2, one]["draft_file_changes"]["modified"], ["Proofs/Base.lean", "Proofs/Middle.lean"])
        self.assertEqual(contexts[3, one]["previous_round"], 2)
        self.assertEqual(contexts[3, one]["draft_file_changes"]["modified"], ["Proofs.lean"])
        self.assertEqual(contexts[3, two]["published_revision"], self.base)
        self.assertEqual(contexts[4, two]["assessment"]["summary"], "Earlier article finding")
        self.assertEqual(contexts[4, two]["draft_file_changes"], {"added": [], "removed": [], "modified": []})

    def test_index_resolves_imports_across_packages_with_the_same_prefix(self):
        helper = self.project.parent / "helper"
        (helper / "Proofs").mkdir(parents=True)
        (helper / ".gitignore").write_text(".lake/\n", encoding="utf-8")
        (helper / "lakefile.toml").write_text(
            'name = "helper"\n[[lean_lib]]\nname = "Helper"\nroots = []\nglobs = ["Proofs.Support"]\n', encoding="utf-8"
        )
        (helper / "Proofs/Support.lean").write_text("def importedValue : Nat := 1\n", encoding="utf-8")
        library.git(helper, "init", "-q")
        library.git(helper, "add", ".")
        library.git(helper, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "Helper")
        revision = library.clean_revision(helper)
        (self.project / "lakefile.toml").write_text(
            'name = "fixture"\ndefaultTargets = ["Proofs"]\n[[lean_lib]]\nname = "Proofs"\n'
            'roots = []\nglobs = ["Proofs", "Proofs.Base", "Proofs.Middle"]\n'
            f'\n[[require]]\nname = "helper"\ngit = "../helper"\nrev = "{revision}"\n', encoding="utf-8"
        )
        (self.project / "Proofs.lean").write_text(
            "import Proofs.Middle\nimport Proofs.Support\ntheorem result : middleValue = importedValue := rfl\n", encoding="utf-8"
        )
        subprocess.run([LAKE, "update"], cwd=self.project, env=verify.lake_environment(self.config),
                       capture_output=True, check=True)
        library.git(self.project, "add", ".")
        library.git(self.project, "commit", "-qm", "Use dependency under shared prefix")
        indexed = library_index.prepare(self.config)
        self.assertEqual(indexed["modules"], 3)
        explorer = library_index.browse(self.config["state_dir"], self.config["database"], self.config["library"],
                                        module="Proofs", declaration="result", explorer=True)
        self.assertIn({"name": "importedValue", "module": "Proofs.Support"}, explorer["node"]["dependencies"])
        current = library_index.current_declaration(self.config["state_dir"], self.config["library"],
                                                    indexed["revision"], "Proofs.Support", "importedValue")
        self.assertEqual(current, {"revision": indexed["revision"], "module": "Proofs.Support",
                                   "declaration": "importedValue"})
        evidence = self.project.parent / "audit"
        evidence.mkdir()
        audit = verify.audit(self.config, self.project, evidence, [{"module": "Proofs", "declaration": "result"}],
                             check_origins=True)
        self.assertTrue(audit["passed"], audit["error"])

    def test_audit_builds_a_cited_dependency_outside_the_default_import_graph(self):
        upstream = self.project.parent / "Upstream"
        upstream.mkdir()
        (upstream / "lean-toolchain").write_bytes((self.project / "lean-toolchain").read_bytes())
        (upstream / "lakefile.toml").write_text('name = "Upstream"\n[[lean_lib]]\nname = "Upstream"\n', encoding="utf-8")
        (upstream / "Upstream.lean").write_text("theorem upstreamOne : (1 : Nat) = 1 := rfl\n", encoding="utf-8")
        with (self.project / "lakefile.toml").open("a") as config:
            config.write('\n[[require]]\nname = "Upstream"\npath = "../Upstream"\n')
        subprocess.run([LAKE, "update"], cwd=self.project, capture_output=True, check=True)
        evidence = self.project.parent / "audit"
        evidence.mkdir()
        self.assertFalse((upstream / ".lake/build/lib/lean/Upstream.olean").exists())
        audit = verify.audit(self.config, self.project, evidence,
                             [{"module": "Upstream", "declaration": "upstreamOne"}], check_origins=True)
        self.assertTrue(audit["passed"], audit)
        self.assertEqual(audit["build_modules"], ["Upstream"])
        self.assertEqual(audit["declaration_modules"], {"upstreamOne": "Upstream"})

    def test_upstream_review_checks_and_publishes_only_after_explicit_action(self):
        obsolete = Path("Proofs/Obsolete.lean")
        (self.project / obsolete).write_text("def obsoleteValue : Nat := 0\n", encoding="utf-8")
        library.git(self.project, "add", str(obsolete))
        library.git(self.project, "commit", "-qm", "Add an unused module")
        self.base = library.clean_revision(self.project)
        original = self.add("one")["annotations"][0]
        upstream = self.project.parent / "Upstream"
        upstream.mkdir()
        library.git(upstream, "init", "-q")
        library.git(upstream, "config", "user.name", "Test")
        library.git(upstream, "config", "user.email", "test@localhost")
        library.git(upstream, "remote", "add", "origin", str(upstream))
        (upstream / "lean-toolchain").write_bytes((self.project / "lean-toolchain").read_bytes())
        (upstream / "lakefile.toml").write_text('name = "Upstream"\ndefaultTargets = ["Upstream"]\n[[lean_lib]]\nname = "Upstream"\n', encoding="utf-8")
        (upstream / ".gitignore").write_text(".lake/\n", encoding="utf-8")
        (upstream / "Upstream.lean").write_text("theorem upstreamOne : (1 : Nat) = 1 := rfl\n", encoding="utf-8")
        library.git(upstream, "add", ".")
        library.git(upstream, "commit", "-qm", "New upstream theorem")
        pin = library.clean_revision(upstream)
        self.config["reference_libraries"] = {"fixture-upstream": str(upstream)}
        identity = library_updates.request(self.config, "reference:fixture-upstream")["id"]

        def run(action, **kwargs):
            return library_updates.run(self.config, identity, action, agent=worker, **kwargs)

        def worker(config, project, role, evidence, prompt):
            if role == "discovery":
                artifact = json.loads((evidence.parent / "inventory.local.json").read_bytes())[0]["artifact"]
                self.assertEqual(artifact, "A01")
                report = {"summary": "A directly reusable result.", "coverage": [
                    {"artifact": artifact, "source_id": "claim", "status": "candidates", "reason": "Same equality."}
                ], "candidates": [{"id": "one", "artifact": artifact, "source_id": "claim",
                                    "local_module": "Proofs", "local_declaration": "result",
                                    "external_module": "Upstream", "external_declaration": "upstreamOne",
                                    "relationship": "equivalence", "statement": "The two equalities reduce to 1 = 1.",
                                    "reason": "The local value reduces to one.", "obstacles": "No additional hypotheses."}]}
                evidence.mkdir()
                (evidence / "response.json").write_text(json.dumps(report), encoding="utf-8")
                return report
            if role == "author" and evidence.name == "pins":
                with (project / "lakefile.toml").open("a") as output:
                    output.write(f'\n[[require]]\nname = "Upstream"\ngit = {json.dumps(str(upstream))}\nrev = "{pin}"\n')
                update = subprocess.run([LAKE, "update"], cwd=project, env=verify.lake_environment(config),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                self.assertEqual(update.returncode, 0, update.stdout.decode("utf-8", errors="replace"))
                return "Pinned the upstream."
            if role == "author" and evidence.name == "compatibility-repair":
                self.fail((evidence.parent / "pins-only-build/build.log").read_text(encoding="utf-8", errors="replace"))
            if role == "author" and evidence.name == "adoption":
                self.assertTrue(json.loads((evidence.parent / "pins-only-build/build.json").read_bytes())["passed"])
                (project / "Proofs.lean").write_text("import Proofs.Middle\nimport Upstream\n", encoding="utf-8")
                (project / obsolete).unlink()
                return "The shared project imports the upstream theorem directly."
            result = self.agent(config, project, role, evidence, prompt)
            result["matches"][0].update(module="Upstream", declaration="upstreamOne")
            return result

        self.assertEqual(run("check")["candidate_pin"], pin)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            run("publish")
        with patch.object(library_updates, "complete_discovery", side_effect=ValueError("Interrupted validation")):
            with self.assertRaisesRegex(ValueError, "Interrupted validation"):
                run("discover")
        self.assertEqual(run("recover")["status"], "discovered")
        recovered = library_updates.view(library_updates.directory(self.config, identity))["discovery"]
        self.assertTrue(recovered["recovered"])
        self.assertEqual(recovered["candidates"][0]["artifact"], original)

        def interrupt_match(config, project, role, evidence, prompt):
            if role == "matcher":
                self.assertEqual(config["read_only_lean_tools"], ["lean_local_search"])
                raise LeanWorkerMemoryError("Worker reached its memory limit during review")
            return worker(config, project, role, evidence, prompt)

        with self.assertRaises(LeanWorkerMemoryError):
            library_updates.run(self.config, identity, "prepare", selection=["one"], agent=interrupt_match)
        interrupted_review = library_updates.view(library_updates.directory(self.config, identity))
        self.assertTrue(interrupted_review["interrupted"])
        self.assertIn("memory limit", interrupted_review["detail"])
        with patch.object(library_index, "index_checkout", side_effect=SystemExit("Worker stopped")):
            with self.assertRaises(SystemExit):
                run("prepare", selection=["one"])
        interrupted = library_updates.view(library_updates.directory(self.config, identity))
        self.assertTrue(interrupted["interrupted"])
        self.assertEqual(interrupted["checked"], 1)
        ready = library_updates.run(
            self.config, identity, "prepare", selection=["one"],
            agent=lambda *args: self.fail("Resuming must reuse the checked build and completed review"),
        )
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["checked"], 1)
        self.assertTrue(ready["axiom_check"]["passed"])
        self.assertEqual(library.clean_revision(self.project), self.base)
        self.assertEqual(len(library.inventory(self.config["database"])), 1)
        with patch.object(contributions, "finish", side_effect=RuntimeError("Publication interrupted")):
            with self.assertRaisesRegex(RuntimeError, "Publication interrupted"):
                run("publish")
        self.assertEqual(library.clean_revision(self.project), self.base)
        self.assertTrue((self.project / ".lake").is_dir())
        self.assertFalse(is_link(self.project / ".lake"))
        with patch.object(contributions, "finish", side_effect=SystemExit("Stopped after swapping the cache")):
            with self.assertRaises(SystemExit):
                run("publish")
        self.assertEqual(library.clean_revision(self.project), self.base)
        self.assertEqual(library.published_revision(self.config["database"], self.config["library"]), self.base)
        self.assertTrue(is_link(self.project / ".lake"))
        published = library_updates.recover_publication(self.config)
        self.assertEqual(published["revision"], ready["checked_revision"])
        self.assertEqual(run("publish")["revision"], published["revision"])
        self.assertEqual(library.clean_revision(self.project), published["revision"])
        self.assertEqual(library.pinned_dependencies(self.project), ["Upstream"])
        self.assertFalse((self.project / obsolete).exists())
        old = library.annotations(self.config["database"], identity=original)
        successor = library.annotations(self.config["database"], identity=published["annotations"][0])
        self.assertEqual(old["correspondence"]["matches"][0]["declaration"], "result")
        self.assertEqual(successor["correspondence"]["matches"][0]["declaration"], "upstreamOne")
        self.assertIn("Upstream", successor["dependency_sources"])
        self.assertEqual(successor["human_review"], "pending")
        next_check = library_updates.request(self.config, "reference:fixture-upstream")["id"]
        self.assertEqual(library_updates.run(self.config, next_check, "check")["status"], "up_to_date")

    def test_recovers_portable_exports_after_the_catalog_commit(self):
        self.action = "new"
        job = contributions.request(self.config, manifest="papers.json", selection="new")
        with patch.object(library, "archive_catalog_entry", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                contributions.run(self.config, job["id"], self.agent)

        (row,) = library.inventory(self.config["database"], current_only=True)
        self.assertEqual(row["revision"], library.clean_revision(self.project))
        ref = "refs/autoformalizer/annotations/" + row["id"]
        self.assertFalse(library.git(self.articles, "for-each-ref", ref))
        resumed = contributions.recover_publication(self.config)
        self.assertEqual(resumed["status"], "published")
        self.assertEqual(resumed["annotations"], [row["id"]])
        self.assertTrue(library.git(self.articles, "for-each-ref", ref))
        self.assertIsNone(contributions.recover_publication(self.config))

    def test_filter_cannot_change_the_checked_statement_on_publication(self):
        (self.project / ".gitattributes").write_text("Proofs.lean filter=fixture-format\n", encoding="utf-8")
        library.git(self.project, "config", "filter.fixture-format.clean", "sed 's/: n = n := rfl/: 0 = 0 := rfl/'")
        library.git(self.project, "add", ".gitattributes")
        library.git(self.project, "commit", "-qm", "Register format filter")
        baseline = library.clean_revision(self.project)
        self.action = "new"
        job = contributions.request(self.config, manifest="papers.json", selection="new")
        with self.assertRaisesRegex(ValueError, "committed build input differs from the checked bytes: Proofs.lean"):
            contributions.run(self.config, job["id"], self.agent)
        self.assertEqual(library.clean_revision(self.project), baseline)
        self.assertEqual(library.inventory(self.config["database"]), [])

    def test_failed_build_reads_only_the_log_tail(self):
        self.config["max_rounds"] = 1
        job = contributions.request(self.config, manifest="papers.json", selection="one")

        def failed_build(config, project, rounddir, **options):
            with (rounddir / "build.log").open("wb") as log:
                log.seek(512 * 1024 * 1024)
                log.write(b"\nLean failed to build the contribution\n")
            return {"passed": False}

        read_text = Path.read_text

        def avoid_full_log_read(path, *args, **kwargs):
            self.assertNotEqual(path.name, "build.log")
            return read_text(path, *args, **kwargs)

        with patch.object(verify, "build", side_effect=failed_build), patch.object(Path, "read_text", avoid_full_log_read):
            result = contributions.run(self.config, job["id"], self.agent)
        self.assertEqual(result["status"], "revise")
        self.assertTrue(result["feedback"].endswith("Lean failed to build the contribution\n"))
        self.assertLessEqual(len(result["feedback"]), 6000)

    def test_lakefile_comments_and_new_targets_reuse_existing_module_snapshots(self):
        premise = self.project / "Proofs/Base.lean"
        premise.write_text(premise.read_text(encoding="utf-8") + "theorem baseTruth : True := trivial\n", encoding="utf-8")
        caller = self.project / "Proofs.lean"
        caller.write_text(caller.read_text(encoding="utf-8") + "theorem inheritedTruth : True := baseTruth\n", encoding="utf-8")
        library.git(self.project, "add", "Proofs/Base.lean", "Proofs.lean")
        library.git(self.project, "commit", "-qm", "Add a transitive proof dependency")
        baseline = library_index.prepare(self.config)
        path = self.project / "lakefile.toml"
        with path.open("a") as stream:
            stream.write("\n# Only a comment\n")
        library.git(self.project, "add", "lakefile.toml")
        library.git(self.project, "commit", "-qm", "Document the Lake config")
        commented = library_index.prepare(self.config)
        self.assertEqual(commented["rebuilt"], 0)
        path.write_text(path.read_text(encoding="utf-8").replace('["Proofs"]', '["Proofs", "Extra"]') + '\n[[lean_lib]]\nname = "Extra"\n', encoding="utf-8")
        (self.project / "Extra.lean").write_text("theorem auxiliary : True := trivial\n", encoding="utf-8")
        library.git(self.project, "add", "lakefile.toml", "Extra.lean")
        library.git(self.project, "commit", "-qm", "Add an independent target")
        additive = library_index.prepare(self.config)
        self.assertEqual((additive["modules"], additive["rebuilt"]), (baseline["modules"] + 1, 1))
        premise.write_text(premise.read_text(encoding="utf-8").replace("theorem baseTruth : True := trivial", "axiom baseTruth : True"), encoding="utf-8")
        library.git(self.project, "add", "Proofs/Base.lean")
        library.git(self.project, "commit", "-qm", "Change the transitive proof dependency")
        updated = library_index.prepare(self.config)
        self.assertGreater(updated["rebuilt"], 1)
        args = (self.config["state_dir"], self.config["database"], self.config["library"])
        old = library_index.browse(*args, revision=baseline["revision"], module="Proofs", declaration="inheritedTruth")
        now = library_index.browse(*args, module="Proofs", declaration="inheritedTruth")
        self.assertEqual(old["node"]["axioms"], [])
        self.assertEqual(now["node"]["axioms"], ["baseTruth"])

    def test_annotation_reads_indexed_source_in_a_lean_configured_library(self):
        (self.project / "lakefile.toml").unlink()
        (self.project / "lakefile.lean").write_text(
            'import Lake\nopen Lake DSL\n'
            'package fixture where\n  srcDir := "theories"\n'
            '@[default_target]\nlean_lib Proofs where\n  srcDir := "main"\n', encoding="utf-8"
        )
        source = self.project / "theories/main"
        source.mkdir(parents=True)
        (self.project / "Proofs.lean").rename(source / "Proofs.lean")
        (self.project / "Proofs").rename(source / "Proofs")
        (self.project / "notes").mkdir()
        (self.project / "notes/Proofs.lean").write_text("-- A note with the same path suffix\n", encoding="utf-8")
        library.git(self.project, "add", "-A")
        library.git(self.project, "commit", "-qm", "Configure the library source roots")
        (identity,) = self.add("one")["annotations"]
        doc = library.annotations(self.config["database"], identity=identity)
        with self.assertRaisesRegex(ValueError, "no unique source module"):
            library.declaration_source(self.config["library"], doc, "Proofs", "result")
        source = library.declaration_source(
            self.config["library"], doc, "Proofs", "result", state=self.config["state_dir"])
        self.assertEqual(source["path"], "theories/main/Proofs.lean")
        self.assertIn("theorem result", source["source"])
        archive = self.project.parent / "lean-configured.zip"
        releases.export(self.config, [identity], archive, check=True)
        with ZipFile(archive) as release:
            self.assertNotIn("lean/lakefile.lean", release.namelist())
            self.assertIn("lean/theories/main/Proofs.lean", release.namelist())

    def test_direct_reannotation_keeps_one_current_context_only_article(self):
        (self.articles / "one.tex").write_text("Introductory heading.", encoding="utf-8")
        library.git(self.articles, "add", "one.tex")
        library.git(self.articles, "commit", "-qm", "Heading")

        def matcher(*args):
            return {"verdict": "match", "summary": "Heading only.", "matches": [], "unmatched": [],
                    "context_only": [{"source_id": "claim", "reason": "Expository heading."}]}

        first = library.annotate(self.config, "papers.json", "one", agent=matcher)["annotation"]
        catalog.record_human_review(self.config["database"], first, "approve", "Reviewer", "Heading checked")
        with catalog.database(self.config["database"]) as db:
            saved = db.execute("SELECT document FROM article_annotations WHERE id=?", (first,)).fetchone()[0]
        duplicate = json.loads(saved)
        duplicate["matcher"]["prompt_sha256"] = "legacy duplicate"
        legacy = library.publish(self.config["database"], duplicate, "retained legacy review")
        second = library.annotate(self.config, "papers.json", "one", agent=matcher)["annotation"]
        self.assertNotEqual(first, second)
        current = contributions.docs(self.config)
        self.assertEqual(list(current), [second])
        self.assertEqual(current[second]["revision_of"], legacy)
        self.assertEqual({edge["previous"] for edge in current[second]["history"]}, {first, legacy})
        self.assertEqual(current[second]["human_review"], "pending")
        self.assertEqual(library.annotations(self.config["database"], identity=first)["human_review"], "approve")
        job = contributions.request(self.config, manifest="papers.json", selection="one")
        self.assertEqual(contributions.run(self.config, job["id"], matcher)["status"], "published")
        (newest,) = contributions.docs(self.config).values()
        self.assertEqual(newest["revision_of"], second)

    def test_release_pins_revised_paper_and_slices_the_checked_library(self):
        (self.project / "Proofs/Unrelated.lean").write_text("def anotherProject : Nat := 2\n", encoding="utf-8")
        (self.project / "PrivateTopic.lean").write_text("def privateTopic : Nat := 3\n", encoding="utf-8")
        lakefile = self.project / "lakefile.toml"
        lakefile.write_text(lakefile.read_text(encoding="utf-8").replace('["Proofs"]', '["Proofs", "PrivateTopic"]')
                            + '\n[[lean_lib]]\nname = "PrivateTopic"\n', encoding="utf-8")
        library.git(self.project, "add", ".")
        library.git(self.project, "commit", "-qm", "Add unrelated module")
        first = library.annotate(self.config, "papers.json", "one", agent=self.agent)["annotation"]
        catalog.record_human_review(self.config["database"], first, "approve", "Local reviewer", "private note")

        edited = b"The value equals one.\r\n"
        (self.articles / "one.tex").write_bytes(edited)
        (self.articles / "context.tex").write_text("A new introductory passage.", encoding="utf-8")
        manifest = self.articles / "papers.json"
        selections = json.loads(manifest.read_bytes())
        selections[0]["sources"].append({"id": "context", "path": "context.tex"})
        manifest.write_text(json.dumps(selections), encoding="utf-8")
        library.git(self.articles, "add", ".")
        library.git(self.articles, "commit", "-qm", "Address the referee")

        def review(*args):
            report = self.agent(*args)
            report["context_only"] = [{"source_id": "context", "reason": "Introduction."}]
            return report

        current = library.annotate(self.config, "papers.json", "one", agent=review)["annotation"]
        (newest,) = contributions.docs(self.config).values()
        self.assertEqual(newest["id"], current)
        self.assertEqual(newest["revision_of"], first)

        (self.project / "Proofs/Base.lean").write_text("def baseValue : Nat := 2\n", encoding="utf-8")
        library.git(self.project, "commit", "-qam", "Advance beyond the checked library")
        destination = self.project.parent / "paper.zip"
        release = releases.export(self.config, [first, current], destination, check=True)
        self.assertTrue(release["bundle_axiom_audit"]["passed"])
        self.assertEqual(set(release["local_modules"]), {"Proofs", "Proofs.Base", "Proofs.Middle"})
        with ZipFile(destination) as archive:
            self.assertNotIn("lean/Proofs/Unrelated.lean", archive.namelist())
            scoped = archive.read("lean/lakefile.toml").decode()
            self.assertNotIn("PrivateTopic", scoped)
            self.assertEqual(tomllib.loads(scoped)["defaultTargets"], ["Proofs"])
            self.assertEqual(archive.read("lean/Proofs/Base.lean"), library.blob(self.project, self.base, "Proofs/Base.lean"))
            self.assertEqual(archive.read(f"paper/{current}/one.tex"), edited)
            self.assertEqual(archive.read(f"paper/{first}/one.tex"), b"The value equals one.")
            pinned = json.loads(archive.read(f"correspondence/{first}.json"))
            self.assertEqual(pinned["human_review"], "approve")
            self.assertNotIn("human_reviews", pinned)
            self.assertNotIn("history", pinned)
        with self.assertRaisesRegex(ValueError, "new release archive"):
            releases.export(self.config, [first], destination)

    def test_vendored_package_round_trips_as_a_reader_companion(self):
        vendor = self.project / "vendor/fixture"
        vendor.mkdir(parents=True)
        (vendor / "lakefile.toml").write_text('name = "helper"\n[[lean_lib]]\nname = "Helper"\n', encoding="utf-8")
        (vendor / "Helper.lean").write_text("def vendoredValue : Nat := 1\n", encoding="utf-8")
        with (self.project / "lakefile.toml").open("a") as f:
            f.write('\n[[require]]\nname = "helper"\npath = "vendor/fixture"\n')
        (self.project / "Proofs/Base.lean").write_text("import Helper\ndef baseValue := vendoredValue\n", encoding="utf-8")
        subprocess.run([LAKE, "update"], cwd=self.project, capture_output=True, check=True)
        library.git(self.project, "add", ".")
        library.git(self.project, "commit", "-qm", "Use an in-tree Lean dependency")
        identity = library.annotate(self.config, "papers.json", "one", agent=self.agent)["annotation"]
        bundle = self.project.parent / "paper.bundle"
        releases.export(self.config, [identity], bundle, companion=True)
        clone = self.project.parent / "reader"
        subprocess.run(["git", "clone", "--quiet", str(bundle), str(clone)], check=True)
        self.assertFalse((clone / ".lake").exists())
        self.assertEqual(releases.portable.validate(clone)["articles"], 1)
        self.assertEqual((clone / "vendor/fixture/Helper.lean").read_bytes(), (vendor / "Helper.lean").read_bytes())
        self.assertEqual((clone / "paper" / identity / "one.tex").read_bytes(), (self.articles / "one.tex").read_bytes())
        subprocess.run([LAKE, "build"], cwd=clone, check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "network Git URL"):
            manifest = self.project / "lake-manifest.json"
            pins = json.loads(manifest.read_bytes())
            pins["packages"][0].update(type="git", url="../sibling", rev="0" * 40)
            manifest.write_text(json.dumps(pins), encoding="utf-8")
            library.git(self.project, "commit", "-qam", "Use a machine-local Git pin")
            stage = self.project.parent / "stage"
            stage.mkdir()
            releases.stage_modules(self.config, self.project, library.clean_revision(self.project), stage, set(), ())

    def test_shared_library_reroutes_successors_to_their_manuscript_repositories(self):
        original = library.annotate(self.config, "papers.json", "one", agent=self.agent)["annotation"]
        shared = self.articles.parent / "Collaborators"
        shared.mkdir()
        library.git(shared, "init", "-q")
        library.git(shared, "config", "user.name", "Test")
        library.git(shared, "config", "user.email", "test@localhost")
        (shared / "one.tex").write_text("The same result in the shared manuscript.", encoding="utf-8")
        (shared / "papers.json").write_text((self.articles / "papers.json").read_text(encoding="utf-8"), encoding="utf-8")
        library.git(shared, "add", ".")
        library.git(shared, "commit", "-qm", "Shared manuscript")
        self.config["library"]["articles"] = {"private": str(self.articles), "cellular": str(shared)}
        with self.assertRaisesRegex(ValueError, "Choose an article repository"):
            contributions.request(self.config, manifest="papers.json", selection="one", preview=True)
        own = library.annotate(self.config, "papers.json", "one", agent=self.agent, repository="private")["annotation"]
        self.assertEqual(library.annotations(self.config["database"], identity=own)["revision_of"], original)
        job = contributions.request(self.config, manifest="papers.json", selection="one", repository="cellular")
        (other,) = contributions.run(self.config, job["id"], self.agent)["annotations"]
        self.assertEqual(set(contributions.docs(self.config)), {own, other})
        with self.assertRaisesRegex(ValueError, "one registered article repository"):
            releases.export(self.config, [own, other], shared.parent / "combined.zip")
        with self.assertRaisesRegex(ValueError, "different article repository"):
            releases.export(self.config, [own], shared.parent / "wrong-scope.zip", repository="cellular")

        self.action = "revise"
        job = contributions.request(self.config, annotation=other, feedback="Generalize the shared helper.")
        # Losing a repository binding must stop publication before the private Lean head moves.
        one_binding = {**self.config, "library": {**self.config["library"], "articles": {"cellular": str(shared)}}}
        with self.assertRaisesRegex(ValueError, "Register the owning article repository"):
            contributions.run(one_binding, job["id"], self.agent)
        self.assertEqual(library.clean_revision(self.project), self.base)
        self.assertEqual(set(contributions.docs(self.config)), {own, other})

        result = contributions.run(self.config, job["id"], self.agent)
        self.assertEqual(result["status"], "published")
        self.assertEqual(len(result["annotations"]), 2)
        for identity in result["annotations"]:
            checked = library.annotations(self.config["database"], identity=identity)
            repo, wrong = (shared, self.articles) if checked["article"]["repository"] == "cellular" else (self.articles, shared)
            ref = "refs/autoformalizer/annotations/" + identity
            portable = json.loads(library.git(repo, "show", ref + ":annotations/by-id/" + identity + ".json"))
            self.assertEqual(portable["article"], checked["article"])
            self.assertFalse(library.git(wrong, "for-each-ref", ref))
        self.assertEqual((shared / "one.tex").read_text(encoding="utf-8"), "The same result in the shared manuscript.")

    def test_shared_search_reuse_revision_and_atomic_recovery(self):
        first, second = self.add("one"), self.add("two")
        one, two = first["annotations"][0], second["annotations"][0]
        self.assertEqual(first["revision"], self.base)
        self.assertEqual(second["revision"], self.base)
        self.assertNotIn("author", self.roles)
        args = (self.config["state_dir"], self.config["database"], self.config["library"])
        unused = library_index.browse(*args, module="Proofs.Base", declaration="baseValue")["node"]
        self.assertFalse(unused["citations"])
        self.assertIn("middleValue", {x["name"] for x in unused["callers"]})
        self.assertIn("def baseValue", unused["excerpt"])
        theorem = library_index.browse(*args, module="Proofs", declaration="result")["node"]
        self.assertEqual({r["id"] for r in theorem["citations"]}, {one, two})
        catalog.record_pair_review(
            self.config["database"],
            one,
            "claim",
            "Proofs",
            "result",
            "approve",
            "Example",
            "Checked both sides",
        )
        self.assertFalse(library.annotations(self.config["database"], identity=two)["pair_reviews"])
        self.action = "block_downstream"
        job = contributions.request(
            self.config, annotation=one, feedback="Generalize baseValue and repair users"
        )
        failure = contributions.run(self.config, job["id"], self.agent)
        self.assertEqual(failure["status"], "blocked")
        self.assertEqual(library.clean_revision(self.project), self.base)
        self.assertEqual(len(library.inventory(self.config["database"], current_only=True)), 2)
        self.action = "revise"
        git = library.git

        def interrupt_after_fast_forward(repo, *args):
            output = git(repo, *args)
            if repo == self.project and args[0] == "merge":
                raise RuntimeError("Interrupted after fast-forward but before catalog commit")
            return output

        with patch.object(library, "git", interrupt_after_fast_forward), self.assertRaises(RuntimeError):
            contributions.run(self.config, job["id"], self.agent)
        self.assertNotEqual(library.clean_revision(self.project), self.base)
        self.assertEqual(
            library.published_revision(self.config["database"], self.config["library"]), self.base
        )
        self.assertEqual(library_index.browse(*args)["revision"], self.base)
        self.assertEqual(
            {r["id"] for r in library.inventory(self.config["database"], current_only=True)}, {one, two}
        )
        result = contributions.recover_publication(self.config)
        self.assertEqual(result["status"], "published")
        self.assertEqual(len(result["annotations"]), 2)
        self.assertEqual(library.clean_revision(self.project), result["revision"])
        self.assertNotEqual(result["revision"], self.base)
        self.assertIn(
            "def baseValue :",
            library_index.browse(*args, revision=self.base, module="Proofs.Base", declaration="baseValue")[
                "node"
            ]["source"],
        )
        latest = library_index.browse(*args, module="Proofs.Base", declaration="baseValue")["node"]
        self.assertIn("baseValue (n : Nat)", latest["source"])
        self.assertTrue(
            all(
                not library.annotations(self.config["database"], identity=i)["pair_reviews"]
                for i in result["annotations"]
            )
        )
        self.assertEqual(
            contributions.run(self.config, job["id"], self.agent)["annotations"], result["annotations"]
        )
        self.assertEqual(library_index.prepare(self.config)["rebuilt"], 0)
        import shutil

        shutil.rmtree(self.project / ".lake")
        self.assertIn(
            "def baseValue :",
            library_index.browse(*args, revision=self.base, module="Proofs.Base", declaration="baseValue")[
                "node"
            ]["source"],
        )

    def test_dashboard_intake_partial_and_exported_pair_decision(self):
        def get(path, body=None):
            request = Request(
                url + path,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Origin": url, "Content-Type": "application/json"},
            )
            with urlopen(request, timeout=15) as response:
                return json.load(response)

        run = contributions.run

        def matcher(config, project, role, evidence, prompt):
            report = self.agent(config, project, role, evidence, prompt)
            match = report["matches"][0]
            report["matches"] = [dict(match, source_excerpt=quote) for quote in ("The value", "equals one.")]
            return report

        with (
            dashboard.make_server(
                self.config["state_dir"], self.config["database"], 0, self.config["library"]
            ) as server,
            patch.object(app, "configuration", return_value=dict(self.config)),
            patch.object(contributions, "run", side_effect=lambda c, i, **kw: run(c, i, matcher, **kw)),
        ):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = "http://127.0.0.1:" + str(server.server_port)
                self.assertEqual(get("/api/library/index")["status"], "idle")
                self.assertEqual(get("/api/library/index", {})["status"], "running")
                limit = time.monotonic() + 2 * self.config["build_timeout_seconds"]
                while time.monotonic() < limit:
                    shared = get("/api/library/index")
                    if shared["status"] != "running":
                        break
                    time.sleep(0.1)
                self.assertEqual(shared["status"], "complete", shared)
                self.assertEqual(shared["revision"], self.base)
                self.assertGreater(shared["declarations"], 0)
                payload = {"manifest": "papers.json", "selection": "one"}
                self.assertEqual(
                    get("/api/contributions", {**payload, "preview": True})["revision"], self.base
                )
                job = get("/api/contributions", payload)
                route = "/api/contributions/" + job["id"]
                self.assertEqual(
                    get(route + "/partial")["article"]["sources"][0]["text"], "The value equals one."
                )
                deadline = time.monotonic() + 2 * self.config["build_timeout_seconds"]
                while time.monotonic() < deadline:
                    state = get(route)
                    if state["status"] in ("published", "error", "blocked"):
                        break
                    time.sleep(0.1)
                self.assertEqual(state["status"], "published", state)
                identity = state["annotations"][0]
                explorer = "/api/library/explorer?"
                self.assertEqual(get(explorer + "search=middleValue")["total"], 1)
                helper = get(explorer + "module=Proofs.Middle&declaration=middleValue")
                self.assertEqual(helper["revision"], state["revision"])
                self.assertFalse(helper["node"]["citations"])
                self.assertNotIn("source", helper["node"])
                start, end, mod, name = next(s for s in helper["node"]["source_links"] if s[3] == "baseValue")
                self.assertEqual((helper["node"]["excerpt"][start:end], mod, name),
                                 ("baseValue", "Proofs.Base", "baseValue"))
                self.assertIn({"name":"baseValue", "module":"Proofs.Base"}, helper["node"]["dependencies"])
                self.assertIn({"name":"result", "module":"Proofs"}, helper["node"]["callers"])
                root = get(explorer + "revision=" + helper["revision"] + "&module=Proofs&declaration=result")
                self.assertEqual({c["match_index"] for c in root["node"]["citations"]}, {0, 1})
                passage = get("/api/annotations/" + identity + "/passage?match_index=1")
                self.assertEqual((passage["declaration"], passage["excerpt"], passage["text"]),
                                 ("result", "equals one.", "The value equals one."))
                comment = {"module": "Proofs.Middle", "declaration": "middleValue", "revision": state["revision"],
                           "body": "Make the domain visible.", "request_id": "a" * 32}
                saved = get("/api/library/comments", comment)
                self.assertTrue(saved["can_revise"])
                self.assertEqual(saved["comments"][0]["author"], "Local reviewer")
                self.assertEqual(get("/api/library/comments?module=Proofs.Middle&declaration=middleValue&revision="
                                     + state["revision"])["comments"][0]["body"], comment["body"])
                self.assertFalse(get("/api/annotations/" + identity)["pair_reviews"])
                self.assertEqual(len(get("/api/contributions")), 1)
                get(
                    "/api/annotations/" + identity + "/pair-review",
                    {
                        "source_id": "claim",
                        "module": "Proofs",
                        "declaration": "result",
                        "match_index": 1,
                        "decision": "approve",
                        "reviewer": "Fixture",
                        "note": "Checked the equality",
                    },
                )
                exported = json.loads(
                    library.blob(
                        self.articles,
                        "refs/autoformalizer/annotations/" + identity,
                        "annotations/by-id/" + identity + ".json",
                    )
                )
                self.assertEqual(exported["pair_reviews"][-1]["decision"], "approve")
                self.assertEqual(exported["human_review"], "pending")
                self.assertEqual([r["match_index"] for r in exported["pair_reviews"]], [1])
                self.assertEqual(
                    [r["match_index"] for r in get("/api/annotations?declaration=result")], [0, 1]
                )
            finally:
                server.shutdown()
                thread.join()

    def test_rechecks_a_checked_draft_when_another_contribution_advances_the_library(self):
        first = self.add("one")["annotations"][0]
        self.action = "new"
        new_job = contributions.request(self.config, manifest="papers.json", selection="new")
        with (
            patch.object(contributions, "finish", side_effect=RuntimeError("interrupt")),
            self.assertRaises(RuntimeError),
        ):
            contributions.run(self.config, new_job["id"], self.agent)
        self.action = "revise"
        rev = contributions.request(self.config, annotation=first, feedback="Generalize the helper argument")
        middle = contributions.run(self.config, rev["id"], self.agent)
        self.assertEqual(middle["status"], "published")
        self.action = "ok"
        self.roles.clear()
        result = contributions.run(self.config, new_job["id"], self.agent)
        self.assertEqual(result["status"], "published")
        self.assertIn("matcher", self.roles)
        self.assertNotIn("author", self.roles)
        self.assertIn("theorem reflNat", (self.project / "Proofs.lean").read_text(encoding="utf-8"))
        library.git(self.project, "merge-base", "--is-ancestor", middle["revision"], result["revision"])

    def test_adds_missing_mathematics_and_migrates_original_evidence(self):
        self.action = "new"
        result = self.add("new")
        self.assertEqual(result["status"], "published")
        self.assertIn("author", self.roles)
        self.assertIn("theorem reflNat", (self.project / "Proofs.lean").read_text(encoding="utf-8"))
        doc = library.annotations(self.config["database"], identity=result["annotations"][0])
        art = doc["article"]["sources"]
        from autoformalizer.files import project_files

        evidence = doc["verification"] | {
            "build": dict(doc["verification"]["build"], files=project_files(self.project))
        }
        old = catalog.admit(
            self.config["database"],
            run_id="prior",
            project=self.project,
            sources=art,
            correspondence=doc["correspondence"],
            verification=evidence,
            provenance={"matcher_model": "legacy"},
        )
        catalog.record_human_review(
            self.config["database"], old, "request_changes", "Human", "Recheck the earlier wording"
        )
        with catalog.database(self.config["database"]) as db:
            db.execute("UPDATE artifacts SET human_review='pending' WHERE id=?", (old,))
        self.assertEqual(migration.migrate(self.config)["historical_records"], 1)
        self.assertEqual(migration.migrate(self.config)["historical_records"], 1)
        hist = next(r for r in library.inventory(self.config["database"]) if r["historical"])
        past = library.annotations(self.config["database"], identity=hist["id"])
        self.assertEqual(past["human_review"], "pending")
        self.assertEqual(hist["human_review"], "pending")
        self.assertEqual(past["human_reviews"][-1]["decision"], "request_changes")
        self.assertEqual(past["matcher"]["matcher_model"], "legacy")
        archive_ref = "refs/autoformalizer/annotations/" + past["id"]
        portable = json.loads(
            library.blob(self.articles, archive_ref, "annotations/by-id/" + past["id"] + ".json")
        )
        self.assertEqual(portable["human_reviews"], past["human_reviews"])
        self.assertEqual(portable["human_review"], "pending")
        catalog.record_human_review(
            self.config["database"], past["id"], "approve", "New reader", "Checked the statement"
        )
        migration.migrate(self.config)
        self.assertEqual(
            library.annotations(self.config["database"], identity=past["id"])["human_review"], "approve"
        )
        self.assertEqual(
            library.blob(
                self.articles, past["article"]["revision"], past["article"]["sources"][0]["path"]
            ).decode(),
            art[0]["text"],
        )
