import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from link_fixtures import directory_link, make_symlink

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import app, cache, verify
from autoformalizer.files import atomic_json, copy_project, project_files, run_lock

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/arithmetic"
LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


class CacheContracts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source, self.destination = self.root / "input", self.root / "copy"
        copy_project(EXAMPLE / "project", self.source)
        self.artifact = self.source / ".lake/build/lib/lean/Formalization.olean"
        self.artifact.parent.mkdir(parents=True)
        self.artifact.write_bytes(b"fixture compiled module")

    def seed(self):
        files = copy_project(self.source, self.destination)
        return cache.seed_cache(self.source, self.destination, files)

    def test_cache_is_private_and_configuration_is_regenerated(self):
        (self.source / ".lake/config").mkdir()
        (self.source / ".lake/config/lakefile.olean").write_bytes(b"old absolute paths")
        report = self.seed()
        self.assertEqual(report["status"], "seeded")
        copied = self.destination / self.artifact.relative_to(self.source)
        self.assertEqual(copied.read_bytes(), self.artifact.read_bytes())
        self.assertNotEqual((copied.stat().st_dev, copied.stat().st_ino),
                            (self.artifact.stat().st_dev, self.artifact.stat().st_ino))
        self.assertFalse((self.destination / ".lake/config").exists())
        copied.write_bytes(b"new run changed its cache")
        self.assertEqual(self.artifact.read_bytes(), b"fixture compiled module")

    def test_internal_file_link_remains_relative_and_private(self):
        make_symlink(self.artifact.with_name("Alias.olean"), self.artifact.name)
        self.assertEqual(self.seed()["status"], "seeded")
        copied = self.destination / self.artifact.relative_to(self.source)
        self.assertTrue(copied.with_name("Alias.olean").is_symlink())
        self.assertEqual(copied.with_name("Alias.olean").resolve(), copied)

    def test_external_symlink_falls_back_without_copying_external_data(self):
        secret = self.root / "outside"
        secret.write_text("outside cache", encoding="utf-8")
        make_symlink(self.artifact.with_name("Escape.olean"), secret)
        report = self.seed()
        self.assertEqual(report["status"], "skipped")
        self.assertIn("symlink", report["reason"])
        self.assertFalse((self.destination / ".lake").exists())
        self.assertEqual(secret.read_text(encoding="utf-8"), "outside cache")

    def test_absolute_internal_link_cannot_point_back_to_the_seed(self):
        make_symlink(self.artifact.with_name("Alias.olean"), self.artifact)
        report = self.seed()
        self.assertEqual(report["status"], "skipped")
        self.assertIn("symlink", report["reason"])
        self.assertFalse((self.destination / ".lake").exists())

    def test_copy_failure_rolls_back_to_a_cold_workspace(self):
        files = copy_project(self.source, self.destination)
        with patch.object(cache, "_copy_file", side_effect=OSError("copy unavailable")):
            report = cache.seed_cache(self.source, self.destination, files)
        self.assertEqual(report["status"], "skipped")
        self.assertIn("copy unavailable", report["reason"])
        self.assertFalse((self.destination / ".lake").exists())
        self.assertEqual(project_files(self.destination), files)

    @unittest.skipUnless(os.name == "nt", "Windows read-only file attributes")
    def test_partial_readonly_cache_can_be_discarded(self):
        files = copy_project(self.source, self.destination)
        original = cache._copy_file
        def fail_after_copy(source, destination):
            original(source, destination)
            os.chmod(destination, stat.S_IREAD)
            raise OSError("simulated interrupted cache copy")
        with patch.object(cache, "_copy_file", fail_after_copy):
            report = cache.seed_cache(self.source, self.destination, files)
        self.assertIn("interrupted cache copy", report["reason"])
        self.assertFalse((self.destination / ".lake").exists())
        self.assertEqual(self.artifact.read_bytes(), b"fixture compiled module")

    def test_linked_dependency_directory_is_not_followed(self):
        outside = self.root / "external-packages"
        outside.mkdir()
        directory_link(self.source / ".lake/packages", outside)
        atomic_json(self.source / "lake-manifest.json", {"packages": []})
        report = self.seed()
        self.assertEqual(report["status"], "skipped")
        self.assertIn("symlink", report["reason"])
        self.assertFalse((self.destination / ".lake").exists())

    def test_source_change_during_copy_is_rejected(self):
        original = cache._copy_file
        def changing_copy(source, destination):
            result = original(source, destination)
            (self.source / "lean-toolchain").write_text("changed toolchain\n", encoding="utf-8")
            return result
        files = copy_project(self.source, self.destination)
        with patch.object(cache, "_copy_file", changing_copy):
            with self.assertRaisesRegex(ValueError, "Input project changed"):
                cache.seed_cache(self.source, self.destination, files)
        self.assertFalse((self.destination / ".lake").exists())

    def test_changed_dependency_pin_cannot_seed_a_stale_checkout(self):
        dependency = self.source / ".lake/packages/localDependency"
        dependency.mkdir(parents=True)
        def git(*args):
            return subprocess.check_output(["git", "-C", str(dependency), *args],
                                           text=True, stderr=subprocess.DEVNULL).strip()
        git("init")
        (dependency / "Example.lean").write_text("theorem sampleLemma : True := True.intro\n", encoding="utf-8")
        (dependency / "README.md").write_text("fixture dependency\n", encoding="utf-8")
        (dependency / "docs").mkdir()
        doc = dependency / "docs/README.md"
        linked = make_symlink(doc, Path("../README.md"), optional=True)
        if not linked:
            doc.write_text("fixture documentation\n", encoding="utf-8")
        git("add", "Example.lean", "README.md", "docs/README.md")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "Fixture")
        actual = git("rev-parse", "HEAD")
        manifest = {"packagesDir": str(Path(".lake") / "packages"), "packages": [
            {"name": "localDependency", "type": "git", "rev": "0" * 40}]}
        atomic_json(self.source / "lake-manifest.json", manifest)
        report = self.seed()
        self.assertEqual(report["status"], "skipped")
        self.assertIn("pinned revision", report["reason"])
        self.assertFalse((self.destination / ".lake").exists())
        self.assertEqual(git("rev-parse", "HEAD"), actual)
        # A compatible checkout is copied independently, including its build cache.
        manifest["packages"][0]["rev"] = actual
        atomic_json(self.source / "lake-manifest.json", manifest)
        self.destination = self.root / "compatible"
        self.assertEqual(self.seed()["status"], "seeded")
        # A tracked relative symlink must survive repeated run handoffs without
        # turning a clean dependency into a dirty checkout.
        first_copy = self.destination
        self.assertEqual((first_copy / ".lake/packages/localDependency/docs/README.md").is_symlink(), linked)
        self.assertEqual(cache.pinned_dependencies(first_copy), ["localDependency"])
        second_copy = self.root / "second-copy"
        files = copy_project(first_copy, second_copy)
        self.assertEqual(cache.seed_cache(first_copy, second_copy, files)["status"], "seeded")
        self.assertEqual(cache.pinned_dependencies(second_copy), ["localDependency"])
        readme = second_copy / ".lake/packages/localDependency/docs/README.md"
        readme.write_text("changed only in the second copy\n", encoding="utf-8")
        self.assertEqual((dependency / "README.md").read_text(encoding="utf-8"), "fixture dependency\n")
        self.assertEqual((first_copy / ".lake/packages/localDependency/README.md").read_text(encoding="utf-8"), "fixture dependency\n")
        copied = self.destination / ".lake/packages/localDependency/Example.lean"
        copied.write_text("changed only in the new run\n", encoding="utf-8")
        self.assertEqual((dependency / "Example.lean").read_text(encoding="utf-8"), "theorem sampleLemma : True := True.intro\n")

    def test_prune_completed_run_keeps_sources_and_dependency_checkout(self):
        run = self.root / "run"
        project = run / "project"
        run.mkdir()
        self.source.rename(project)
        state = {"status": "interrupted", "artifact": None}
        atomic_json(run / "run.json", state)
        compiled = project / self.artifact.relative_to(self.source)
        self.assertEqual(app.prune_run_cache(run)["status"], "kept")
        self.assertTrue(compiled.exists())

        package = project / ".lake/packages/example"
        output = package / ".lake/build/cache"
        output.parent.mkdir(parents=True)
        output.write_text("generated", encoding="utf-8")
        source = package / "Example.lean"
        source.write_text("def exampleValue := 1\n", encoding="utf-8")
        def git(*args):
            return subprocess.check_output(["git", "-C", str(package), *args],
                                           text=True, stderr=subprocess.DEVNULL).strip()
        git("init")
        git("add", source.name)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "Fixture")
        atomic_json(project / "lake-manifest.json", {"packages": [
            {"name": "example", "type": "git", "rev": git("rev-parse", "HEAD")}]})
        before = project_files(project)
        evidence = run / "build.json"
        evidence.write_text('{"passed": true}', encoding="utf-8")
        atomic_json(run / "run.json", {"status": "model_matched", "artifact": "fixture"})
        with run_lock(run), self.assertRaisesRegex(ValueError, "active worker"):
            app.prune_run_cache(run)
        preview = app.prune_run_cache(run, dry_run=True)
        self.assertTrue(output.exists())
        self.assertEqual(preview["builds"], [".lake/build", ".lake/packages/example/.lake/build"])
        cache.prune_after_completion(project, {"keep_completed_cache": True})
        self.assertTrue(output.exists())
        self.assertEqual(app.prune_run_cache(run)["builds"], preview["builds"])
        self.assertEqual(app.prune_run_cache(run)["builds"], [])
        self.assertFalse(compiled.exists())
        self.assertFalse(output.exists())
        self.assertEqual(source.read_text(encoding="utf-8"), "def exampleValue := 1\n")
        self.assertEqual(project_files(project), before)
        self.assertEqual(evidence.read_text(encoding="utf-8"), '{"passed": true}')


@unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
class CacheLeanIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "input"
        copy_project(EXAMPLE / "project", self.source)
        (self.source / "Helper.lean").write_text("import Std\ntheorem helper (n : Nat) : n + 0 = n := Nat.add_zero n\n", encoding="utf-8")
        (self.source / "Formalization.lean").write_text("import Helper\ntheorem exampleResult (n : Nat) : n + 0 = n := helper n\n", encoding="utf-8")
        with (self.source / "lakefile.toml").open("a") as stream:
            stream.write('\n[[lean_lib]]\nname = "Helper"\n')
        self.config = {"state_dir": str(self.root / "state"), "lake": LAKE, "build_timeout_seconds": 60}
        self.build(self.source, "seed")

    def build(self, project, name):
        evidence = self.root / name
        evidence.mkdir()
        report = verify.build(self.config, project, evidence)
        self.assertTrue(report["passed"], (evidence / "build.log").read_text(encoding="utf-8"))
        return report

    def test_fresh_run_reuses_modules_and_rebuilds_changed_dependencies(self):
        before = project_files(self.source)
        artifact = Path(".lake/build/lib/lean/Formalization.olean")
        original = self.source / artifact
        run = app.create_run(self.config, self.source, sources=[EXAMPLE / "statements.json"])
        self.assertEqual(json.loads((run / "cache.local.json").read_text(encoding="utf-8"))["status"], "seeded")
        project = run / "project"
        self.assertEqual((project / artifact).stat().st_mtime_ns, original.stat().st_mtime_ns)
        self.build(project, "warm")
        # No re-elaboration: the existing object file was not rewritten.
        self.assertEqual((project / artifact).stat().st_mtime_ns, original.stat().st_mtime_ns)
        lakefile = project / "lakefile.toml"
        lakefile.write_text(lakefile.read_text(encoding="utf-8") + "\n[leanOptions]\nmaxRecDepth = 2048\n", encoding="utf-8")
        self.build(project, "changed-options")
        options_mtime = (project / artifact).stat().st_mtime_ns
        self.assertNotEqual(options_mtime, original.stat().st_mtime_ns)
        (project / "Helper.lean").write_text("import Std\ntheorem helper (n : Nat) : n + 0 = n := Nat.add_zero n\ntheorem added : True := True.intro\n", encoding="utf-8")
        self.build(project, "changed-helper")
        self.assertNotEqual((project / artifact).stat().st_mtime_ns, options_mtime)
        self.assertEqual(project_files(self.source), before)
        # Cached success must not hide an invalid replacement proof.
        (project / "Helper.lean").write_text("import Std\ntheorem helper (n : Nat) : n + 0 = n := False.elim (by exact True.intro)\n", encoding="utf-8")
        invalid_run = app.create_run(self.config, project, sources=[EXAMPLE / "statements.json"])
        evidence = self.root / "invalid"
        evidence.mkdir()
        self.assertFalse(verify.build(self.config, invalid_run / "project", evidence)["passed"])


if __name__ == "__main__":
    unittest.main()
