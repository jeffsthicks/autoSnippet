import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import agents, app, bridges, catalog, dashboard, verify
from autoformalizer.files import atomic_json, copy_project, project_files, read_request

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/arithmetic/project"
LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


class Obligations(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.request = self.root / "obligations.json"
        self.item = {"id": "bb:identity", "kind": "black_box", "statement": "For every natural number n, n = n.\n"}

    def read(self, items=None):
        atomic_json(self.request, {"obligations": [self.item] if items is None else items})
        return read_request(obligations=[self.request])

    def test_prompt_contract_guidance_follows_frozen_record_kinds(self):
        article = {"id": "article", "text": "Mentions a bridge and a black box."}
        for kinds in ((), ("black_box",), ("bridge",), ("bridge", "black_box", "bridge")):
            records = [article, *[{"id": str(i), "text": "Contract", "kind": kind}
                                  for i, kind in enumerate(kinds)]]
            atomic_json(self.request, records)
            for role in ("author", "matcher"):
                with self.subTest(role=role, kinds=kinds):
                    prompt = agents.prompt(role, sources=self.request, feedback="", project=self.root,
                                           build_report=self.root / "build.json")
                    for kind in ("black_box", "bridge"):
                        self.assertEqual(prompt.count(f"For records of kind `{kind}`"), int(kind in kinds))
                    self.assertNotIn("{{", prompt)

    def test_proof_only_contract_has_no_article_and_preserves_exact_statement(self):
        sources = self.read()
        self.assertEqual(sources[0]["text"], self.item["statement"])
        self.assertEqual(sources[0]["kind"], "black_box")
        self.assertEqual(dashboard.article(sources), [])
        self.assertEqual(dashboard.article([{"id": "article", "text": "Original article."}, *sources])[0]["source_id"], "article")

    def test_malformed_obligations_and_duplicate_source_ids_are_rejected(self):
        for key, value in (("kind", "axiom"), ("statement", " "), ("id", None), ("proof_status", "proved")):
            item = dict(self.item, **{key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.read([item])
        self.read()
        source = self.root / "source.json"
        atomic_json(source, {"statements": [{"id": self.item["id"], "text": "An article"}]})
        with self.assertRaisesRegex(ValueError, "unique"):
            read_request([source], [self.request])

    def reference(self):
        library = self.root / "external"
        copy_project(EXAMPLE, library)
        return library, bridges.library_snapshot(library)

    def bridge_item(self, snapshot):
        return {"id": "bridge:identity", "kind": "bridge", "statement": "Prove the specified transport and both inverse laws.",
                "bridge": {"local": {"module": "Formalization", "declaration": "Example.add_zero"},
                           "external": {"library": "fixture", "revision": snapshot["revision"] or snapshot["files_sha256"],
                                        "module": "Formalization", "declaration": "Example.add_zero"}}}

    def test_bridge_endpoints_and_pinned_revision_survive_reading(self):
        library, snapshot = self.reference()
        item = self.bridge_item(snapshot)
        sources = self.read([item])
        self.assertEqual(sources[0]["bridge"], item["bridge"])
        config = {"reference_libraries": {"fixture": str(library)}}
        refs = bridges.request_references(config, sources)
        self.assertEqual(refs["fixture"], snapshot)
        sources[0]["bridge"]["external"]["revision"] = "wrong revision"
        with self.assertRaisesRegex(ValueError, "revision"):
            bridges.request_references(config, sources)
        with self.assertRaisesRegex(ValueError, "Unregistered"):
            bridges.request_references({}, sources)

    def test_bridge_missing_endpoints_and_invalid_module_rejected(self):
        _, snapshot = self.reference()
        item = self.bridge_item(snapshot)
        del item["bridge"]["external"]["revision"]
        with self.assertRaisesRegex(ValueError, "endpoint"):
            self.read([item])
        item = self.bridge_item(snapshot)
        item["bridge"]["local"]["module"] = "../Escape"
        with self.assertRaisesRegex(ValueError, "endpoint"):
            self.read([item])

    def test_reference_mutation_invalidates_snapshot(self):
        library, snapshot = self.reference()
        (library / "Formalization.lean").write_text("-- altered definition\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Reference library changed"):
            bridges.verify_references({"fixture": snapshot})

    def test_bridge_request_pins_working_sources_as_well_as_git_head(self):
        library, _ = self.reference()
        git = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", "-c",
               "core.hooksPath=" + str(self.root / "unused-hooks"), "-C", str(library)]
        for args in (["init", "--quiet"], ["add", "."], ["commit", "--quiet", "-m", "Reference fixture"]):
            subprocess.run(git + args, check=True, capture_output=True)
        snapshot = bridges.library_snapshot(library)
        item = self.bridge_item(snapshot)
        config = {"reference_libraries": {"fixture": str(library)}}
        legacy = self.read([item])
        bridges.request_references(config, legacy)
        item["bridge"]["external"]["files_sha256"] = snapshot["files_sha256"]
        pinned = self.read([item])
        bridges.request_references(config, pinned)
        (library / "Formalization.lean").write_text("def changedReference := 1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source digest"):
            bridges.request_references(config, pinned)
        with self.assertRaisesRegex(ValueError, "committed reference sources"):
            bridges.request_references(config, legacy)
        new = bridges.library_snapshot(library)
        self.assertEqual(new["revision"], snapshot["revision"])
        item["bridge"]["external"]["files_sha256"] = new["files_sha256"]
        bridges.request_references(config, self.read([item]))
        item["bridge"]["external"]["files_sha256"] = "invalid"
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.read([item])

    def test_bridge_preflight_requires_same_mathlib_revision_not_just_toolchain(self):
        library, _ = self.reference()
        dependency = {"name": "mathlib", "type": "git", "rev": "a" * 40}
        atomic_json(library / "lake-manifest.json", {"name": "OtherGeometry", "packages": [dependency]})
        snapshot = bridges.library_snapshot(library)
        project = self.root / "project"
        copy_project(EXAMPLE, project)
        with self.assertRaisesRegex(ValueError, "Shared Mathlib baseline"):
            bridges.ensure_shared_baseline(project, {"arbitrary-library": snapshot})
        atomic_json(project / "lake-manifest.json", {"packages": [dict(dependency, rev="b" * 40)]})
        with self.assertRaisesRegex(ValueError, "Shared Mathlib baseline"):
            bridges.ensure_shared_baseline(project, {"arbitrary-library": snapshot})
        atomic_json(project / "lake-manifest.json", {"packages": [dependency]})
        bridges.ensure_shared_baseline(project, {"arbitrary-library": snapshot})
        atomic_json(library / "lake-manifest.json", {"name": "OtherGeometry", "packages": []})
        with self.assertRaisesRegex(ValueError, "manifest changed"):
            bridges.ensure_shared_baseline(project, {"arbitrary-library": snapshot})

    def test_bridge_preflight_handles_mathlib_itself_as_reference(self):
        library, _ = self.reference()
        atomic_json(library / "lake-manifest.json", {"name": "mathlib", "packages": []})
        snapshot = bridges.library_snapshot(library)
        snapshot["revision"] = "c" * 40
        project = self.root / "project"
        copy_project(EXAMPLE, project)
        atomic_json(project / "lake-manifest.json", {"packages": [{"name": "mathlib", "type": "git", "rev": snapshot["revision"]}]})
        bridges.ensure_shared_baseline(project, {"mathlib-reference": snapshot})
        snapshot["revision"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "Shared Mathlib baseline"):
            bridges.ensure_shared_baseline(project, {"mathlib-reference": snapshot})

    def test_mismatched_toolchain_rejected_before_creating_bridge_run(self):
        library, _ = self.reference()
        (library / "lean-toolchain").write_text("leanprover/lean4:v99.0.0\n", encoding="utf-8")
        snapshot = bridges.library_snapshot(library)
        self.read([self.bridge_item(snapshot)])
        config = {"state_dir": str(self.root / "state"), "reference_libraries": {"fixture": str(library)}}
        with self.assertRaisesRegex(ValueError, "Shared baseline required"):
            app.create_run(config, EXAMPLE, obligations=[self.request])
        self.assertFalse((self.root / "state/runs").exists())

    def test_bridge_resume_rejects_changed_reference_before_authoring(self):
        library, snapshot = self.reference()
        self.read([self.bridge_item(snapshot)])
        config = {"state_dir": str(self.root / "state"), "reference_libraries": {"fixture": str(library)}}
        run = app.create_run(config, EXAMPLE, obligations=[self.request])
        (library / "Formalization.lean").write_text("-- changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Reference library changed"):
            app.continue_run(run, lambda *args: self.fail("A stale reference must not reach an agent"))
        self.assertEqual(app.status(run)["status"], "error")

    def test_completed_bridge_does_not_revalidate_a_later_external_checkout(self):
        library, snapshot = self.reference()
        self.read([self.bridge_item(snapshot)])
        config = {"state_dir": str(self.root / "state"), "reference_libraries": {"fixture": str(library)}}
        run = app.create_run(config, EXAMPLE, obligations=[self.request])
        state = json.loads((run / "run.json").read_text(encoding="utf-8"))
        state.update(status="model_matched", artifact="retained-artifact")
        atomic_json(run / "run.json", state)
        (library / "Formalization.lean").write_text("-- changed after completion\n", encoding="utf-8")
        result = app.continue_run(run, lambda *args: self.fail("A completed run must not restart"))
        self.assertEqual(result["artifact"], "retained-artifact")

    def test_discovery_agent_is_read_only_and_has_separate_nonproof_schema(self):
        config = {"codex": "codex", "matcher_model": "reviewer", "reasoning_effort": "high", "mcp_command": ["lean-lsp-mcp"]}
        command = agents.agent_command(config, self.root, "discovery", self.root / "neutral/response.json")
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertEqual(command[command.index("-C") + 1], str(self.root / "neutral"))
        self.assertNotIn("verdict", agents.DISCOVERY_SCHEMA["properties"])

    def discovery_fixture(self):
        project = self.root / "project"
        copy_project(EXAMPLE, project)
        database = self.root / "catalog.sqlite"
        sources = [{"id": "local:zero", "text": "For every natural number n, n + 0 = n."}]
        report = {"verdict": "match", "summary": "Fixture review", "unmatched": [], "matches": [
            {"source_id": "local:zero", "module": "Formalization", "declaration": "Example.add_zero", "explanation": "Fixture"}]}
        identity = catalog.admit(database, run_id="fixture", project=project, sources=sources, correspondence=report,
                                 verification={"build": {"passed": True, "files": project_files(project)},
                                               "axioms": {"passed": True, "axioms": {"Example.add_zero": []}}},
                                 provenance={"authority": "fixture"})
        library, snapshot = self.reference()
        config = {"state_dir": str(self.root / "state"), "database": str(database), "reference_libraries": {"fixture": str(library)}}
        candidate = {"id": "bridge:add_zero", "artifact": identity, "source_id": "local:zero",
                     "local_module": "Formalization", "local_declaration": "Example.add_zero",
                     "external_module": "Formalization", "external_declaration": "Example.add_zero",
                     "relationship": "equivalence", "statement": "Prove transport and inverse laws.",
                     "reason": "Fixture candidate", "obstacles": "No actual semantic review in this fixture."}
        discovery = {"summary": "Fixture comparison", "coverage": [{"artifact": identity, "source_id": "local:zero",
                    "status": "candidates", "reason": "Fixture"}], "candidates": [candidate]}
        return config, project, snapshot, discovery

    def test_discovery_preserves_catalog_and_emits_unproved_candidates(self):
        config, project, snapshot, report = self.discovery_fixture()
        before = Path(config["database"]).read_bytes()
        state = bridges.discover(config, "fixture", project, lambda *args: report)
        self.assertEqual(state["status"], "candidates_ready")
        directory = Path(state["directory"])
        evidence = json.loads((directory / "candidates.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence["proof_status"], "unproved")
        self.assertFalse(evidence["human_approval"])
        self.assertEqual(Path(config["database"]).read_bytes(), before)
        obligation = bridges.candidate_obligation(directory, "bridge:add_zero")
        self.assertEqual(obligation["obligations"][0]["kind"], "bridge")
        self.assertEqual(obligation["obligations"][0]["bridge"]["external"]["revision"], snapshot["revision"] or snapshot["files_sha256"])
        self.assertEqual(obligation["obligations"][0]["bridge"]["external"]["files_sha256"], snapshot["files_sha256"])
        inventory = json.loads((directory / "inventory.local.json").read_text(encoding="utf-8"))
        self.assertEqual(inventory[0]["human_review"], "pending")

    def test_discovery_rejects_incomplete_coverage_and_invented_modules(self):
        config, _, snapshot, report = self.discovery_fixture()
        artifacts = bridges.inventory(config["database"], self.root / "inventory")
        for change in ("missing", "duplicate", "invented", "contradictory"):
            broken = copy.deepcopy(report)
            if change == "missing":
                broken["coverage"] = []
            elif change == "duplicate":
                broken["coverage"] *= 2
            elif change == "invented":
                broken["candidates"][0]["external_module"] = "Nonexistent"
            else:
                broken["coverage"][0]["status"] = "no_match"
            with self.subTest(change=change), self.assertRaises(ValueError):
                bridges.validate_discovery(broken, artifacts, snapshot)

    def test_discovery_input_mutation_cannot_produce_candidates(self):
        config, project, _, report = self.discovery_fixture()
        def mutate(*args):
            (project / "Formalization.lean").write_text("-- changed\n", encoding="utf-8")
            return report
        with self.assertRaisesRegex(ValueError, "inputs changed"):
            bridges.discover(config, "fixture", project, mutate)
        directory = next((Path(config["state_dir"]) / "discoveries").iterdir())
        self.assertFalse((directory / "candidates.json").exists())
        self.assertEqual(json.loads((directory / "discovery.json").read_text(encoding="utf-8"))["status"], "error")

    @unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
    def test_generic_specialized_bridge_requires_lean_proofs_and_real_endpoints(self):
        library, _ = self.reference()
        foreign = "namespace Foreign\nstructure Object (α : Type) where\n  datum : α\nend Foreign\n"
        (library / "Foreign.lean").write_text(foreign, encoding="utf-8")
        snapshot = bridges.library_snapshot(library)
        seed = self.root / "seed"
        copy_project(EXAMPLE, seed)
        # Exact vendored source from a differently named library; no Tau Ceti dependency.
        (seed / "Foreign.lean").write_text(foreign, encoding="utf-8")
        with (seed / "lakefile.toml").open("a") as stream:
            stream.write('\n[[lean_lib]]\nname = "Foreign"\n')
        item = {"id": "bridge:specializedObjects", "kind": "bridge",
                "statement": "Identify Own.Object with Foreign.Object specialized to Nat: give conversions preserving value, and prove both round trips.",
                "bridge": {"local": {"module": "Formalization", "declaration": "Own.Object"},
                           "external": {"library": "another-library", "revision": snapshot["revision"] or snapshot["files_sha256"],
                                        "module": "Foreign", "declaration": "Foreign.Object"}}}
        config = {"state_dir": str(self.root / "state"), "database": str(self.root / "catalog.sqlite"),
                  "lake": LAKE, "max_rounds": 1, "agent_timeout_seconds": 0, "build_timeout_seconds": 60,
                  "author_model": "fixture", "matcher_model": "fixture", "reasoning_effort": "fixture",
                  "reference_libraries": {"another-library": str(library)}}
        code = '''import Foreign
namespace Own
structure Object where
  value : Nat
def toForeign (x : Object) : Foreign.Object Nat := ⟨x.value⟩
def fromForeign (x : Foreign.Object Nat) : Object := ⟨x.datum⟩
theorem roundTrip (x : Object) : fromForeign (toForeign x) = x := by cases x; rfl
theorem foreignRoundTrip (x : Foreign.Object Nat) : toForeign (fromForeign x) = x := by cases x; rfl
theorem valuePreserved (x : Object) : (toForeign x).datum = x.value := rfl
end Own
'''
        for case in ("proved", "sorry", "missing_endpoint", "missing_module"):
            request = copy.deepcopy(item)
            if case == "missing_endpoint":
                request["bridge"]["external"]["declaration"] = "Foreign.DoesNotExist"
            if case == "missing_module":
                # Present in the reference, absent from the actual compiled project.
                request["bridge"]["external"]["module"] = "Unimportable"
                (library / "Unimportable.lean").write_text("-- not installed in the seed\n", encoding="utf-8")
                new_snapshot = bridges.library_snapshot(library)
                request["bridge"]["external"]["revision"] = new_snapshot["revision"] or new_snapshot["files_sha256"]
            self.read([request])
            run = app.create_run(config, seed, obligations=[self.request])
            def agent(config, project, role, directory, prompt):
                directory.mkdir(parents=True)
                if role == "author":
                    (project / "Formalization.lean").write_text(code.replace("by cases x; rfl", "by sorry") if case == "sorry" else code, encoding="utf-8")
                    return "Fixture author"
                return {"verdict": "match", "summary": "Fixture review; real Lean checks still required", "unmatched": [],
                        "matches": [{"source_id": item["id"], "module": "Formalization", "declaration": "Own." + name,
                                     "explanation": "Fixture mapping"} for name in ("roundTrip", "foreignRoundTrip", "valuePreserved")]}
            result = app.continue_run(run, agent)
            with self.subTest(case=case):
                self.assertEqual(result["status"], "model_matched" if case == "proved" else "round_limit")
                if case == "proved":
                    artifact = catalog.export(config["database"], result["artifact"])
                    self.assertEqual(artifact["human_review"], "pending")
                    self.assertEqual(artifact["verification"]["axioms"]["checked_bridge_endpoints"], verify.bridge_endpoints(artifact["sources"]))
                    broken = copy.deepcopy(artifact["verification"])
                    del broken["axioms"]["checked_bridge_endpoints"]
                    with self.assertRaisesRegex(ValueError, "both definition endpoints"):
                        catalog.admit(config["database"], run_id=run.name, project=run / "project", sources=artifact["sources"],
                                      correspondence=artifact["correspondence"], verification=broken, provenance=artifact["provenance"])
                else:
                    self.assertIsNone(result["artifact"])

    @unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
    def test_black_box_uses_real_lean_and_never_admits_an_assumption(self):
        self.read()
        config = {"state_dir": str(self.root / "state"), "database": str(self.root / "catalog.sqlite"),
                  "lake": LAKE, "max_rounds": 1, "agent_timeout_seconds": 0, "build_timeout_seconds": 60,
                  "author_model": "fixture", "matcher_model": "fixture", "reasoning_effort": "fixture"}
        for proof in ("rfl", "sorry", "assumption"):
            run = app.create_run(config, EXAMPLE, obligations=[self.request])
            def agent(config, project, role, directory, prompt):
                directory.mkdir(parents=True)
                if role == "author":
                    code = "theorem identity (n : Nat) : n = n := by " + proof
                    if proof == "assumption":
                        code = "axiom identity (n : Nat) : n = n"
                    (project / "Formalization.lean").write_text(code + "\n", encoding="utf-8")
                    return "Fixture author"
                return {"verdict": "match", "summary": "Fixture contract review", "unmatched": [], "matches": [
                    {"source_id": self.item["id"], "module": "Formalization", "declaration": "identity", "explanation": "Fixture"}]}
            result = app.continue_run(run, agent)
            with self.subTest(proof=proof):
                self.assertEqual(result["status"], "model_matched" if proof == "rfl" else "round_limit")
                if proof == "rfl":
                    artifact = catalog.export(config["database"], result["artifact"])
                    self.assertEqual(artifact["sources"][0]["kind"], "black_box")
                    self.assertEqual(artifact["human_review"], "pending")
                    self.assertEqual(artifact["provenance"]["request_kinds"], {self.item["id"]: "black_box"})
                    detail = dashboard.Dashboard(config["state_dir"], config["database"]).detail(run.name)
                    self.assertEqual(detail["article"], [])
                    self.assertEqual(detail["obligations"][0]["kind"], "black_box")
                else:
                    self.assertIsNone(result["artifact"])


if __name__ == "__main__":
    unittest.main()
