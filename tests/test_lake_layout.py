import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import app, bridges, catalog, dashboard
from autoformalizer.files import atomic_json, copy_project, project_files
from autoformalizer.lake_layout import artifact_modules

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/arithmetic/project"
LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


class LakeLayoutTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.seed = self.root / "seed"
        copy_project(EXAMPLE, self.seed)
        self.source = self.root / "zero.md"
        self.source.write_text("Zero is zero.", encoding="utf-8")
        self.config = {"state_dir": str(self.root / "state"), "database": str(self.root / "catalog.sqlite"),
                       "lake": LAKE or "lake", "build_timeout_seconds": 60, "max_rounds": 1,
                       "author_model": "fixture", "matcher_model": "fixture", "reasoning_effort": "fixture"}

    def check_rejected_before_author(self):
        run = app.create_run(self.config, self.seed, [self.source])
        with self.assertRaisesRegex(ValueError, "Shared.*cannot be relocated"):
            app.continue_run(run, lambda *_: self.fail("Reached an author with an external dependency"))
        self.assertEqual(app.status(run)["rounds"], 0)

    def test_external_dependency_checked_in_config_and_manifest(self):
        config = self.seed / "lakefile.toml"
        original = config.read_text(encoding="utf-8")
        config.write_text(original + '\n[[require]]\nname = "Shared"\npath = "../Shared"\n', encoding="utf-8")
        self.check_rejected_before_author()
        config.write_text(original, encoding="utf-8")
        atomic_json(self.seed / "lake-manifest.json", {"packages": [{"name": "Shared", "type": "path", "dir": "../Shared"}]})
        self.check_rejected_before_author()

    @unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for Lean package configuration")
    def test_computed_lean_configuration_uses_private_lake_cache(self):
        (self.seed / "lakefile.toml").unlink()
        config = self.seed / "lakefile.lean"
        config.write_text('import Lake\nopen Lake DSL\npackage Example\n'
                          'require Shared from (".." / "Shared")\nlean_lib Formalization\n', encoding="utf-8")
        self.check_rejected_before_author()
        before = project_files(self.seed)
        config.write_text('import Lake\nopen Lake DSL\npackage Example\n'
                          'lean_lib Formalization where\n  srcDir := "lean"\n', encoding="utf-8")
        (self.seed / "lean").mkdir()
        (self.seed / "Formalization.lean").rename(self.seed / "lean/Formalization.lean")
        snapshot = bridges.library_snapshot(self.seed, self.config)
        self.assertEqual(snapshot["module_sources"]["Formalization"], "lean/Formalization.lean")
        self.assertFalse((self.seed / ".lake").exists())
        self.assertEqual(before["lean-toolchain"], project_files(self.seed)["lean-toolchain"])

    @unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
    def test_nested_dependency_and_custom_module_root_through_export_and_dashboard(self):
        support = self.seed / "vendor/Shared"
        support.mkdir(parents=True)
        (support / "lakefile.toml").write_text('name = "Shared"\n[[lean_lib]]\nname = "Shared"\n', encoding="utf-8")
        (support / "Shared.lean").write_text("def zeroValue : Nat := 0\n", encoding="utf-8")
        config = ('name = "Example"\nsrcDir = "source"\ndefaultTargets = ["Formalization"]\n'
                  '[[lean_lib]]\nname = "Formalization"\nsrcDir = "proofs"\n'
                  '[[require]]\nname = "Shared"\npath = "vendor/Shared"\n')
        (self.seed / "lakefile.toml").write_text(config, encoding="utf-8")
        filename = "source/proofs/Formalization.lean"
        (self.seed / filename).parent.mkdir(parents=True)
        (self.seed / filename).write_text("import Shared\ntheorem zero_eq : zeroValue = 0 := rfl\n", encoding="utf-8")
        # A file at the old default path exists too. It is not the built module.
        snapshot = bridges.library_snapshot(self.seed, self.config)
        external = {"library": "custom", "revision": snapshot["files_sha256"], "module": "Formalization", "declaration": "zero_eq"}
        bridges.request_references({"reference_libraries": {"custom": str(self.seed)}},
                                  [{"kind": "bridge", "bridge": {"external": external}}])
        run = app.create_run(self.config, self.seed, [self.source])
        report = {"verdict": "match", "summary": "Zero equality.", "unmatched": [],
                  "matches": [{"source_id": "zero", "module": "Formalization", "declaration": "zero_eq", "explanation": "Zero equality."}]}
        def agent(config, project, role, directory, prompt):
            directory.mkdir(parents=True)
            return report if role == "matcher" else "Already proved."
        state = app.continue_run(run, agent)
        artifact = catalog.export(self.config["database"], state["artifact"])
        self.assertEqual(artifact["verification"]["axioms"]["module_sources"]["Formalization"], filename)
        legacy_checks = {"build": {}, "axioms": {}}
        self.assertEqual(artifact_modules(artifact["project"], legacy_checks)["Formalization"], filename)
        inventory_modules = bridges.inventory(self.config["database"], self.root / "inventory")[0]["module_sources"]
        self.assertEqual(inventory_modules["Formalization"], filename)
        self.assertEqual(inventory_modules["Shared"], "vendor/Shared/Shared.lean")
        view = dashboard.Dashboard(self.config["state_dir"], self.config["database"])
        self.assertEqual(view.detail(run.name)["module_sources"]["Formalization"], filename)
        self.assertIn("theorem zero_eq", view.code(run.name, filename)["text"])
