from contextlib import ExitStack, closing
from http.client import HTTPConnection, HTTPResponse
import json
import hashlib
import os
import shutil
import socket
import sqlite3
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urljoin

from link_fixtures import directory_link, make_symlink

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import catalog, dashboard, library, library_imports, library_index
from autoformalizer.dashboard_actions import matched_passage
from autoformalizer.files import atomic_json, digest, project_files
from autoformalizer.locking import worker_lock


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.run = self.state / "runs/test-run"
        self.db = self.state / "catalog.sqlite"
        self.view = dashboard.Dashboard(self.state)

    def fixture(self):
        self.run.mkdir(parents=True)
        project = self.run / "project"
        project.mkdir()
        (project / "Proof.lean").write_text("theorem identity (n : Nat) : n = n := rfl\n", encoding="utf-8")
        sources = [{"id": "nat:identity", "text": "Every natural number equals itself.", "origin": "fixture"}]
        report = {"verdict": "match", "summary": "Exact identity.", "unmatched": [], "matches": [
            {"source_id": "nat:identity", "module": "Proof", "declaration": "identity", "explanation": "Same variable and equality."}]}
        verification = {"build": {"passed": True, "files": project_files(project)},
                        "axioms": {"passed": True, "axioms": {"identity": []}}}
        state = {"id": self.run.name, "status": "formalizing", "created_at": 100, "updated_at": 200, "rounds": 1, "artifact": None}
        atomic_json(self.run / "run.json", state)
        atomic_json(self.run / "sources.json", sources)
        atomic_json(self.run / "round-0001/build.json", verification["build"])
        atomic_json(self.run / "round-0001/axioms.json", verification["axioms"])
        atomic_json(self.run / "round-0001/correspondence.json", report)
        (self.run / "round-0001/build.log").write_text("Build completed successfully.\n", encoding="utf-8")
        return state, sources, report, verification

    def start_server(self, library_spec=None, config_path=None, **options):
        server = dashboard.make_server(self.state, port=0, library_spec=library_spec, config_path=config_path, **options)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def stop():
            server.shutdown()
            server.server_close()
            thread.join()
        self.addCleanup(stop)
        self.port = server.server_port

    def request(self, path, method="GET", headers=None, body=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=120 if method == "POST" else 10)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_portable_repository_uses_the_native_reader_without_lake(self):
        repo = self.root / "paper"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        def checksum(path, text):
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="")
            return hashlib.sha256(target.read_bytes()).hexdigest()

        labels = {"art:paper": "paper.tex", "art:draft": "draft.tex"}
        hashes = {label: checksum(path, f'%label:"{label}"\n%name:"{label}"\n\nA paper.\n')
                  for label, path in labels.items()}
        for label, path in labels.items():
            atomic_json(repo / f"{path}.json", {"id": label, "sources": [
                {"id": label, "path": path, "sha256": hashes[label]}]})
        source = "Proof.lean"
        lean = checksum(source, "theorem identity (n : Nat) : n = n := rfl\n")
        inputs = {source: lean, "lean-toolchain": checksum("lean-toolchain", "leanprover/lean4:v4.37.0-rc1"),
                  "lakefile.toml": checksum("lakefile.toml", 'name = "fixture"\n[[lean_lib]]\nname = "Proof"\n')}
        atomic_json(repo / "matches.json", {
            "format": "autoformalizer.repository-correspondence.v1", "article": "art:paper",
            "sources": {"art:paper": hashes["art:paper"]}, "build_inputs": inputs,
            "modules": {"Proof": {"path": source, "sha256": lean}},
            "correspondence": {"verdict": "match", "summary": "Exact source.", "unmatched": [],
                               "matches": [{"source_id": "art:paper", "module": "Proof",
                                            "declaration": "identity", "explanation": "The same equality."}]},
            "verification": {"build": {"passed": True}, "axioms": {"passed": True, "axioms": {"identity": []},
                              "declaration_modules": {"identity": "Proof"}}},
        })
        atomic_json(repo / "autoformalizer.json", {
            "format": "autoformalizer.repository.v1", "name": "paper", "title": "Paper",
            "articles": [{"manifest": "paper.tex.json", "correspondence": "matches.json"},
                         {"manifest": "draft.tex.json"}]})
        def commit(message):
            library.git(repo, "add", ".")
            library.git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-qm", message)
        commit("Companion")
        stack = self.enterContext(ExitStack())
        workspace = dashboard.repository_workspace(repo, stack)
        self.start_server(workspaces=[workspace])
        rows = {row["article"]: row for row in json.loads(self.request("/api/articles?outline=1")[2])}
        self.assertEqual(rows["art:draft"]["verdict"], "unreviewed")
        row = rows["art:paper"]
        self.assertEqual(row["snippets"][0]["id"], "art:paper")
        api = "/api/annotations/" + row["id"]
        self.assertTrue(json.loads(self.request(api)[2])["read_only"])
        self.assertIn(b"theorem identity", self.request(api + "/source?module=Proof&declaration=identity")[2])
        code, _, body = self.request("/api/library/explorer?module=Proof&declaration=identity")
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["node"]["citations"][0]["id"], row["id"])
        paper = json.loads((repo / "matches.json").read_text(encoding="utf-8"))
        atomic_json(repo / "matches.json", {**paper, "build_inputs": {}})
        commit("Omit build receipt")
        with self.assertRaisesRegex(ValueError, "Missing checked build inputs"):
            dashboard.portable.validate(repo)
        atomic_json(repo / "matches.json", paper)
        checksum(source, "def changed := 1\n")
        commit("Change Lean without updating correspondence")
        with self.assertRaisesRegex(ValueError, "Companion file has changed"):
            dashboard.repository_workspace(repo, stack)
        self.assertEqual(self.request(api + "/source?module=Proof&declaration=identity")[0], 200)

    def test_editable_paths_resolve_from_the_declaring_config(self):
        config_dir = self.root / "settings"
        config_dir.mkdir()
        registry = config_dir / "dashboard.local.json"
        child = config_dir / "child.local.json"
        project = self.root / "project"
        project.mkdir()
        articles = self.root / "manuscript"
        articles.mkdir()
        atomic_json(registry, {"workspaces": {"Child": {"config": child.name}}})
        atomic_json(child, {"state_dir": "../child-state", "database": "../data/catalog.sqlite",
                            "lake": sys.executable, "reference_libraries": {"ref": "../project"},
                            "library": {"name": "example", "project": "../project", "articles": {"paper": "../manuscript"}}})
        workspace = dashboard.workspace_settings(registry)[1]
        actions = workspace.actions
        self.assertEqual(actions.state, self.root / "child-state")
        self.assertEqual(actions.database, self.root / "data/catalog.sqlite")
        config = actions.action_config(require_agents=False)
        self.assertEqual(config["library"]["project"], str(project))
        self.assertEqual(config["library"]["articles"], {"paper": str(articles)})
        self.assertEqual(actions.library_config()["reference_libraries"], {"ref": str(project)})

    def test_workspace_configs_keep_separate_edit_targets(self):
        root = self.root / "dashboard.local.json"
        child = self.root / "cellular.local.json"
        primary = {"state_dir": str(self.state), "library": {"project": str(self.root / "archive")},
                   "workspace_title": "Archive",
                   "workspaces": {"Cellular resolutions": {"config": child.name, "slug": "cellular"}}}
        separate = {"state_dir": str(self.root / "cellular-state"),
                    "library": {"project": str(self.root / "cellular")}}
        atomic_json(root, primary)
        atomic_json(child, separate)
        entries = dashboard.workspace_settings(root)
        self.assertEqual([(entry.title, entry.prefix, entry.config_path) for entry in entries],
                         [("Archive", "/archive", root), ("Cellular resolutions", "/cellular", child)])
        atomic_json(child, {**separate, "state_dir": str(self.state)})
        with self.assertRaisesRegex(ValueError, "distinct URL slug, config, state directory"):
            dashboard.workspace_settings(root)
        atomic_json(child, separate)
        primary["workspaces"]["Cellular resolutions"]["slug"] = "api"
        atomic_json(root, primary)
        with self.assertRaisesRegex(ValueError, "Invalid workspace URL slug"):
            dashboard.workspace_settings(root)

    def test_workspace_creation_registers_existing_checkout_and_mounts_it_live(self):
        repo = self.root / "new-checkout"
        repo.mkdir()
        (repo / "lean-toolchain").write_text("leanprover/lean4:v4.37.0-rc1\n", encoding="utf-8")
        (repo / "lakefile.toml").write_text('name = "fixture"\n', encoding="utf-8")
        library.git(repo, "init")
        library.git(repo, "add", "lean-toolchain", "lakefile.toml")
        library.git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Fixture")
        revision = library.git(repo, "rev-parse", "HEAD")
        registry = self.root / "dashboard.local.json"
        atomic_json(registry, {"state_dir": str(self.state)})
        (self.state / "workspaces/weinstein-domain").mkdir(parents=True)
        self.start_server(workspaces=dashboard.workspace_settings(registry))
        self.assertIn(b"New workspace", self.request("/activity")[2])
        self.assertEqual(self.request("/new-workspace.html")[0], 200)
        body = json.dumps({"title": "Weinstein Domain", "project": str(repo)})
        url = "/api/workspaces"
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        self.assertEqual(self.request(url, "POST", body=body)[0], 403)
        status, _, response = self.request(url, "POST", headers, body)
        self.assertEqual(status, 201, response)
        workspace = json.loads(response)
        self.assertEqual(workspace["href"], "/weinstein-domain/snippets")
        self.assertEqual(self.request(workspace["href"])[0], 200)
        self.assertEqual(json.loads(self.request("/weinstein-domain/api/runs")[2]), {"runs": []})
        self.assertIn(b"/weinstein-domain/snippets", self.request("/activity")[2])
        self.assertEqual(self.request(url, "POST", headers, body)[0], 422)
        self.assertEqual(library.git(repo, "rev-parse", "HEAD"), revision)
        self.assertEqual(library.git(repo, "status", "--porcelain"), b"")
        primary, child = dashboard.workspace_settings(registry)
        self.assertEqual(child.prefix, "/weinstein-domain")
        self.assertNotEqual(primary.actions.database, child.actions.database)

    def test_workspace_import_reports_live_build_activity_and_clears_it_on_error(self):
        registry = self.root / "dashboard.local.json"
        atomic_json(registry, {"state_dir": str(self.state)})
        self.start_server(workspaces=dashboard.workspace_settings(registry))
        token = "a" * 32
        progress_url = "/api/workspaces/imports/" + token
        log = self.root / "workspace-build.log"
        log.write_text("info: mathlib: fetching revision 'pin' from https://user:secret@example.test\n", encoding="utf-8")
        building, release = threading.Event(), threading.Event()
        outcome = []

        def import_workspace(*args, report, **kwargs):
            report("building", log)
            building.set()
            release.wait(10)
            raise ValueError("fixture build failed")

        def post_import():
            headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
            body = json.dumps({"title": "Paper", "remote": "fixture", "progress_id": token})
            outcome.append(self.request("/api/workspaces", "POST", headers, body))

        with patch.object(dashboard.workspace_registry, "initialize", side_effect=import_workspace):
            posting = threading.Thread(target=post_import)
            posting.start()
            try:
                self.assertTrue(building.wait(10))
                self.assertEqual(json.loads(self.request(progress_url)[2]),
                                 {"stage": "building", "activity": "Fetching mathlib"})
                log.write_text("✔ [42/50] Built Mathlib.Basic (4.2s)\n", encoding="utf-8")
                self.assertEqual(json.loads(self.request(progress_url)[2]),
                                 {"stage": "building", "activity": "Built Mathlib.Basic"})
            finally:
                release.set()
                posting.join(10)
        code, _, response = outcome[0]
        self.assertEqual(code, 422)
        self.assertIn(b"fixture build failed", response)
        self.assertEqual(self.request(progress_url)[0], 404)

    @unittest.skipUnless(os.environ.get("AUTOFORMALIZER_TEST_LAKE"), "Set AUTOFORMALIZER_TEST_LAKE to build imports")
    def test_workspace_import_builds_and_indexes_the_selected_branch(self):
        lake = os.environ["AUTOFORMALIZER_TEST_LAKE"]
        pin = "leanprover/lean4:v4.37.0-rc1\n"
        identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "-c", "commit.gpgSign=false")
        helper = self.root / "helper"
        helper.mkdir()
        library.git(helper, "init")
        (helper / ".gitignore").write_text(".lake/\n", encoding="utf-8")
        (helper / "lean-toolchain").write_text(pin, encoding="utf-8")
        (helper / "lakefile.toml").write_text('name = "helper"\n[[lean_lib]]\nname = "Support"\n', encoding="utf-8")
        (helper / "Support.lean").write_text("def supportValue : Nat := 1\n", encoding="utf-8")
        library.git(helper, "add", ".")
        library.git(helper, *identity, "commit", "-qm", "Dependency")
        dependency = library.clean_revision(helper)

        source = self.root / "source repository"
        source.mkdir()
        library.git(source, "init", "--initial-branch=main")
        (source / ".gitignore").write_text(".lake/\n", encoding="utf-8")
        (source / "lean-toolchain").write_text(pin, encoding="utf-8")
        (source / "lakefile.toml").write_text(
            'name = "fixture"\ndefaultTargets = ["fixture-check"]\n'
            '[[lean_lib]]\nname = "Proof"\n[[lean_exe]]\nname = "fixture-check"\nroot = "Main"\n'
            f'[[require]]\nname = "helper"\ngit = {json.dumps(str(helper))}\nrev = "{dependency}"\n', encoding="utf-8"
        )
        (source / "Main.lean").write_text('def main : IO Unit := IO.println "ok"\n', encoding="utf-8")
        (source / "Proof.lean").write_text("import Support\ndef baseValue : Nat := supportValue\n", encoding="utf-8")
        subprocess.run([lake, "update"], cwd=source, capture_output=True, check=True)
        library.git(source, "add", ".")
        library.git(source, *identity, "commit", "-qm", "Default branch")
        baseline = library.git(source, "rev-parse", "HEAD")
        library.git(source, "switch", "-c", "paper/review")
        (source / "Proof.lean").write_text("import Support\ndef reviewed : Nat := supportValue\n", encoding="utf-8")
        library.git(source, "add", "Proof.lean")
        library.git(source, *identity, "commit", "-qm", "Review branch")
        paper = "Imported manuscript.\n"
        (source / "paper.tex").write_bytes(paper.encode("utf-8"))
        atomic_json(source / "paper.json", {"id": "paper", "sources": [{"id": "paper", "path": "paper.tex",
                    "sha256": hashlib.sha256(paper.encode()).hexdigest()}]})
        atomic_json(source / "autoformalizer.json", {"format": "autoformalizer.repository.v1", "name": "fixture",
                    "title": "Fixture", "articles": [{"manifest": "paper.json"}]})
        library.git(source, "add", ".")
        library.git(source, *identity, "commit", "-qm", "Publish the paper alongside the library")
        reviewed = library.git(source, "rev-parse", "HEAD")
        library.git(source, "switch", "main")
        library.git(source, "switch", "-c", "docs-only")
        library.git(source, "rm", "lean-toolchain")
        library.git(source, *identity, "commit", "-qm", "Remove the Lake toolchain")
        library.git(source, "switch", "main")
        library.git(source, "switch", "-c", "broken-build")
        (source / "Main.lean").write_text("def main : IO Unit := missingFunction\n", encoding="utf-8")
        library.git(source, "add", "Main.lean")
        library.git(source, *identity, "commit", "-qm", "Break the default executable")
        library.git(source, "switch", "main")

        registry = self.root / "config/dashboard.local.json"
        atomic_json(registry, {"state_dir": str(self.state), "lake": lake})
        self.start_server(workspaces=dashboard.workspace_settings(registry))
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        self.assertIn(b"Import from Git", self.request("/new-workspace.html")[2])

        def import_workspace(title, expected=201, **fields):
            code, _, body = self.request("/api/workspaces", "POST", headers,
                                         json.dumps({"title": title, "remote": "../source repository", **fields}))
            self.assertEqual(code, expected, body)
            return json.loads(body)

        path = self.root / "review checkout"
        failure = import_workspace("Imported paper", expected=422, directory=str(path), branch="missing")
        self.assertIn("Git clone failed", failure["error"])
        self.assertFalse(path.exists())
        self.assertFalse(registry.with_name("imported-paper.local.json").exists())
        self.assertFalse((self.state / "workspaces/imported-paper").exists())
        invalid = import_workspace("Imported paper", expected=422, directory=str(path), branch="docs-only")
        self.assertIn("lean-toolchain", invalid["error"])
        self.assertFalse(path.exists())
        self.assertFalse(registry.with_name("imported-paper.local.json").exists())
        self.assertFalse((self.state / "workspaces/imported-paper").exists())

        existing_state = self.state / "workspaces/imported-paper"
        existing_state.mkdir(parents=True)
        broken = import_workspace("Imported paper", expected=422, directory=str(path), branch="broken-build")
        self.assertIn("missingFunction", broken["error"])
        self.assertFalse(path.exists())
        self.assertFalse(registry.with_name("imported-paper.local.json").exists())
        self.assertEqual(list(existing_state.iterdir()), [])
        self.assertNotIn("workspaces", json.loads(registry.read_text(encoding="utf-8")))

        token = "b" * 32
        # Interrupt the transfer in its private directory before a revision is pinned.
        source_path = str(Path(dashboard.__file__).resolve().parents[1])
        stopped = subprocess.run([sys.executable, "-B", "-c", """
import os, sys
sys.path.insert(0, sys.argv[1])
from autoformalizer import workspaces
def stop(checkout, *args, **kwargs):
    checkout.mkdir()
    (checkout / 'partial-transfer').touch()
    os._exit(41)
workspaces.clone_project = stop
workspaces.initialize(sys.argv[2], 'Imported paper', directory=sys.argv[3], remote='../source repository',
                      branch='paper/review')
""", source_path, str(registry), str(path)], capture_output=True, timeout=30)
        self.assertEqual(stopped.returncode, 41, stopped.stderr)
        self.assertFalse(path.exists())
        run_lake = library_index.lake
        def interrupt_build(config, project, args, log):
            run_lake(config, project, args, log)
            if args == ["build"]:
                raise subprocess.TimeoutExpired(args, 1)

        with patch.object(library_index, "lake", side_effect=interrupt_build):
            interrupted = import_workspace("Imported paper", expected=422, directory=str(path), branch="paper/review")
        self.assertIn("Retry the same Git import", interrupted["error"])
        self.assertNotIn("workspaces", json.loads(registry.read_bytes()))
        self.assertFalse(registry.with_name("imported-paper.local.json").exists())
        self.assertTrue((path / ".lake/build").is_dir())
        self.assertFalse(list(path.parent.glob(".autoformalizer-clone-*")))
        self.assertTrue((existing_state / "workspace-import/pending.local.json").is_file())
        mismatch = import_workspace("Imported paper", expected=422, directory=str(path), branch="main")
        self.assertIn("original repository", mismatch["error"])
        library.git(path, "switch", "--detach")
        import_workspace("Imported paper", expected=422, directory=str(path), branch="paper/review")
        library.git(path, "switch", "paper/review")
        # Terminate a separate coordinator between Lake commands, bypassing Python cleanup.
        crash = subprocess.run([sys.executable, "-B", "-c", """
import os, sys
sys.path.insert(0, sys.argv[1])
from autoformalizer import workspaces
def stop(stage, log=None):
    if stage == 'building_modules':
        os._exit(42)
workspaces.initialize(sys.argv[2], 'Imported paper', directory=sys.argv[3], remote='../source repository',
                      branch='paper/review', report=stop)
""", source_path, str(registry), str(path)], capture_output=True, timeout=120)
        self.assertEqual(crash.returncode, 42, crash.stderr)
        self.assertNotIn("workspaces", json.loads(registry.read_bytes()))
        with patch.object(dashboard.workspace_registry, "clone_project", side_effect=AssertionError("cloned twice")):
            result = import_workspace("Imported paper", directory=str(path), branch="paper/review", progress_id=token)
        self.assertFalse((existing_state / "workspace-import/pending.local.json").exists())
        self.assertEqual(list(json.loads(registry.read_bytes())["workspaces"]), ["Imported paper"])
        self.assertEqual(self.request("/api/workspaces/imports/" + token)[0], 404)
        self.assertEqual(result["href"], "/imported-paper/snippets")
        self.assertEqual(json.loads(self.request("/imported-paper/api/articles")[2])[0]["article"], "paper")
        self.assertEqual(Path(result["project"]), path)
        self.assertEqual(self.request(result["href"])[0], 200)
        self.assertEqual(library.git(path, "rev-parse", "HEAD"), reviewed)
        self.assertEqual(Path(library.git(path, "remote", "get-url", "origin").decode().strip()).resolve(), source)
        status = json.loads(self.request("/imported-paper/api/workspace/git")[2])
        self.assertEqual(status["branch"], "paper/review")
        self.assertEqual(status["remotes"][0]["name"], "origin")
        self.assertEqual(library.clean_revision(path / ".lake/packages/helper"), dependency)
        self.assertTrue((path / ".lake/build/lib/lean/Proof.olean").is_file())
        code, _, body = self.request("/imported-paper/api/library/explorer?module=Proof&declaration=reviewed")
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["node"]["name"], "reviewed")

        default = import_workspace("Default import")
        self.assertEqual(Path(default["project"]), self.root / "default-import")
        self.assertEqual(library.git(default["project"], "rev-parse", "HEAD"), baseline)
        self.assertEqual(library.git(source, "rev-parse", "HEAD"), baseline)
        self.assertEqual(library.git(source, "status", "--porcelain"), b"")
        with ExitStack() as stack:
            entries = dashboard.workspace_settings(registry, stack=stack)
            self.assertEqual([entry.prefix for entry in entries], ["/autoformalizer", "/imported-paper", "/default-import"])
            self.assertIsNotNone(entries[1].companion)

    def test_workspace_git_stages_reviews_commits_and_pushes_its_branch(self):
        repo, remote = self.root / "project", self.root / "remote.git"
        repo.mkdir()
        library.git(repo, "init", "--initial-branch=main")
        library.git(repo, "config", "user.name", "Fixture")
        library.git(repo, "config", "user.email", "fixture@example.test")
        library.git(repo, "config", "commit.gpgSign", "false")
        (repo / "Proof.lean").write_text("def exampleValue := 1\n", encoding="utf-8")
        library.git(repo, "add", "Proof.lean")
        library.git(repo, "commit", "-qm", "Initial proof")
        baseline = library.git(repo, "rev-parse", "HEAD").decode().strip()
        library.git(repo, "branch", "private-draft")
        library.git(repo, "init", "--bare", str(remote))
        library.git(repo, "remote", "add", "origin", str(remote))
        library.git(repo, "config", "remote.origin.mirror", "true")
        with catalog.database(self.db) as db:
            library.ensure_schema(db)
            db.execute("INSERT INTO library_heads VALUES(?,?)", ("fixture", baseline))
        (repo / "Proof.lean").write_text("def exampleValue := 2\n", encoding="utf-8")
        draft_name = "[draft].lean" if os.name == "nt" else ":draft.lean"
        (repo / draft_name).write_text("def draft := 1\n", encoding="utf-8")
        spec = {"name": "fixture", "project": str(repo)}
        editable = dashboard.Workspace("Research", "/research", None,
                                       {"state_dir": self.state, "library": spec})
        archive = dashboard.Workspace("Archive", "/archive", None, {
            "state_dir": self.root / "archive", "library": {**spec, "read_only": True}})
        self.start_server(workspaces=[editable, archive])
        url = "/research/api/workspace/git"
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}

        def status():
            code, _, body = self.request(url)
            self.assertEqual(code, 200, body)
            return json.loads(body)

        def apply(current, action, expected=200, **fields):
            code, _, body = self.request(url, "POST", headers,
                                         json.dumps({"action": action, "checkout": current["checkout"], **fields}))
            self.assertEqual(code, expected, body)
            return json.loads(body)

        self.assertIn(b'href="/research/workspace-git.html"', self.request("/research/workspace-git.html")[2])
        self.assertNotIn(b'href="/archive/workspace-git.html"', self.request("/archive/")[2])
        self.assertEqual(self.request("/archive/workspace-git.html")[0], 404)
        self.assertEqual(self.request("/archive/api/workspace/git", "POST", headers, "{}")[0], 403)
        self.assertEqual(self.request(url, "POST", body="{}")[0], 403)
        initial = status()
        self.assertEqual(initial["branch"], "main")
        self.assertEqual(initial["published"], baseline)
        self.assertEqual(initial["history"][0]["subject"], "Initial proof")
        self.assertIsNone(initial["snapshot"])
        changes = {item["path"]: item["id"] for item in initial["changes"]}
        apply(initial, "stage", paths=[changes[draft_name]])
        added = status()
        self.assertIn("+def draft := 1", added["diff"])
        apply(added, "unstage", paths=[changes[draft_name]])
        self.assertIsNone(status()["snapshot"])
        apply(initial, "stage", paths=[changes["Proof.lean"]])
        reviewed = status()
        self.assertIn("+def exampleValue := 2", reviewed["diff"])
        (repo / "Proof.lean").write_text("def exampleValue := 3\n", encoding="utf-8")
        library.git(repo, "add", "Proof.lean")
        apply(reviewed, "commit", expected=422, snapshot=reviewed["snapshot"], message="Stale review")
        current = status()
        saved = apply(current, "commit", snapshot=current["snapshot"], message="Update proof")
        published = status()
        self.assertEqual(published["published"], baseline)
        self.assertEqual(published["revision"], saved["revision"])
        self.assertEqual([item["path"] for item in published["changes"]], [draft_name])
        self.assertEqual(published["history"][0]["subject"], "Update proof")
        target = published["remotes"][0]
        apply(current, "push", expected=422, remote=target["name"], destination=target["destination"])
        library.git(repo, "remote", "set-url", "origin", str(self.root / "wrong.git"))
        apply(published, "push", expected=422, remote=target["name"], destination=target["destination"])
        library.git(repo, "remote", "set-url", "origin", str(remote))
        apply(published, "push", remote=target["name"], destination=target["destination"])
        self.assertEqual(library.git(remote, "for-each-ref", "--format=%(refname)"), b"refs/heads/main\n")
        self.assertEqual(library.git(remote, "rev-parse", "main").decode().strip(), saved["revision"])

    @unittest.skipUnless(os.environ.get("AUTOFORMALIZER_TEST_LAKE"), "Set AUTOFORMALIZER_TEST_LAKE to build a new workspace")
    def test_cli_initializes_a_buildable_workspace(self):
        registry = self.root / "dashboard.local.json"
        checkout = self.root / "synthetic-geometry"
        lake = os.environ["AUTOFORMALIZER_TEST_LAKE"]
        atomic_json(registry, {"lake": lake, "state_dir": str(self.state)})
        result = subprocess.run(
            [sys.executable, "-B", "-m", "autoformalizer", "init-workspace", "Synthetic Geometry",
             "--config", str(registry), "--directory", str(checkout)],
            env={**os.environ, "PYTHONPATH": str(Path(dashboard.__file__).resolve().parents[1])},
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        workspace = json.loads(result.stdout)
        self.assertEqual(Path(workspace["project"]), checkout)
        self.assertTrue(Path(workspace["database"]).is_file())
        self.assertTrue((checkout / ".lake/build/lib/lean/SyntheticGeometry.olean").is_file())
        self.assertEqual(library.git(checkout, "status", "--porcelain"), b"")
        self.assertEqual(dashboard.workspace_settings(registry)[1].prefix, "/synthetic-geometry")

    def test_archive_rejects_dashboard_writes(self):
        self.start_server(library_spec={"read_only": True})
        host = f"127.0.0.1:{self.port}"
        status, _, body = self.request("/api/contributions", "POST",
                                       {"Origin": "http://" + host, "Content-Type": "application/json"}, "{}")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "This workspace is a read-only archive")

    def test_rejected_post_delivers_response_while_body_is_in_flight(self):
        self.start_server()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as client:
            # The first byte of a cross-origin request arrives with its headers.
            client.sendall((f"POST /api/runs/test-run/review HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                            "Origin: http://example.invalid\r\nContent-Length: 2\r\n\r\n{").encode())
            with HTTPResponse(client) as response:
                response.begin()
                self.assertEqual(response.status, 403)
                self.assertIn("local dashboard", json.loads(response.read())["error"])
                client.sendall(b"}")
                self.assertEqual(client.recv(1), b"")

    def test_workspaces_share_one_port_with_separate_routes(self):
        self.fixture()
        archive = dashboard.Workspace("Archive", "/archive", None, {
            "state_dir": self.root / "archive-state", "library": {"read_only": True},
        })
        cellular = dashboard.Workspace("Cellular resolutions", "/cellular", None, {"state_dir": self.state})
        self.start_server(workspaces=[archive, cellular])
        code, headers, _ = self.request("/cellular?view=contributions")
        self.assertEqual((code, headers["Location"]), (308, "/cellular/?view=contributions"))
        for host in ("localhost", "127.0.0.1"):
            origin = f"http://{host}:{self.port}"
            headers = {"Host": f"{host}:{self.port}", "Sec-Fetch-Site": "same-origin"}
            code, _, body = self.request("/cellular/activity", headers=headers)
            self.assertEqual(code, 200)
            self.assertIn(b'<a href="/cellular/snippets" aria-current="true">', body)
            self.assertIn(b'<a href="/archive/snippets">', body)
            self.assertIn(b'src="activity.js"', body)
            script = urljoin(origin + "/cellular/activity", "activity.js")
            self.assertEqual(self.request(script.removeprefix(origin), headers=headers)[0], 200)
            headers.update(Origin=origin, **{"Content-Type": "application/json"})
            with patch("autoformalizer.dashboard.DashboardActions.review_run", autospec=True, return_value={}) as review:
                path = "/api/runs/test-run/review"
                self.assertEqual(self.request("/archive" + path, "POST", headers, "{}")[0], 403)
                self.assertEqual(self.request(path, "POST", headers, "{}")[0], 403)
                self.assertEqual(self.request("/cellular" + path, "POST", headers, "{}")[0], 200)
                self.assertIs(review.call_args.args[0], cellular.actions)
        self.assertEqual(json.loads(self.request("/api/runs")[2]), {"runs": []})
        self.assertEqual(json.loads(self.request("/archive/api/runs")[2]), {"runs": []})
        self.assertEqual(json.loads(self.request("/cellular/api/runs")[2])["runs"][0]["id"], "test-run")
        self.assertEqual(self.request("/unknown/api/runs")[0], 404)

    def test_library_import_priority_tracks_the_published_manifest_and_guides_reuse(self):
        project = self.root / "library"
        project.mkdir()
        library.git(project, "init", "-q")
        library.git(project, "config", "user.name", "Test")
        library.git(project, "config", "user.email", "test@localhost")
        manifest = project / "lake-manifest.json"
        tau_ceti = self.root / "TauCeti"
        tau_ceti.mkdir()
        library.git(tau_ceti, "init", "-q")
        library.git(tau_ceti, "remote", "add", "origin", "https://example.test/TauCeti.git")
        geometry = self.root / "geometry"
        geometry.mkdir()
        (geometry / "lean-toolchain").write_text("leanprover/lean4:v4.37.0-rc1\n", encoding="utf-8")
        packages = {"packages": [
            {"name": "TauCeti", "rev": "tau-pin", "url": "https://example.test/TauCeti"},
            {"name": "mathlib", "rev": "mathlib-pin"},
            {"name": "Aesop", "rev": "aesop-pin", "inherited": True},
        ]}
        atomic_json(manifest, packages)
        library.git(project, "add", manifest.name)
        library.git(project, "commit", "-qm", "Published pins")
        atomic_json(manifest, {"packages": []})
        config_path = self.root / "settings.local.json"
        settings = {"reference_libraries": {"tau-ceti": str(tau_ceti), "symplectic-geometry": str(geometry)}}
        atomic_json(config_path, settings)
        spec = {"name": "Fixture", "project": str(project)}
        self.start_server(spec, config_path)
        url = "/api/library/imports"
        code, _, response = self.request(url)
        self.assertEqual(code, 200)
        data = json.loads(response)
        rows = data["libraries"]
        self.assertEqual([(r["name"], r["status"]) for r in rows], [
            ("mathlib", "direct"), ("Snippets", "local"), ("Black boxes", "local"),
            ("TauCeti", "direct"), ("symplectic-geometry", "reference"),
        ])
        self.assertEqual(rows[3]["revision"], "tau-pin")
        self.assertEqual(rows[4]["toolchain"], "leanprover/lean4:v4.37.0-rc1")
        self.assertEqual([r["name"] for r in data["transitive"]], ["Aesop"])
        self.assertNotIn(str(self.root), response.decode())
        self.assertFalse(self.state.exists())
        config = {**settings, "state_dir": self.state, "library": spec}
        old_order = [rows[i]["id"] for i in (3, 0, 4)]
        atomic_json(library_imports.preference_file(config), {spec["name"]: old_order})
        self.assertEqual([r["id"] for r in json.loads(self.request(url)[2])["libraries"]],
                         old_order + [rows[1]["id"], rows[2]["id"]])
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        order = [rows[i]["id"] for i in (2, 3, 4, 1, 0)]
        self.assertEqual(self.request(url, "POST", headers, json.dumps({"order": order[:1]}))[0], 422)
        self.assertEqual(self.request(url, "POST", headers, json.dumps({"order": order}))[0], 200)
        self.assertEqual([r["id"] for r in json.loads(self.request(url)[2])["libraries"]], order)
        self.assertEqual(library_imports.preference(config), order)
        atomic_json(manifest, packages)
        reuse_catalog = self.state / "reuse-catalog.json"
        guidance = library_imports.reuse_guidance(config, project, order, reuse_catalog)
        self.assertIn('["Black boxes", "TauCeti", "Snippets", "mathlib"]', guidance)
        self.assertIn(str(reuse_catalog), guidance)
        self.assertIn("equally suitable", guidance)
        self.assertNotIn("symplectic-geometry", guidance)
        self.assertEqual([r["name"] for r in library_imports.inventory({}, {}, [])["libraries"]],
                         ["Snippets", "Black boxes"])

        without_collections = {**spec, "local_collections": False}
        self.start_server(without_collections, config_path)
        filtered = [rows[i]["id"] for i in (3, 4, 0)]
        self.assertEqual([r["id"] for r in json.loads(self.request(url)[2])["libraries"]], filtered)
        with self.subTest("save without the removed collections"):
            headers = {**headers, "Origin": f"http://127.0.0.1:{self.port}"}
            changed = list(reversed(filtered))
            status, _, response = self.request(url, "POST", headers, json.dumps({"order": changed}))
            self.assertEqual(status, 200)
            self.assertEqual([r["id"] for r in json.loads(response)["libraries"]], changed)
        guidance = library_imports.reuse_guidance({**config, "library": without_collections}, project,
                                                 changed, reuse_catalog)
        self.assertIn('["mathlib", "TauCeti"]', guidance)
        self.assertNotIn("Snippets", guidance)
        self.assertNotIn("Black boxes", guidance)
        self.assertNotIn(str(reuse_catalog), guidance)

    def test_library_reuse_catalog_distinguishes_local_provenance_by_declaration(self):
        _, sources, report, verification = self.fixture()
        spec = {"name": "Proofs"}
        config = {"library": spec, "database": self.db}

        def document(article, declaration, *, kind=None, module="Proof", revision="lean"):
            source = dict(sources[0])
            if kind:
                source["kind"] = kind
            match = dict(report["matches"][0], declaration=declaration, module=module)
            return {"article": {"id": article, "sources": [source]},
                    "library": {"name": "Proofs", "revision": revision},
                    "correspondence": dict(report, matches=[match]),
                    "verification": dict(verification, axioms={"passed": True, "axioms": {declaration: []}})}

        snippet = document("article", "identity")
        old = document("contract", "oldResult", kind="black_box", revision="old")
        box = document("contract", "identity", kind="black_box")
        external = document("external", "imported", module="Mathlib")
        with catalog.database(self.db) as db:
            library.ensure_schema(db)
            library.insert_annotation(db, snippet, self.run)
            previous = library.insert_annotation(db, old, self.run)
            library.insert_annotation(db, box, self.run, previous=previous)
            library.insert_annotation(db, external, self.run)

        reuse_catalog = self.run / "reuse-catalog.json"
        library_imports.write_reuse_catalog(config, reuse_catalog, verification["build"]["files"])
        self.assertEqual(json.loads(reuse_catalog.read_bytes()), [
            {"module": "Proof", "declaration": "identity", "revision": "lean", "kind": "black_box"},
            {"module": "Proof", "declaration": "identity", "revision": "lean", "kind": "snippet"},
        ])
        library_imports.write_reuse_catalog({**config, "library": {**spec, "local_collections": False}},
                                            reuse_catalog, verification["build"]["files"])
        self.assertEqual(json.loads(reuse_catalog.read_bytes()), [])

    def test_activity_tracks_reviews_in_the_current_contribution_round(self):
        identity = "a" * 32
        path = self.state / "contributions" / identity
        article = {"id": "sec:exact-lifts", "title": "Exact Lagrangian lifts",
                   "sources": [{"id": "claim", "text": "The lift is exact."}]}
        status = {"id": identity, "article": article["id"], "round": 4, "status": "matching",
                  "affected": [article["id"], "earlier-section"], "feedback": "Previous round report JSON"}
        review = {"article": article, "round": 3, "build": True,
                  "correspondence": {"verdict": "revise", "summary": "Prior findings", "matches": []}}
        atomic_json(path / "request.json", {"article": article, "previous": None})
        atomic_json(path / "status.json", status)
        atomic_json(path / "partial.json", review)
        atomic_json(path / "assessments/requested.json", review)
        self.start_server()

        endpoint = "/api/contributions/" + identity
        job = json.loads(self.request("/api/contributions")[2])[0]
        self.assertEqual(job["title"], article["title"])
        self.assertNotIn("feedback", job)
        self.assertEqual(job["reviews"], [
            {"article": article["id"], "verdict": "pending"},
            {"article": "earlier-section", "verdict": "pending"},
        ])
        partial = json.loads(self.request(endpoint + "/partial")[2])
        self.assertEqual((partial["assessment_round"], partial["status"]["round"]), (3, 4))
        self.assertNotIn("feedback", partial["status"])

        latest = {**review, "round": 4,
                  "correspondence": {**review["correspondence"], "verdict": "blocked"}}
        atomic_json(path / "assessments/requested.json", latest)
        job = json.loads(self.request(endpoint)[2])
        self.assertEqual(job["status"], "matching")
        self.assertEqual([item["verdict"] for item in job["reviews"]], ["blocked", "pending"])
        self.assertEqual(json.loads((path / "status.json").read_text(encoding="utf-8")), status)

    def test_slow_cache_miss_does_not_block_other_keys(self):
        started, release = threading.Event(), threading.Event()
        def slow():
            started.set()
            release.wait(5)
            return "slow"
        worker = threading.Thread(target=lambda: self.view.cached("slow", slow))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(release.set)
        self.assertTrue(started.wait(2))
        finished = threading.Event()
        other = threading.Thread(target=lambda: (self.view.cached("fast", lambda: "fast"), finished.set()))
        other.start()
        self.addCleanup(other.join)
        try:
            self.assertTrue(finished.wait(1), "A slow cache miss blocked an unrelated request")
        finally:
            release.set()

    def test_empty_dashboard_does_not_create_state_or_database(self):
        self.start_server()
        status, _, body = self.request("/api/runs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"runs": []})
        self.assertFalse(self.state.exists())
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Autoformalizer", body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.request("/app.js")[0], 200)

    def test_article_discovery_links_unpublished_run_until_it_has_an_annotation(self):
        state, sources, report, verification = self.fixture()
        sources[0]["text"] = '%name:"Reflexive equality"\nEvery natural number equals itself.'
        atomic_json(self.run / "sources.json", sources)
        self.start_server({"name": "Fixture"})
        self.assertEqual(json.loads(self.request("/api/articles")[2]), [])
        artifact = catalog.admit(self.db, run_id=self.run.name, project=self.run / "project", sources=sources,
                                 correspondence=report, verification=verification, provenance={})
        atomic_json(self.run / "run.json", {**state, "artifact": artifact, "status": "model_matched"})
        self.assertEqual(json.loads(self.request("/api/articles")[2]), [
            {"id": artifact, "run_id": self.run.name, "article": "nat:identity", "title": "Reflexive equality",
             "matched": 1, "human_review": "pending", "created_at": state["created_at"]},
        ])
        self.assertFalse(json.loads(self.request("/api/runs/test-run")[2])["library_explorer"])
        doc = {"article": {"id": "nat:identity", "revision": "source", "sources": sources},
               "library": {"name": "Fixture", "revision": "archived"},
               "correspondence": report, "verification": verification, "legacy": {"artifact": artifact}}
        with catalog.database(self.db) as db:
            library.ensure_schema(db)
            annotation = library.insert_annotation(db, doc, self.run)
            db.execute("CREATE TABLE historical_annotations(artifact TEXT PRIMARY KEY, annotation TEXT NOT NULL)")
            db.execute("INSERT INTO historical_annotations VALUES(?,?)", (artifact, annotation))
        self.assertEqual([row["id"] for row in json.loads(self.request("/api/articles")[2])], [annotation])
        self.assertTrue(json.loads(self.request("/api/runs/test-run")[2])["library_explorer"])

    def test_local_article_is_listed_and_served_with_an_isolated_origin(self):
        html = b"<!doctype html><title>Combined article</title><body></body>"
        edition = self.state / "article-editions" / "combined.local.json"
        doc = {"article": "art:combined", "title": "Combined article", "matched": 3,
               "file": "requests/combined.html", "sha256": hashlib.sha256(html).hexdigest()}
        atomic_json(edition, doc)
        source = self.state / doc["file"]
        source.parent.mkdir()
        source.write_bytes(html)
        archive = dashboard.Workspace("Archive", "/archive", None, {"state_dir": self.root / "archive-state"})
        cellular = dashboard.Workspace("Cellular", "/cellular", None, {
            "state_dir": self.state, "library": {"project": str(self.root / "cellular")},
        })
        self.start_server(workspaces=[archive, cellular])
        row, = json.loads(self.request("/cellular/api/articles")[2])
        self.assertEqual(row["article"], doc["article"])
        self.assertEqual(row["href"], "/cellular/articles/local/combined")
        self.assertTrue(row["local_edition"])
        self.assertEqual(row["human_review"], "pending")
        self.assertEqual(row["matched"], 3)
        status, headers, body = self.request(row["href"])
        self.assertEqual((status, body), (200, html))
        self.assertIn("sandbox allow-scripts; default-src 'none'", headers["Content-Security-Policy"])

        revision = "a" * 40
        registration = {**doc, "explorer": {"workspace": "Cellular", "revision": revision}}
        atomic_json(edition, registration)
        status, headers, body = self.request(row["href"])
        self.assertEqual(status, 200)
        self.assertIn(b"Open in Explorer", body)
        self.assertIn(json.dumps({"path": "/cellular/explorer", "revision": revision}).encode(), body)
        self.assertIn("sandbox allow-scripts; default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(source.read_bytes(), html)
        navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                      "Sec-Fetch-Dest": "document"}
        self.assertEqual(self.request("/cellular/explorer", headers=navigation)[0], 403)
        navigation["Sec-Fetch-User"] = "?1"
        self.assertEqual(self.request("/cellular/explorer", headers=navigation)[0], 200)
        self.assertEqual(self.request("/cellular/api/library/explorer", headers=navigation)[0], 403)
        atomic_json(edition, {**registration, "explorer": {"workspace": "Unknown", "revision": revision}})
        self.assertEqual(self.request(row["href"])[0], 422)
        atomic_json(edition, registration)
        source.write_bytes(b"Modified HTML")
        self.assertEqual(self.request(row["href"])[0], 422)
        atomic_json(edition, {**doc, "file": "../outside.html"})
        (self.root / "outside.html").write_bytes(html)
        self.assertEqual(self.request(row["href"])[0], 404)
        self.assertEqual(json.loads(self.request("/cellular/api/articles")[2]), [])

    def test_local_snippet_outline_uses_the_registered_reader_rows(self):
        sources = [{"id": "paper", "text": '%name:"Paper"\n\\input{child}'},
                   {"id": "child", "text": '%name:"Named passage"\nSome mathematics.'}]
        reader = {"sources": sources, "article": dashboard.article(sources, keep_containers=True)}
        payload = json.dumps({"data": reader}).encode()
        html = b'<body><script type="application/json" id="article-payload">' + payload + b'</script></body>'
        edition = self.state / "article-editions/combined.local.json"
        atomic_json(edition, {"article": "paper", "title": "Paper", "matched": 1,
                              "file": "article-editions/combined.html", "sha256": hashlib.sha256(html).hexdigest()})
        edition.with_name("combined.html").write_bytes(html)
        self.start_server()
        row, = json.loads(self.request("/api/articles?outline=1")[2])
        self.assertEqual(row["snippets"], [
            {"id": "paper", "title": "Paper", "parents": [], "row": 0},
            {"id": "child", "title": "Named passage", "parents": ["paper"], "row": 1},
        ])
        self.assertEqual(self.request("/snippets")[0], 200)
        self.assertIn(b".article-written .snippet-parent", self.request(row["href"])[2])
        self.assertEqual(edition.with_name("combined.html").read_bytes(), html)

    def test_stored_previews_find_the_defining_file_and_read_pinned_dependencies(self):
        state, sources, report, verification = self.fixture()
        project = self.run / "project"
        (project / "Reexport.lean").write_text("import Proof\n", encoding="utf-8")
        package = project / ".lake/packages/Dependency"
        package.mkdir(parents=True)
        library.git(package, "init", "-q")
        source = package / "Pinned.lean"
        source.write_bytes(b"theorem dependency : True := trivial\n")
        library.git(package, "add", source.name)
        library.git(package, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-qm", "Pin exact source")
        revision = library.git(package, "rev-parse", "HEAD").decode().strip()
        atomic_json(project / "lake-manifest.json", {"packages": [{"type": "git", "name": "Dependency", "rev": revision}]})
        source.write_text("Changed dependency working copy", encoding="utf-8")
        report["matches"][0]["module"] = "Reexport"
        report["matches"].append({**report["matches"][0], "module": "Pinned", "declaration": "dependency"})
        verification["build"]["files"] = project_files(project)
        verification["axioms"]["axioms"]["dependency"] = []
        artifact = catalog.admit(self.db, run_id=self.run.name, project=project, sources=sources,
                                 correspondence=report, verification=verification, provenance={})
        atomic_json(self.run / "run.json", {**state, "artifact": artifact, "status": "model_matched"})

        local = self.view.previews(self.run.name, "Reexport.lean", ["identity"])
        self.assertEqual(local["previews"]["identity"]["file"], "Proof.lean")
        self.assertEqual(local["previews"]["identity"]["text"], "theorem identity (n : Nat) : n = n")
        imported = self.view.previews(self.run.name, "Pinned.lean", ["dependency"])
        self.assertEqual((imported["origin"], imported["revision"]), ("dependency", revision))
        self.assertEqual(imported["previews"]["dependency"]["text"], "theorem dependency : True")
        self.assertEqual(self.view.code(self.run.name, "Pinned.lean")["text"], "theorem dependency : True := trivial\n")
        with self.assertRaises(FileNotFoundError):
            self.view.code(self.run.name, ".lake/packages/Dependency/Pinned.lean")

    def test_worker_liveness_is_separate_from_saved_stage(self):
        self.fixture()
        result = self.view.detail(self.run.name)
        self.assertEqual(result["status"], "formalizing")
        self.assertFalse(result["worker_active"])
        self.assertFalse((self.run / "run.lock").exists())
        with worker_lock(self.run / "run.lock"):
            self.assertTrue(self.view.list_runs()[0]["worker_active"])
        self.assertFalse(self.view.detail(self.run.name)["worker_active"])

    def test_reader_context_uses_frozen_seed_text_without_changing_proof_sources(self):
        state, sources, report, verification = self.fixture()
        text = r'\DeclareMathOperator{\trop}{trop}'
        (self.run / 'project/Preamble.tex').write_text(text, encoding="utf-8")
        state['initial_project'] = project_files(self.run / 'project')
        state['sources_sha256'] = digest(sources)
        verification['build']['files'] = state['initial_project']
        identity = catalog.admit(self.db, run_id=self.run.name, project=self.run / 'project', sources=sources,
                                 correspondence=report, verification=verification, provenance={'authority': 'fixture'})
        state.update(status='model_matched', artifact=identity)
        atomic_json(self.run / 'run.json', state)
        overlay = {'sources_sha256': digest(sources), 'notes': ['Reader summary.'], 'documents': [
            {'name': 'Preamble.tex', 'role': 'math_preamble', 'text': text, 'sha256': state['initial_project']['Preamble.tex']}]}
        atomic_json(self.run / 'reader-context.local.json', overlay)
        (self.run / 'project/Preamble.tex').write_text('Later unreviewed context edit', encoding="utf-8")
        before = self.db.read_bytes()
        result = self.view.detail(self.run.name)
        self.assertEqual(result['sources'], sources)
        self.assertEqual(result['reader_context']['notes'], ['Reader summary.'])
        self.assertEqual(result['presentation']['macros']['trop']['body'], r'\operatorname{trop}')
        self.assertEqual(result['human_review'], 'pending')
        self.assertEqual(self.db.read_bytes(), before)
        overlay['documents'][0]['text'] = 'Tampered context'
        atomic_json(self.run / 'reader-context.local.json', overlay)
        rejected = self.view.detail(self.run.name)
        self.assertIsNone(rejected['reader_context'])
        self.assertIn('Reader context rejected', rejected['warnings'][0])
        self.assertEqual(rejected['sources'], sources)

    def test_passage_search_suggests_unlinked_frozen_declaration_without_index(self):
        state, sources, report, verification = self.fixture()
        project = self.run / "project"
        proof = project / "Proof.lean"
        proof.write_text(proof.read_text(encoding="utf-8") + "theorem natural_reflexivity (n : Nat) : n = n := rfl\n", encoding="utf-8")
        verification["build"]["files"] = project_files(project)
        artifact = catalog.admit(self.db, run_id=self.run.name, project=project, sources=sources,
                                 correspondence=report, verification=verification, provenance={"authority": "fixture"})
        state.update(artifact=artifact, status="model_matched")
        atomic_json(self.run / "run.json", state)
        atomic_json(self.run / "config.local.json", {"database": str(self.db), "codex": "fixture"})
        proof.write_text("theorem later_edit : True := trivial\n", encoding="utf-8")
        before = self.db.read_bytes()
        self.start_server()
        route = "/api/runs/test-run/search-passage"
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        request = {"artifact": artifact, "source_id": sources[0]["id"], "selection": "natural number equals itself"}

        def answer_model(command, *, stdin, **_):
            payload = json.loads(stdin.split("\n", 1)[1])
            self.assertEqual(payload["selection"], request["selection"])
            self.assertEqual(payload["source"], sources[0]["text"])
            names = {entry["name"]: entry["id"] for entry in payload["candidates"]}
            self.assertNotIn("later_edit", names)
            atomic_json(Path(command[command.index("-o") + 1]), {"summary": "Found reflexivity.", "matches": [
                {"id": names["natural_reflexivity"], "explanation": "The equality is reflexive."},
            ]})
            return 0

        with patch("autoformalizer.passage_search.execute", side_effect=answer_model) as model:
            status, _, body = self.request(route, "POST", headers, json.dumps(request))
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["matches"][0]["statement"], "theorem natural_reflexivity (n : Nat) : n = n")
            status, _, _ = self.request(route, "POST", headers, json.dumps({**request, "artifact": "stale"}))
            self.assertEqual(status, 422)
            model.assert_called_once()
        self.assertEqual(self.db.read_bytes(), before)

    def test_completed_code_comes_from_catalog_and_human_decision_stays_current(self):
        state, sources, report, verification = self.fixture()
        identity = catalog.admit(self.db, run_id=self.run.name, project=self.run / "project", sources=sources,
                                 correspondence=report, verification=verification, provenance={"authority": "fixture"})
        state.update(status="model_matched", artifact=identity, human_review="pending")
        atomic_json(self.run / "run.json", state)
        original = (self.run / "project/Proof.lean").read_bytes().decode("utf-8")
        (self.run / "project/Proof.lean").write_text("-- Later, unreviewed edits\n", encoding="utf-8")
        catalog.record_human_review(self.db, identity, "request_changes", "Test reviewer", "Check the intended domain")
        before = self.db.read_bytes()
        result = self.view.detail(self.run.name)
        self.assertEqual(result["human_review"], "request_changes")
        self.assertEqual(result["file_origin"], "artifact")
        self.assertEqual(result["catalog"]["human_reviews"][0]["reviewer"], "Test reviewer")
        self.assertEqual(self.view.code(self.run.name, "Proof.lean")["text"], original)
        self.start_server()
        status, headers, body = self.request("/api/runs/test-run/artifact")
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(json.loads(body)["project"]["Proof.lean"]["content"], original)
        self.assertEqual(self.db.read_bytes(), before)

    def test_declaration_lookup_uses_reviewed_artifact(self):
        state, sources, report, verification = self.fixture()
        identity = catalog.admit(self.db, run_id=self.run.name, project=self.run / 'project', sources=sources,
                                 correspondence=report, verification=verification, provenance={'authority': 'fixture'})
        state.update(status='model_matched', artifact=identity)
        atomic_json(self.run / 'run.json', state)
        (self.run / 'project/Proof.lean').write_text('def later_edit := 1\n', encoding="utf-8")
        result = self.view.declarations(self.run.name)
        self.assertEqual(result['origin'], 'artifact')
        self.assertEqual([(x['name'], x['file']) for x in result['declarations']], [('identity', 'Proof.lean')])
        self.start_server()
        status, _, body = self.request('/api/runs/test-run/declarations')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), result)

    def test_broken_run_or_partial_evidence_does_not_hide_other_results(self):
        self.fixture()
        atomic_json(self.state / "runs/broken/run.json", {"status": 42})
        runs = {r["id"]: r for r in self.view.list_runs()}
        self.assertEqual(runs["broken"]["status"], "unavailable")
        self.assertEqual(runs[self.run.name]["status"], "formalizing")
        (self.run / "round-0001/axioms.json").write_text("{partial", encoding="utf-8")
        result = self.view.detail(self.run.name)
        self.assertIsNone(result["evidence"][0]["axioms"])
        self.assertTrue(result["evidence"][0]["build"]["passed"])
        self.assertTrue(result["warnings"])

    def annotated_fixture(self):
        state, sources, report, verification = self.fixture()
        identity = catalog.admit(self.db, run_id=self.run.name, project=self.run / "project", sources=sources,
                                 correspondence=report, verification=verification, provenance={"authority": "fixture"})
        state.update(artifact=identity, status="model_matched")
        atomic_json(self.run / "run.json", state)
        catalog.record_human_review(self.db, identity, "approve", "Fixture reviewer", "Original artifact only")
        overlay = {"artifact": identity, "report": {"matches": [
            dict(report["matches"][0], source_excerpt="natural number") ]}, "provenance": {"authority": "fixture"}}
        return overlay

    def test_fine_annotation_is_separate_from_approved_artifact(self):
        overlay = self.annotated_fixture()
        before = self.db.read_bytes()
        retained = (self.run / "round-0001/correspondence.json").read_bytes()
        self.assertIsNone(self.view.detail(self.run.name)["fine_correspondence"])
        atomic_json(self.run / "fine-correspondence.json", overlay)
        result = self.view.detail(self.run.name)
        self.assertEqual(result["fine_correspondence"]["status"], "available")
        self.assertEqual(result["fine_correspondence"]["matches"][0]["source_excerpt"], "natural number")
        self.assertEqual(result["human_review"], "approve")
        self.assertNotIn("source_excerpt", result["catalog"]["correspondence"]["matches"][0])
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual((self.run / "round-0001/correspondence.json").read_bytes(), retained)
        self.assertNotIn("fine_correspondence", self.view.artifact(overlay["artifact"], project=True))

    def test_invalid_fine_annotations_fall_back_visibly(self):
        overlay = self.annotated_fixture()
        variants = []
        for field, value in (("source_excerpt", "missing"), ("source_excerpt", "n"),
                             ("module", "Other"), ("declaration", "other"),
                             ("source_id", "other"), ("explanation", "")):
            variant = json.loads(json.dumps(overlay))
            variant["report"]["matches"][0][field] = value
            variants.append(variant)
        variants.extend([dict(overlay, artifact="stale"), dict(overlay, report={"matches": []}),
                         dict(overlay, report={"matches": overlay["report"]["matches"] * 2}), []])
        for variant in variants:
            with self.subTest(variant=variant):
                atomic_json(self.run / "fine-correspondence.json", variant)
                result = self.view.detail(self.run.name)
                self.assertEqual(result["fine_correspondence"]["status"], "rejected")
                self.assertIn("showing original mappings", result["warnings"][0])
                self.assertEqual(result["human_review"], "approve")

    def test_fine_annotation_rejects_links_oversize_and_partial_json(self):
        overlay = self.annotated_fixture()
        path = self.run / "fine-correspondence.json"
        atomic_json(self.root / "outside.json", overlay)
        with self.subTest("linked annotation"):
            make_symlink(path, self.root / "outside.json")
            self.assertEqual(self.view.detail(self.run.name)["fine_correspondence"]["status"], "rejected")
            path.unlink()
        for content in ("{partial", " " * (16 * 1024 * 1024 + 1)):
            path.write_text(content, encoding="utf-8")
            self.assertEqual(self.view.detail(self.run.name)["fine_correspondence"]["status"], "rejected")

    def test_fine_annotation_retains_uncovered_original_mappings(self):
        overlay = self.annotated_fixture()
        artifact = self.view.artifact(overlay["artifact"])
        extra = dict(artifact["correspondence"]["matches"][0], declaration="another")
        artifact["correspondence"]["matches"].append(extra)
        atomic_json(self.run / "fine-correspondence.json", overlay)
        result = dashboard.fine_correspondence(self.run, artifact)
        self.assertEqual(result["matches"][-1], extra)
        self.assertNotIn("source_excerpt", result["matches"][-1])

    @unittest.skipUnless(shutil.which("node"), "Node is needed for passage interaction fixture")
    def test_multiple_declarations_for_one_passage_keep_individual_controls(self):
        script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
class Element {
  constructor(tag, cls, text) { this.tag = tag; this.cls = cls; this.text = text; this.children = []; this.events = {}; this.dataset = {}; }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  setAttribute() {}
  addEventListener(name, fn) { this.events[name] = fn; }
  querySelector(tags) { return this.children.find(c => tags.split(', ').includes(c.tag) || c.querySelector(tags)); }
}
global.element = (tag, cls, text) => new Element(tag, cls, text);
global.document = {createTextNode: text => new Element('text', '', text)};
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
const candidates = leanReferenceIndex([{name:'First.same',file:'First.lean'}, {name:'Second.same',file:'Second.lean'}]);
assert.equal(candidates.get('same').length, 2);
assert.equal(candidates.get('First.same')[0].file, 'First.lean');
const matches = Array.from({length: 35}, (_, i) => ({source_id:'art:introduction', source_excerpt:'A shared passage.', declaration:'Intro.fact' + i}));
const activated = [];
const root = linkedProse('Before A shared passage. After', matches, (i, focus) => activated.push([i, focus]));
const nodes = node => [node, ...node.children.flatMap(nodes)];
const buttons = nodes(root).filter(node => node.tag === 'button');
const caption = 'When studying symplectic manifolds';
const snip = String.raw`\snip{When studying symplectic manifolds}{art:mosersTheorem}`;
const words = node => nodes(node).map(child => child.text || '').join('');
assert.equal(words(articleProse(snip + ', we saw')), caption + ', we saw');
const snippetOptions = {snippetHref:label => '/articles?id=pinned#' + encodeURIComponent(label), passageHref:() => '#lean-match-1'};
const combined = linkedProse(snip + ', we saw', [{source_excerpt: caption, declaration: 'Lemma'}], () => {}, snippetOptions);
const articleLink = nodes(combined).find(n => n.cls === 'snippet-reference');
assert.equal(words(articleLink), caption);
assert.equal(articleLink.href, '/articles?id=pinned#art%3AmosersTheorem');
assert(nodes(combined).some(n => n.href === '#lean-match-1'));
assert(!nodes(combined).some(n => n.tag === 'a' && n.querySelector('a')));
const nestedSnippet = articleProse(String.raw`\snip {the \emph{form} $T^{*}Q$} {local:form}`,
  {references:new Map([['local:form',{id:'local:form'}]])});
assert.equal(words(nestedSnippet), 'the form $T^{*}Q$');
assert(nodes(nestedSnippet).some(n => n.href === '#local%3Aform'));
assert.equal(words(articleProse(String.raw`\emph{\snip{local models}{art:mosersTheorem}}`)), 'local models');
assert.equal(words(articleProse(String.raw`\snip{incomplete}`)), String.raw`\snip{incomplete}`);
assert.equal(buttons.length, 35);
buttons.forEach(button => button.events.click());
assert.deepEqual(activated, matches.map((_, i) => [i, true]));
const overlapping = linkedProse('A shared passage.', [...matches, {source_excerpt:'shared', declaration:'Inner'}], () => {});
assert.equal(nodes(overlapping).filter(node => node.tag === 'button').length, 35);
// A passage anchor inside a display environment or a diagram must not split it.
const aligned = String.raw`\begin{align*}a&=b\\c&=d\end{align*}`;
const options = {passageHref:i => '#lean-match-' + i};
const clicks = [];
const formulaLink = nodes(linkedProse(aligned, [{source_excerpt:'a&=b', declaration:'First'}],
  (i, open) => clicks.push([i, open]), options)).find(n => n.tag === 'a');
assert.equal(formulaLink.href, '#lean-match-0');
assert(nodes(formulaLink).some(n => n.text?.includes(aligned)));
formulaLink.events.click({}); assert.deepEqual(clicks, [[0,true]]);
const paired = nodes(linkedProse(aligned, [{source_excerpt:'a&=b', declaration:'First'}, {source_excerpt:'c&=d', declaration:'Second'}],
  () => {}, options)).filter(n => n.tag === 'a');
assert.deepEqual(paired.map(n => n.href), ['#lean-match-0','#lean-match-1']);
const inspected = [];
const paper = nodes(linkedProse(aligned, [{source_excerpt:'a&=b', declaration:'First'}, {source_excerpt:'c&=d', declaration:'Second'}],
  null, {...options, inspect:(index, anchor) => inspected.push([index, anchor])}));
const anchors = paper.filter(n => n.tag === 'a');
assert.equal(anchors.length, 1);
assert.equal(anchors[0].dataset.matches, '#lean-match-0 #lean-match-1');
assert.equal(anchors[0].events.mouseenter, undefined);
assert.equal(anchors[0].events.focus, undefined);
anchors[0].events.click({ctrlKey:true});
assert.equal(inspected.length, 0);
let prevented = false;
anchors[0].events.click({preventDefault() { prevented = true; }});
assert(prevented);
assert.deepEqual(inspected, [[0, anchors[0]]]);
const diagram = String.raw`\begin{tikzpicture}\node {$\li: L\to X$}; <script>bad()</script>\end{tikzpicture}`;
for (const [source, excerpt] of [[aligned, 'a&=b'], [diagram, 'L\\to X']]) {
  const rendered = linkedProse('Before ' + source + ' After', [{source_excerpt:excerpt, declaration:'Inner'}], () => {});
  assert.equal(nodes(rendered).filter(node => node.tag === 'button').length, 0);
}
const formula = nodes(articleProse(aligned)).filter(node => node.tag === 'text').map(node => node.text).join('');
assert.equal(formula, String.raw`\[` + aligned + String.raw`\]`);
const fallback = nodes(articleProse(diagram));
assert(fallback.some(node => node.cls === 'figure-unavailable tex-fallback'));
assert(!fallback.some(node => node.tag === 'details' || node.tag === 'pre'));
assert.equal(fallback.filter(node => node.tag === 'script').length, 0);
const figureText = String.raw`\begin{figure}[ht]\includegraphics{missing.png}\caption{A circle with $Q=\RR/\ZZ$ and \emph{branches}.}\end{figure}`;
const figure = nodes(articleProse(figureText));
assert(!figure.some(node => node.tag === 'pre'));
assert(figure.some(node => node.tag === 'figcaption'));
assert(figure.some(node => node.text === 'Figure preview unavailable'));
assert(figure.some(node => node.tag === 'em' && words(node) === 'branches'));
assert(nodes(articleProse(String.raw`\paragraph{Perspective}Text.`)).some(node => node.tag === 'h4' && words(node) === 'Perspective'));
assert(!nodes(articleProse(String.raw`\label{hidden}`)).some(node => node.text?.includes('hidden')));
const description = nodes(articleProse(String.raw`\smallskip\noindent\begin{description}\item[Incidence.] The faces meet.\end{description}`));
assert(description.some(node => node.text === 'Incidence.'));
assert(!description.some(node => /\\(?:item|begin|end|noindent|smallskip)/.test(node.text || '')));
const nestedCaption = nodes(articleProse(String.raw`\begin{figure}\begin{subfigure}\caption{First panel}\end{subfigure}\caption{Both panels}\end{figure}`));
assert(nestedCaption.some(node => node.text === 'Both panels'));
const cited = [], citationOptions = {bibliography:{Sumi21:{label:'Sumi 2021',title:'Theta functions'}},openCitation: keys => cited.push(keys)};
const citation = nodes(articleProse(String.raw`See \cite[Def.~27]{Sumi21}.`, citationOptions)).find(node => node.tag === 'button');
assert.equal(citation.text, '[Sumi 2021; Def. 27]');citation.events.click();assert.deepEqual(cited,[['Sumi21']]);
assert.equal(readerText(String.raw`\subsection{Title}\label{source}`, 'Title'), String.raw`\label{source}`);
const definition = nodes(articleProse(String.raw`\begin{df}[Theta generators]\label{df:theta}Retained body.\end{df}`));
assert(definition.some(node => node.cls === 'environment-title' && node.text === 'Definition (Theta generators). '));
assert(!definition.some(node => /\\(?:begin|end|label)\{/.test(node.text || '')));
assert.equal(readerText(String.raw`\begin{df}[Theta generators]\label{df:theta}`, 'Theta generators'), '');
const remark = nodes(articleProse(String.raw`\begin{rem}[Power diagrams]\label{rem:power-diagram}Retained body.\end{rem}`));
assert(remark.some(node => node.cls === 'environment-title' && node.text === 'Remark (Power diagrams). '));
assert(!remark.some(node => /\\(?:begin|end|label)\{/.test(node.text || '')));
assert.equal(readerText(String.raw`\begin{rem}[Power diagrams]\label{rem:power-diagram}`, 'Power diagrams'), '');
const theorem = nodes(articleProse(String.raw`\begin{thm}[Adapted sections]\par\begin{enumerate}[label=(\alph*)]\item Smooth.\item Centered.\item Unique.\end{enumerate}\end{thm}`));
assert(theorem.some(node => node.text === 'Theorem (Adapted sections). '));
assert.equal(theorem.filter(node => node.tag === 'li').length, 3);
assert(!theorem.some(node => /\\(?:begin|end|item|par)\b/.test(node.text || '')));
const lift = nodes(articleProse(String.raw`\begin{prop}Claim.\end{prop}\begin{cor}\begin{enumerate}[label=(\roman*)]\item Isotopic.\item Agrees outside.\end{enumerate}\end{cor}`));
assert(lift.some(node => node.text === 'Proposition. '));
assert(lift.some(node => node.text === 'Corollary. '));
assert.equal(lift.filter(node => node.tag === 'li').length, 2);
assert(!lift.some(node => /\\(?:begin|end|item)|label=/.test(node.text || '')));
const namedProof = nodes(articleProse(String.raw`\begin{lem}[Key Lemma]Claim.\end{lem}\begin{proof}[Proof of \zcref{lem:key}]Body.\end{proof}`, {references:new Map([['lem:key',{title:'Key lemma',id:'key'}]])}));
assert(namedProof.some(node => node.cls === 'environment-title' && node.text === 'Lemma (Key Lemma). '));
assert(namedProof.some(node => node.tag === 'button' && node.text === 'Key lemma'));
assert(!namedProof.some(node => /\\(?:begin|end|zcref)\{/.test(node.text || '')));
const inlineProof = articleProse('\\begin{proof}\n\nThe first sentence.\\end{proof}');
const proofTitle = inlineProof.children.find(node => node.cls === 'environment-title proof-title');
assert.equal(words(proofTitle), 'Proof. ');
assert.equal(inlineProof.children[inlineProof.children.indexOf(proofTitle) + 1].text, 'The first sentence.');
const strandRef = String.raw`\zcref[typeset=ref,refbounds={(,,,)}]{eq:strandPushforwardChains}`;
const strandLemma = String.raw`\begin{mainlemma}The claim.\end{mainlemma}\begin{proof}By ` + strandRef + String.raw`, the chains agree.\end{proof}`;
const strandOptions = {references:new Map([['eq:strandPushforwardChains',{title:'The strand chain isomorphism',id:'strand-equation'}]])};
const strandPassage = linkedProse(strandLemma,
  [{source_excerpt:'typeset=ref', declaration:'Demo.strand'}], () => {}, strandOptions);
assert.equal(words(strandPassage), 'Lemma. The claim.Proof. By The strand chain isomorphism, the chains agree. ∎');
const strandButton = nodes(strandPassage).find(node => node.cls === 'source-reference');
assert.equal(strandButton.tag, 'button');
assert.equal(strandButton.title, 'eq:strandPushforwardChains');
assert(!nodes(strandPassage).some(node => node.cls === 'passage-link'));
assert.equal(snippetEnvironmentHeading({id:'lem:strand',text:'%type:"lemma"'}, strandLemma, {}), null);
assert.equal(words(articleProse(String.raw`\begin{mainthm}The claim.\end{mainthm}`)), 'Theorem. The claim.');
const native = {id:'thm:maslov',text:'%name:"Crossing formula"\n%type:"theorem"\n\nThe claim.'};
const nativeHeading = snippetEnvironmentHeading(native, 'The claim.', {});
assert.equal(nativeHeading.tag, 'h3');
assert.equal(words(nativeHeading), 'Theorem (Crossing formula)');
assert.equal(snippetEnvironmentHeading(native, String.raw`\begin{thm}[Crossing formula]The claim.\end{thm}`, {}), null);
const nativeProof = {id:'prf:maslov',text:'%name:"Proof of the crossing formula"\n%type:"proof"\n\nThe argument.'};
assert.equal(words(snippetEnvironmentHeading(nativeProof, 'The argument.', {})), 'Proof of the crossing formula. ');
const explicit = String.raw`\begin{theorem}[Crossing formula]The claim.\end{theorem}`;
const titleMatch = linkedProse(explicit, [{source_excerpt:'Crossing formula', declaration:'Demo.crossing'}], () => {});
assert.equal(words(titleMatch), 'Theorem (Crossing formula). The claim.');
assert(!nodes(titleMatch).some(node => node.cls === 'linked-passage'));
const segmented = [
  {source_id:'parent',text:'For a presentation, put'},
  {source_id:'eq:height',text:String.raw`\[a=b\]`,ancestors:['parent']},
  {source_id:'parent',text:'This gives the expansion.'},
];
const sourceMap = new Map([['parent',{id:'parent',text:'%name:"Expansion"\nOriginal parent'}],
  ['eq:height',{id:'eq:height',text:'%type:"equation"\nOriginal equation'}]]);
const passages = readerPassages(segmented, sourceMap);
assert.equal(passages.length, 1);
assert.deepEqual(passages[0].parts.map(p=>p.row.source_id), ['parent','eq:height','parent']);
assert.equal(readerPassages(segmented.slice(0, 2), sourceMap).length, 1);
assert.deepEqual(readerPassages(segmented.slice(0, 2), sourceMap)[0].parts.map(p=>p.row.source_id), ['parent','eq:height']);
assert.deepEqual(segmented.map(row=>row.text), ['For a presentation, put',String.raw`\[a=b\]`,'This gives the expansion.']);
assert.equal(readerPassages(segmented.map((row,i)=>i===1?{...row,warning:'Unresolved input'}:row), sourceMap).length, 3);
assert.equal(readerPassages(segmented, sourceMap, new Set(['parent'])).length, 3);
assert.equal(readerPassages(segmented, sourceMap, new Set(['eq:height'])).length, 3);
const backgroundEquation = String.raw`\begin{equation}\label{eq:AH-rule}s(x+l)=s(x)+c.\end{equation}`;
const background = {documents:[{role:'notation',name:'Source/original/section-2.1-context.tex',text:backgroundEquation}]};
const contextual = contextEquations(background, new Set(['eq:AH-rule']));
assert.equal(contextual[0].title, 'Equation (Section 2.1)');
assert.equal(contextual[0].text, backgroundEquation);
assert.deepEqual(contextEquations(background, new Set(['eq:missing'])), []);
assert.deepEqual(contextEquations({documents:[...background.documents,{...background.documents[0],text:backgroundEquation.replace('c.','d.')} ]}, new Set(['eq:AH-rule'])), []);
const wholeBlock = linkedProse(aligned, [{source_excerpt:aligned, declaration:'Whole'}], () => {});
assert.equal(nodes(wholeBlock).filter(node => node.tag === 'button').length, 1);
const original = {source_id:'art:introduction', module:'Intro', declaration:'fact', explanation:'Original judgment'};
const fine = [
  {...original, source_excerpt:'First.', explanation:'First passage', annotation_origin:'secondary_model'},
  {...original, source_excerpt:'Second.', explanation:'Second passage', annotation_origin:'secondary_model'},
  {...original, source_id:'other', source_excerpt:'Third.'},
];
const grouped = declarationGroups(fine, [original]);
assert.equal(grouped.length, 2);
assert.equal(grouped[0].annotations.length, 2);
assert.equal(grouped[0].originals[0].explanation, 'Original judgment');
assert.notEqual(correspondenceKey(fine[0]), correspondenceKey(fine[2]));
Element.prototype.replaceChildren = function() { this.children = []; };
Element.prototype.querySelectorAll = function() { return []; };
Element.prototype.closest = function() { return null; };
Element.prototype.scrollIntoView = function() {};
Element.prototype.focus = function() {};
Object.defineProperty(Element.prototype, 'classList', {get() { const self = this; return {add: cls => {self.selected = cls;}, remove: () => {}}; }});
const container = new Element('main'), status = new Element('p');
global.$ = id => id === 'statements' ? container : status;
global.window = {};
const requests = [];
global.get = url => { requests.push(url); return Promise.resolve({declarations: [], text:'Fixture source'}); };
const moduleFile = 'source/proofs/Intro.lean';
renderArticle({sources:[{id:'art:introduction', text:'First. Second.'}, {id:'other', text:'Third.'}], files:[moduleFile],
  module_sources:{Intro:moduleFile},
  file_origin:'artifact', fine_correspondence:{status:'available', matches:fine, provenance:{}}}, {matches:[original]});
assert(requests.some(url => url.includes('file=' + encodeURIComponent(moduleFile))));
const rendered = nodes(container);
const cards = rendered.filter(node => node.cls === 'match');
assert.equal(cards.length, 2);
assert.equal(rendered.filter(node => node.cls === 'source-link').length, 2);
const passageButtons = rendered.filter(node => node.cls === 'passage-link');
assert.equal(passageButtons.length, 3);
passageButtons[0].events.click();
assert.equal(cards[0].selected, 'selected');
cards[0].selected = null;
passageButtons[1].events.click();
assert.equal(cards[0].selected, 'selected');
assert.deepEqual(nodes(cards[0]).filter(node => node.cls === 'source-excerpt').map(node => node.text), ['First.', 'Second.']);
for (const text of ['Original judgment', 'First passage', 'Second passage']) assert(nodes(cards[0]).some(node => node.text === text));
renderArticle({sources:[{id:'container', text:'Section headings'}], files:[], file_origin:'artifact'},
  {matches:[], context_only:[{source_id:'container', reason:'Only organizes the separately reviewed sections.'}]});
assert(nodes(container).some(node => node.text === 'SOURCE CONTEXT'));
assert(nodes(container).some(node => node.text === 'Only organizes the separately reviewed sections.'));
assert(!nodes(container).some(node => node.text === 'No declaration has been matched yet.'));
assert.equal(nodes(container).filter(node => node.cls === 'match').length, 0);
renderArticle({sources:[{id:'parent',text:'%name:"Parent"\nParent.'},{id:'child',text:'%name:"Child"\nChild.'}],
  article:[{source_id:'parent',text:'Parent.'},{source_id:'child',text:'Child.',ancestors:['parent']}],files:[],file_origin:'working_copy'}, null);
assert.equal(nodes(container).filter(node => node.cls === 'article-group nested-group').length, 1);
assert(nodes(container).some(node => node.cls === 'snippet-parent'));
const citedRows = [
  {source_id:'parent', text:String.raw`Parent \cite{Sumi21}.`, first:true},
  {source_id:'child', text:'Child \\cite[Def.~2]\n{Other, missing}. Also \\cite{Sumi21}.', ancestors:['parent'], first:true},
  {source_id:'parent', text:String.raw`Continued \cite{Sumi21}*{Theorem~4.17}.`},
  {source_id:'plain', text:'Independent snippet.', first:true},
];
const citedSources = ['parent', 'child', 'plain'].map(id => ({
  id, text: citedRows.filter(row => row.source_id === id).map(row => row.text).join('\n'),
}));
const bibliography = {Sumi21:{label:'Sumi 2021', title:'Theta functions'}, Other:{label:'Other 2020', title:'Another paper'}};
renderArticle({sources:citedSources, article:citedRows,
  reader_context:{documents:[], notes:[String.raw`Reader note \cite{Sumi21}.`], bibliography}, files:[]}, null);
const referenceText = node => nodes(node).filter(item => item.cls === 'reference-entry').map(words);
const articleReferences = container.children.at(-1);
const expectedReferences = ['Sumi 2021. Theta functions', 'Other 2020. Another paper', 'missing. Bibliography entry unavailable.'];
assert.deepEqual(nodes(container).filter(node => node.cls === 'reader-bibliography'), [articleReferences]);
assert.deepEqual(referenceText(articleReferences), expectedReferences);
const parentGroup = container.children.find(node => node.cls === 'article-group');
const parentCitations = nodes(parentGroup).filter(node => node.cls === 'source-citation');
assert.deepEqual(parentCitations.map(node => node.text), ['[Sumi 2021]', '[Other 2020; missing; Def. 2]', '[Sumi 2021]', '[Sumi 2021; Theorem 4.17]']);
let scrolled;
const childEntry = nodes(articleReferences).filter(node => node.cls === 'reference-entry')[1];
childEntry.scrollIntoView = () => { scrolled = childEntry; };
parentCitations[1].events.click();
assert.equal(scrolled, childEntry);
const paperContent = new Element('main'), paperHeading = new Element('h1', '', 'Parent');
document.getElementById = id => id === 'heading' ? paperHeading : paperContent;
// Start the reader without completing its index request. Exercise its renderer directly.
global.location = {search:'', pathname:'/snippets'};
global.read = () => new Promise(() => {});
vm.runInThisContext(fs.readFileSync(process.argv[2], 'utf8'));
renderPassages({article:{id:'parent', sources:citedSources}, correspondence:{matches:[]}},
  {rows:citedRows, bibliography}, () => {});
const paperParts = paperContent.children[0].children;
assert.deepEqual(paperParts.map(node => node.cls),
  ['annotation-part', 'annotation-part', 'annotation-part', 'annotation-part', 'reader-bibliography']);
assert.deepEqual(referenceText(paperParts.at(-1)), expectedReferences);
const paperSource = {id:'art:figures', text:'%type:"article"'};
const definitionSource = {id:'def:setup', text:'%type:"definition"\n%name:"Setup"\n\\label{def:setup}Some inputs.'};
const lemmaText = String.raw`Before the lemma.
\begin{lemma}A claim.\label{lem:demo}\end{lemma}
\begin{lemma*}An unnumbered claim.\end{lemma*}
\begin{lemma}Another claim.\label{lem:second}\end{lemma}`;
const lemmaSource = {id:'lem:demo', text:'%type:"lemma"\n' + lemmaText};
const figureSource = {id:'fig:line', text:String.raw`\begin{figure}
  \begin{subfigure}{.5\linewidth}\caption{First panel}\label{fig:line}\end{subfigure}
  \begin{subfigure}{.5\linewidth}\caption{Second panel}\label{fig:other}\end{subfigure}
  \caption{Both panels}\end{figure}`};
const previewRows = [
  {source_id:paperSource.id, text:String.raw`\section{Introduction}\begin{remark}Context.\end{remark}
  \subsection{Using \texorpdfstring{\zcref{fig:other}}{the second panel}}
  See \zcref{def:setup,lem:second,fig:other} and \eqref{eq:demo}.`, first:true},
  {source_id:definitionSource.id, text:String.raw`\label{def:setup}Some inputs.`, first:true, ancestors:[paperSource.id]},
  {source_id:lemmaSource.id, text:lemmaText, first:true, ancestors:[paperSource.id]},
  {source_id:figureSource.id, text:figureSource.text, first:true, ancestors:[paperSource.id]},
  {source_id:paperSource.id, text:String.raw`\begin{equation}x=y\label{eq:demo}\end{equation}
  \subsection{Next topic}\begin{thm}A result.\end{thm}`},
  {source_id:paperSource.id, text:String.raw`\section*{Interlude}\section{Next}\begin{example}Another item.\end{example}
  \appendix\section{Background}\subsection{Details}\begin{prop}An appendix result.\end{prop}`},
];
renderPassages({article:{id:paperSource.id, sources:[paperSource, figureSource, definitionSource, lemmaSource]}, correspondence:{matches:[]}},
  {rows:previewRows, figures:['fig:line']}, () => {}, 'api/annotations/fixture');
const figureNodes = nodes(paperContent.children.at(-1));
const previewImage = figureNodes.find(node => node.tag === 'img');
const unavailable = figureNodes.find(node => node.cls === 'figure-unavailable tex-fallback');
const panel = figureNodes.find(node => node.cls === 'figure-panel-caption' && words(node).includes('Second panel'));
const figLink = figureNodes.find(node => node.tag === 'button' && node.text === 'Figure 1.1.4(b)');
assert.equal(previewImage.src, 'api/annotations/fixture/figure?source_id=fig%3Aline');
assert.equal(previewImage.hidden, true);
assert(!unavailable.hidden);
previewImage.events.load();
assert.equal(previewImage.hidden, false);
assert.equal(unavailable.hidden, true);
assert.equal(words(figureNodes.find(node => node.tag === 'figcaption')), 'Figure 1.1.4. Both panels(a) First panel(b) Second panel');
assert(!figureNodes.some(node => ['pre','details'].includes(node.tag)));
assert.deepEqual(figureNodes.filter(node => node.cls === 'section-heading').map(words),
  ['1 Introduction','1.1 Using Figure 1.1.4(b)','1.2 Next topic','Interlude','2 Next','A Background','A.1 Details']);
assert.deepEqual(figureNodes.filter(node => node.cls === 'environment-title').map(words),
  ['Remark 1.0.1. ', 'Lemma 1.1.2. ', 'Lemma. ', 'Lemma 1.1.3. ', 'Theorem 1.2.1. ', 'Example 2.0.1. ', 'Proposition A.1.1. ']);
const definitionHeading = figureNodes.find(node => node.cls === 'source-title snippet-environment-title');
assert.equal(words(definitionHeading), 'Definition 1.1.1 (Setup)');
const equation = figureNodes.find(node => node.cls === 'numbered-equation');
assert(equation.text.includes(String.raw`\tag{1.1.5}`));
const referencesByLabel = new Map(figureNodes.filter(node => node.cls === 'source-reference').map(node => [node.title, node]));
let figureDestination;
document.getElementById = id => ({scrollIntoView() { figureDestination = id; }});
figLink.events.click();
assert.equal(figureDestination, panel.id);
referencesByLabel.get('def:setup').events.click();
assert.equal(figureDestination, definitionHeading.id);
assert.equal(referencesByLabel.get('lem:second').text, 'Lemma 1.1.3');
assert.equal(referencesByLabel.get('eq:demo').text, '(1.1.5)');
referencesByLabel.get('eq:demo').events.click();
assert.equal(figureDestination, equation.id);
assert(!figureNodes.some(node => node.text?.includes('\\appendix')));
renderArticle({sources:[paperSource, figureSource, definitionSource, lemmaSource], article:previewRows, files:[]}, null);
assert(nodes(container).some(node => node.cls === 'source-title snippet-environment-title'
  && words(node) === 'Definition 1.1.1 (Setup)'));
assert(nodes(container).some(node => node.cls === 'numbered-equation' && node.text === equation.text));
const embeddedMatch = {source_id:'eq:height',module:'Height',declaration:'height',explanation:'Equation judgment'};
renderArticle({sources:[...sourceMap.values()],article:segmented,files:[],file_origin:'artifact'},
  {matches:[{...original,source_id:'parent'},embeddedMatch]});
assert.equal(nodes(container).filter(node=>node.cls==='article-row').length, 1);
assert.equal(nodes(container).filter(node=>node.cls==='embedded-equation').length, 1);
assert.equal(nodes(container).filter(node=>node.cls==='match').length, 2);
assert(nodes(container).some(node=>node.tag==='pre' && node.text===sourceMap.get('eq:height').text));
const embeddedButton = nodes(container).find(node=>node.cls==='source-link' && node.text==='height');
embeddedButton.events.click();
assert.equal(nodes(container).filter(node=>node.cls==='match')[1].selected,'selected');
const strandBackground = {documents:[{role:'notation',name:'section-2-context.tex',
  text:String.raw`\begin{equation}\label{eq:strandPushforwardChains}C=D.\end{equation}`}]};
renderArticle({sources:[{id:'lem:strand',text:strandLemma}], reader_context:strandBackground, files:[]}, null);
const backgroundDetail = nodes(container).find(node => node.cls === 'context-equation');
let destination;
document.getElementById = id => ({scrollIntoView() { destination = id; }});
const backgroundButton = nodes(container).find(node => node.cls === 'source-reference');
assert.equal(backgroundButton.text, 'Equation (Section 2)');
backgroundButton.events.click();
assert.equal(backgroundDetail.open, true);
assert.equal(destination, backgroundDetail.id);
'''
        assets = dashboard.viewer_server.ASSETS
        subprocess.run([shutil.which("node"), "-e", script, str(assets / "article.js"),
                        str(assets / "annotations.js")], check=True)

    def test_http_rejects_traversal_credentials_links_and_cross_site_requests(self):
        self.fixture()
        secret = self.root / "private.lean"
        secret.write_text("private content", encoding="utf-8")
        with self.subTest("linked Lean file"):
            make_symlink(self.run / "project/Escape.lean", secret)
        (self.run / "project/.lake").mkdir()
        (self.run / "project/.lake/Hidden.lean").write_text("dependency cache", encoding="utf-8")
        (self.run / "config.local.json").write_text('{"secret":"private"}', encoding="utf-8")
        directory_link(self.state / "runs/link", self.run)
        self.start_server()
        for path in (
            "/api/runs/..", "/api/runs/link", "/api/runs/test-run/code?file=../config.local.json",
            "/api/runs/test-run/code?file=Escape.lean", "/api/runs/test-run/code?file=.lake/Hidden.lean",
            "/api/runs/test-run/code?file=%2Fetc%2Fpasswd", "/config.local.json",
            "/api/runs/test-run/log?round=round-0001&kind=../../config.local.json",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request("/api/runs", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(self.request("/api/runs", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("/api/runs", method="POST")[0], 403)
        self.assertEqual(self.view.detail(self.run.name)["files"], ["Proof.lean"])

    def test_http_human_review_records_explicit_decisions_for_displayed_artifact(self):
        state, sources, report, verification = self.fixture()
        identity = catalog.admit(self.db, run_id=self.run.name, project=self.run / "project", sources=sources,
                                 correspondence=report, verification=verification, provenance={"authority": "fixture"})
        state.update(status="model_matched", artifact=identity)
        atomic_json(self.run / "run.json", state)
        self.start_server()
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        review = {"artifact": identity, "decision": "approve", "reviewer": "Fixture reviewer", "note": "Checked the equality"}
        def submit(value, extra_headers=None):
            return self.request("/api/runs/test-run/review", method="POST", headers=extra_headers or headers,
                                body=json.dumps(value))
        for change in ({"artifact": "stale"}, {"reviewer": " "}, {"note": ""}, {"decision": "unknown"}):
            self.assertEqual(submit(dict(review, **change))[0], 422)
        for bad_headers in ({"Content-Type": "application/json"},
                            dict(headers, Origin="https://attacker.example"),
                            dict(headers, **{"Sec-Fetch-Site": "cross-site"}),
                            dict(headers, Host="attacker.example"),
                            dict(headers, **{"Content-Type": "text/plain"})):
            self.assertIn(submit(review, bad_headers)[0], (403, 422))
        self.assertEqual(self.view.detail(self.run.name)["human_review"], "pending")
        status, _, body = submit(review)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["artifact"], identity)
        result = self.view.detail(self.run.name)
        self.assertEqual(result["human_review"], "approve")
        self.assertEqual(result["catalog"]["human_reviews"][0]["note"], "Checked the equality")
        self.assertEqual(submit(dict(review, decision="request_changes", note="Check assumptions"))[0], 200)
        result = self.view.detail(self.run.name)
        self.assertEqual(result["human_review"], "request_changes")
        self.assertEqual(len(result["catalog"]["human_reviews"]), 2)

    def test_shared_library_annotation_reader_and_version_bound_review(self):
        _, sources, report, verification = self.fixture()
        sources[0]["path"] = "tags/number.tex"
        sources.append({"id": "nat", "path": "tags/article.tex", "text": r"\input{number} After the lemma."})
        report["context_only"] = [{"source_id": "nat", "reason": "Includes the checked lemma."}]
        repo = self.run / "project"
        library.git(repo, "init", "-q")
        (repo / "notes").mkdir()
        bib = repo / "notes/references.bib"
        bib.write_text(r'@book{Coxeter, author = {Bj{\"o}rner, Anders}, title = {Coxeter groups}, year = {2005}}',
                       encoding="utf-8")
        figure = {"id": "fig:line", "path": "notes/tags/fig_line.tex",
                  "text": r"\begin{tikzpicture}\draw (0,0) -- (1,1);\end{tikzpicture}"}
        local_figure = {**figure, "id": "fig:local", "path": "notes/tags/fig_local.tex",
                        "text": figure["text"].replace("(1,1)", "(2,1)")}
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"/>'
        preview = repo / "notes/tags/figures/line.svg"
        preview.parent.mkdir(parents=True)
        (repo / figure["path"]).write_text(figure["text"], encoding="utf-8")
        (repo / local_figure["path"]).write_text(local_figure["text"], encoding="utf-8")
        preview.write_bytes(svg)
        sources.extend((figure, local_figure))
        report["context_only"].extend({"source_id": source["id"], "reason": "Illustration."}
                                      for source in (figure, local_figure))
        library.git(repo, "add", ".")
        library.git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@localhost", "commit", "-m", "Article edition")
        article_revision = library.clean_revision(repo)
        bib.write_text("@book{Coxeter, title = {Later edition title}}", encoding="utf-8")
        preview.write_bytes(svg.replace(b"32 32", b"64 64"))
        (repo / "notation.tex").write_text(r"\newcommand{\NN}{\mathbb N}", encoding="utf-8")
        library.git(repo, "add", ".")
        library.git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@localhost", "commit", "-m", "Audited version")
        revision = library.clean_revision(repo)
        document = {"article": {"id": "nat", "revision": article_revision, "repository": "paper",
                                "manifest": "notes/manifest.json", "sources": sources},
                    "library": {"name": "Proofs", "revision": revision},
                    "correspondence": report, "verification": verification}
        identity = library.publish(self.db, document, self.run)
        api = "/api/annotations/" + identity
        self.start_server({"project": str(repo), "name": "Proofs", "articles": {"paper": str(repo)},
                           "article_preambles": {"nat": "notation.tex"}})
        self.assertEqual(self.request("/articles")[0], 200)
        self.assertEqual(json.loads(self.request("/api/annotations?declaration=identity")[2])[0]["id"], identity)
        self.assertEqual(json.loads(self.request(api)[2])["human_review"], "pending")
        (repo / "Proof.lean").write_text("-- Working copy has moved", encoding="utf-8")
        bib.write_text("@book{Coxeter, title = {Working copy title}}", encoding="utf-8")
        original = json.loads(self.request(api + "/source?module=Proof&declaration=identity")[2])
        self.assertIn("theorem identity", original["source"])
        reader = json.loads(self.request(api + "/presentation")[2])
        self.assertEqual(reader["macros"]["NN"]["body"], r"\mathbb N")
        self.assertEqual(reader["bibliography"]["Coxeter"]["label"], "Björner 2005")
        self.assertEqual(reader["bibliography"]["Coxeter"]["title"], "Coxeter groups")
        self.assertEqual(reader["figures"], ["fig:line"])
        status, image_headers, body = self.request(api + "/figure?source_id=fig%3Aline")
        self.assertEqual((status, body), (200, svg))
        self.assertEqual(image_headers["Content-Type"], "image/svg+xml")
        self.assertIn("sandbox", image_headers["Content-Security-Policy"])
        self.assertEqual(self.request(api + "/figure?source_id=../fig_line.tex")[0], 404)
        local_url = api + "/figure?source_id=fig%3Alocal"
        self.assertEqual(self.request(local_url)[0], 404)
        checksum = hashlib.sha256(local_figure["text"].encode()).hexdigest()
        cached = self.state / "figure-previews" / article_revision / (checksum + ".svg")
        cached.parent.mkdir(parents=True)
        cached.write_bytes(svg.replace(b"32 32", b"45 45"))
        self.assertEqual(json.loads(self.request(api + "/presentation")[2])["figures"], ["fig:line", "fig:local"])
        self.assertEqual(self.request(local_url)[2], cached.read_bytes())
        self.assertEqual([(r["source_id"], r["text"].strip()) for r in reader["rows"]],
                         [("nat", ""), ("nat:identity", "Every natural number equals itself."),
                          ("nat", "After the lemma."), ("fig:line", figure["text"]), ("fig:local", local_figure["text"])])
        self.assertEqual(json.loads(self.request(api)[2])["article"]["sources"], sources)
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        decision = json.dumps({"decision": "request_changes", "reviewer": "Fixture", "note": "Explain quantification"})
        self.assertEqual(self.request(api + "/review", "POST", {}, decision)[0], 403)
        self.assertEqual(self.request(api + "/review", "POST", headers, decision)[0], 200)
        self.assertEqual(json.loads(self.request(api)[2])["human_review"], "request_changes")

    def test_retained_article_reads_its_original_lean_revision_in_active_workspace(self):
        _, sources, report, verification = self.fixture()
        repo = self.run / "project"
        library.git(repo, "init", "-q")
        library.git(repo, "add", ".")
        library.git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@localhost", "commit", "-m", "Audited version")
        revision = library.clean_revision(repo)
        original = {"article": {"id": sources[0]["id"], "revision": revision, "sources": sources},
                    "library": {"name": "Proofs", "revision": revision}, "correspondence": report,
                    "verification": verification}
        archive_state = self.root / "archive"
        archive_db = archive_state / "catalog.sqlite"
        allowed = library.publish(archive_db, original, self.run)
        hidden = library.publish(archive_db, {**original, "article": {**original["article"], "id": "unrelated"}}, self.run)
        archive_spec = {"name": "Proofs", "project": str(repo), "read_only": True}
        archive = dashboard.Workspace("Archive", "/archive", None, {"state_dir": archive_state, "library": archive_spec})
        tropical = dashboard.Workspace("Tropical", "/tropical", None, {
            "state_dir": self.state,
            "library": {"retained_articles": {"workspace": "Archive", "articles": [sources[0]["id"]]}},
        })
        self.start_server(workspaces=[archive, tropical])
        (row,) = json.loads(self.request("/tropical/api/articles")[2])
        self.assertEqual(row["id"], allowed)
        self.assertTrue(row["retained"])
        path = "/tropical/api/annotations/" + allowed
        data = json.loads(self.request(path, headers={"Host": f"localhost:{self.port}"})[2])
        self.assertTrue(data["read_only"])
        self.assertEqual(data["library_base"], "/archive/")
        self.assertEqual(data["library"]["revision"], revision)
        self.assertEqual(self.request(path + "/presentation")[0], 200)
        self.assertIn(b"theorem identity", self.request(path + "/source?module=Proof&declaration=identity")[2])
        self.assertNotIn("library_base", json.loads(self.request(path + "?download=1")[2]))
        self.assertEqual(self.request("/tropical/api/annotations/" + hidden)[0], 404)
        self.assertEqual(self.request("/archive/api/annotations/" + hidden)[0], 200)
        self.assertFalse(self.db.exists())

    def test_moved_annotation_uses_local_verified_evidence_without_an_archive_workspace(self):
        _, sources, report, verification = self.fixture()
        archived_revision, current_revision = "a" * 40, "b" * 40
        article = {"id": sources[0]["id"], "revision": "source", "repository": "paper", "sources": sources}
        original = {"article": article, "library": {"name": "OldLibrary", "revision": archived_revision},
                    "correspondence": report, "verification": verification, "legacy": {"run": "original-run"}}
        identity = library.publish(self.db, original, self.run)
        code = (self.run / "project/Proof.lean").read_text(encoding="utf-8")
        with catalog.database(self.db) as db:
            db.execute("INSERT INTO retained_annotations(annotation,preamble) VALUES (?,?)",
                       (identity, r"\newcommand{\NN}{\mathbb N}"))
            db.execute("INSERT INTO retained_lean_sources VALUES (?,?,?,?,?,NULL)",
                       ("OldLibrary", archived_revision, "Proof", "Proof.lean", code))
            db.execute("INSERT INTO library_heads VALUES (?,?)", ("NewLibrary", current_revision))
        self.start_server({"name": "NewLibrary", "project": str(self.root / "unavailable-checkout")})
        path = "/api/annotations/" + identity
        self.assertTrue(json.loads(self.request("/api/articles")[2])[0]["retained"])
        document = json.loads(self.request(path)[2])
        self.assertTrue(document["read_only"] and document["retained"])
        self.assertNotIn("retained", json.loads(self.request(path + "?download=1")[2]))
        reader = json.loads(self.request(path + "/presentation")[2])
        self.assertEqual(reader["macros"]["NN"]["body"], r"\mathbb N")
        exact = "/api/library/explorer?module=Proof&declaration=identity&revision=" + archived_revision
        self.assertEqual(json.loads(self.request(exact)[2])["node"]["axioms"], [])
        source = path + "/source?module=Proof&declaration=identity"
        self.assertEqual(json.loads(self.request(source)[2])["source"], code)
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        self.assertEqual(self.request(path + "/review", "POST", headers, "{}")[0], 422)

        with closing(sqlite3.connect(library_index.database(self.state))) as db, db:
            db.executescript(library_index.SCHEMA)
            db.execute("INSERT INTO modules VALUES (?,?,?,?,?)",
                       ("NewLibrary", current_revision, "Moved", "version", "Moved.lean"))
            db.execute("INSERT INTO declarations VALUES (?,?,?,?,?,?,?)",
                       ("version", "identity", "Theorem", "", "null", "[]", "[]"))
        self.assertEqual(json.loads(self.request(exact)[2])["current_module"], "Moved")
        self.assertEqual(json.loads(self.request(source)[2])["current_declaration"],
                         {"module": "Moved", "revision": current_revision, "declaration": "identity"})
        with catalog.database(self.db) as db:
            active = {**original, "article": {**article, "revision": "updated-source"},
                      "library": {"name": "NewLibrary", "revision": current_revision}}
            successor, replaced = library.insert_successor(db, active, self.run, None)
        self.assertEqual(replaced, {identity})
        self.assertEqual(library.annotations(self.db, identity=successor)["revision_of"], identity)

    def test_snippet_reference_resolves_to_the_published_article_in_the_same_edition(self):
        _, sources, report, verification = self.fixture()
        def publish(article, edition, passages, match):
            doc = {"article": {"id": article, "revision": edition, "sources": passages},
                   "library": {"name": "Proofs", "revision": "lean"},
                   "correspondence": dict(report, matches=[dict(report["matches"][0], source_id=match)]),
                   "verification": verification}
            return library.publish(self.db, doc, self.run)
        target = publish("nat:identity", "edition-a", sources, "nat:identity")
        publish("larger-article", "edition-a", sources, "nat:identity")
        publish("nat:identity", "edition-b", sources, "nat:identity")
        tex = r"See \snip{the \emph{identity}}{nat:identity} and \snip{an open question}{unknown}."
        origin = publish("intro", "edition-a", [{"id": "intro", "text": tex}], "intro")
        self.start_server()
        _, _, body = self.request("/api/annotations/" + origin + "/presentation")
        reader = json.loads(body)
        self.assertEqual(reader["snippet_targets"], {"nat:identity": target})
        self.assertEqual(reader["rows"][0]["text"], tex)

    def test_pair_review_only_applies_to_its_source_and_declaration(self):
        state, sources, report, verification = self.fixture()
        second = dict(sources[0], id="other:identity")
        sources.append(second)
        first = report["matches"][0]
        report["matches"].append(dict(first, source_id=second["id"]))
        artifact = catalog.admit(self.db, run_id=self.run.name, project=self.run / "project", sources=sources,
                                 correspondence=report, verification=verification, provenance={"authority": "fixture"})
        atomic_json(self.run / "run.json", dict(state, artifact=artifact))
        self.start_server()
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        review = dict(first, reviewer="Reviewer", decision="approve", artifact=artifact, note="")
        def submit(**change):
            return self.request("/api/runs/test-run/pair-review", method="POST", headers=headers,
                                body=json.dumps(dict(review, **change)))[0]
        for change in ({"artifact": "stale"}, {"module": "Other"}, {"source_id": "unknown"},
                       {"declaration": "other"}, {"reviewer": " "}, {"decision": "request_changes"}):
            self.assertEqual(submit(**change), 422)
        self.assertEqual(submit(), 200)
        self.assertEqual(submit(decision="request_changes", note="Check the quantifier"), 200)
        result = self.view.detail(self.run.name)
        self.assertEqual(result["human_review"], "pending")
        history = result["catalog"]["pair_reviews"]
        self.assertEqual([r["source_id"] for r in history], [first["source_id"]] * 2)
        self.assertEqual([r["decision"] for r in history], ["approve", "request_changes"])
        self.assertEqual(catalog.export(self.db, artifact)["pair_reviews"], history)

    def test_explorer_reads_only_an_index_for_the_displayed_artifact(self):
        overlay = self.annotated_fixture()
        artifact = overlay["artifact"]
        node = {"name": "identity", "components": ["Nat"]}
        self.assertFalse(self.view.explorer_node(self.run.name, "identity")["indexed"])
        with closing(sqlite3.connect(self.run / "explorer.sqlite")) as db, db:
            db.execute("CREATE TABLE metadata(artifact TEXT)")
            db.execute("INSERT INTO metadata VALUES(?)", (artifact,))
            db.execute("CREATE TABLE nodes(name TEXT PRIMARY KEY, node TEXT)")
            db.execute("INSERT INTO nodes VALUES(?,?)", ("identity", json.dumps(node)))
        self.assertEqual(self.view.explorer_node(self.run.name, "identity")["node"], node)
        self.assertIsNone(self.view.explorer_node(self.run.name, "outside")["node"])
        with closing(sqlite3.connect(self.run / "explorer.sqlite")) as db, db:
            db.execute("UPDATE metadata SET artifact='different'")
        with self.assertRaisesRegex(ValueError, "another artifact"):
            self.view.explorer_node(self.run.name, "identity")

    def test_prepare_explorer_runs_in_background_and_reports_errors(self):
        artifact = self.annotated_fixture()["artifact"]
        atomic_json(self.run / "config.local.json", {"database": str(self.db)})
        self.start_server()
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        started, release = threading.Event(), threading.Event()
        def prepare(directory, expected_artifact):
            started.set()
            release.wait(5)
            self.assertEqual(expected_artifact, artifact)
            raise ValueError("fixture build failure")
        def submit(value, request_headers=headers):
            return self.request("/api/runs/test-run/prepare-explorer", method="POST",
                                headers=request_headers, body=json.dumps({"artifact": value}))[0]
        self.addCleanup(release.set)
        with patch("autoformalizer.dashboard.explorer.prepare", side_effect=prepare) as worker:
            self.assertEqual(submit("stale"), 422)
            self.assertEqual(submit(artifact, {"Content-Type": "application/json"}), 403)
            self.assertEqual(submit(artifact), 202)
            self.assertTrue(started.wait(3))
            self.assertEqual(submit(artifact), 202)
            self.assertEqual(worker.call_count, 1)
            status, _, body = self.request("/api/runs/test-run/changes")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["explorer_job"]["status"], "running")
            release.set()
            import time
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                _, _, body = self.request("/api/runs/test-run/changes")
                job = json.loads(body)["explorer_job"]
                if job["status"] != "running":
                    break
                time.sleep(.01)
            self.assertEqual(job["status"], "error")
            self.assertIn("fixture build failure", job["error"])

    def test_component_review_requires_indexed_origin_and_preserves_pair_status(self):
        artifact = self.annotated_fixture()["artifact"]
        node = {"name": "Nat", "module": "Init.Prelude"}
        with closing(sqlite3.connect(self.run / "explorer.sqlite")) as db, db:
            db.execute("CREATE TABLE metadata(artifact TEXT)")
            db.execute("INSERT INTO metadata VALUES(?)", (artifact,))
            db.execute("CREATE TABLE nodes(name TEXT PRIMARY KEY, node TEXT)")
            db.execute("INSERT INTO nodes VALUES(?,?)", ("Nat", json.dumps(node)))
        self.start_server()
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        review = dict(artifact=artifact, module="Init.Prelude", declaration="Nat",
                      decision="approve", reviewer="Local reviewer", note="")
        def submit(**changes):
            return self.request("/api/runs/test-run/component-review", method="POST", headers=headers,
                                body=json.dumps(dict(review, **changes)))[0]
        for change in ({"module": "Mathlib"}, {"declaration": "N"}, {"artifact": "stale"}):
            self.assertEqual(submit(**change), 422)
        self.assertEqual(submit(), 200)
        self.assertEqual(submit(decision="pending"), 200)
        exported = catalog.export(self.db, artifact)
        self.assertEqual([r["decision"] for r in exported["component_reviews"]], ["approve", "pending"])
        self.assertEqual(exported["pair_reviews"], [])

    def test_http_review_cannot_create_a_catalog_for_an_unadmitted_run(self):
        self.fixture()
        self.start_server()
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        review = {"artifact": "missing", "decision": "approve", "reviewer": "Reviewer", "note": "Checked"}
        status, _, _ = self.request("/api/runs/test-run/review", method="POST", headers=headers, body=json.dumps(review))
        self.assertEqual(status, 422)
        self.assertFalse(self.db.exists())

    def test_matched_statement_expands_nested_sources_once_and_preserves_quote(self):
        sources = [{"id": "article", "text": r"Before\input{lemma}\input{lemma}After"},
                   {"id": "lemma", "text": "Let $n$ satisfy\n" + r"\input{equation}" + "\nThen it is even."},
                   {"id": "equation", "text": "$n=2k$"}]
        matches = [{"source_id": "lemma", "module": "M", "declaration": "even", "source_excerpt": "it is even"},
                   {"source_id": "equation", "module": "M", "declaration": "twice"}]
        doc = {"article": {"id": "article", "sources": sources}, "correspondence": {"matches": matches}}
        rows = dashboard.article(sources, keep_containers=True)
        result = matched_passage(doc, rows, 0)
        self.assertEqual(result["text"].count("$n=2k$"), 1)
        self.assertNotIn("After", result["text"])
        self.assertEqual(result["excerpt"], "it is even")
        self.assertEqual(matched_passage(doc, rows, 1)["text"], "$n=2k$")
        with self.assertRaises(ValueError):
            matched_passage(doc, rows, -1)

    def test_article_expands_retained_inputs_in_order_without_changing_sources(self):
        sources = [
            {"id": "art:example", "text": "%name:\"An article\"\nBefore \\input{def_fact.tex} Middle \\input{def_fact} After"},
            {"id": "def:fact", "text": "%label:\"def:fact\"\nA fact $x=x$."},
            {"id": "other", "text": "Unreferenced appendix."},
        ]
        original = json.dumps(sources)
        rows = dashboard.article(sources)
        self.assertEqual([row["source_id"] for row in rows],
                         ["art:example", "def:fact", "art:example", "def:fact", "art:example", "other"])
        self.assertEqual([row["text"].strip() for row in rows],
                         ["Before", "A fact $x=x$.", "Middle", "A fact $x=x$.", "After", "Unreferenced appendix."])
        self.assertEqual(json.dumps(sources), original)

    def test_article_reports_missing_ambiguous_and_recursive_inputs(self):
        sources = [
            {"id": "a", "text": r"\input{b}\input{/etc/passwd}\input{../private}\input{dup_name}"},
            {"id": "b", "text": r"\input{a}"},
            {"id": "dup:name", "text": "First"},
            {"id": "dup_name", "text": "Second"},
        ]
        rows = dashboard.article(sources)
        warnings = [row["warning"] for row in rows if row.get("warning")]
        self.assertTrue(any("Recursive" in warning for warning in warnings))
        for name in ("/etc/passwd", "../private", "dup_name"):
            self.assertTrue(any(name in warning for warning in warnings))
        self.assertLess(len(rows), 20)

    def test_article_resolves_hyphenated_labels_and_preserves_collisions(self):
        sources = [
            {"id": "art:example", "text": r"Before \input{def_tangent_lattice.tex} After"},
            {"id": "def:tangent-lattice", "text": "The retained tangent lattice definition."},
        ]
        original = json.dumps(sources)
        rows = dashboard.article(sources)
        self.assertEqual([r['source_id'] for r in rows], ['art:example', 'def:tangent-lattice', 'art:example'])
        self.assertFalse(any(r.get('warning') for r in rows))
        self.assertEqual(json.dumps(sources), original)
        sources.append({'id': 'def:tangent_lattice', 'text': 'A different source with a colliding filename.'})
        rows = dashboard.article(sources)
        self.assertTrue(any('ambiguous' in r.get('warning', '') for r in rows if r.get('warning')))
        self.assertEqual({r['source_id'] for r in rows}, {s['id'] for s in sources})

    def test_article_ignores_commented_inputs_and_keeps_unknown_tex(self):
        rows = dashboard.article([
            {"id": "a", "text": "% \\input{b}\nKeep \\unknown{value} and 10\\%."},
            {"id": "b", "text": "Separate."},
        ])
        self.assertEqual(len(rows), 2)
        self.assertIn(r"\unknown{value}", rows[0]["text"])
        self.assertIn(r"10\%", rows[0]["text"])

    def test_article_and_local_math_assets_are_available_over_http(self):
        self.fixture()
        self.start_server()
        status, _, body = self.request("/api/runs/test-run")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["article"][0]["source_id"], "nat:identity")
        for asset in ("/article.js", "/mathjax-config.js", "/vendor/tex-svg.js"):
            status, headers, body = self.request(asset)
            self.assertEqual(status, 200)
            self.assertIn("script-src 'self';", headers["Content-Security-Policy"])
            self.assertTrue(body)

    def test_logs_are_bounded_and_keep_the_latest_diagnostics(self):
        self.fixture()
        (self.run / "round-0001/build.log").write_text("start\n" + "x" * 100000 + "\nlatest failure", encoding="utf-8")
        result = self.view.log(self.run.name, "round-0001", "build")
        self.assertTrue(result["truncated"])
        self.assertTrue(result["text"].endswith("latest failure"))
        self.assertEqual(len(result["text"]), 64 * 1024)

    def test_compact_declaration_endpoint_keeps_exact_module_available(self):
        self.fixture()
        self.start_server()
        status, _, body = self.request('/api/runs/test-run/code?file=Proof.lean&declaration=identity')
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result['preview']['text'], 'theorem identity (n : Nat) : n = n')
        self.assertTrue(result['preview']['proof_hidden'])
        self.assertEqual(result['text'], (self.run / 'project/Proof.lean').read_bytes().decode('utf-8'))
        status, _, body = self.request('/api/runs/test-run/code?file=Proof.lean&declaration=missing')
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['preview']['available'])

    def test_batch_previews_read_one_module_and_do_not_return_full_source(self):
        self.fixture()
        with patch.object(self.view, 'code', wraps=self.view.code) as code:
            result = self.view.previews(self.run.name, 'Proof.lean', ['identity', 'missing'])
        self.assertEqual(code.call_count, 1)
        self.assertNotIn('text', result)
        self.assertEqual(result['previews']['identity']['text'], 'theorem identity (n : Nat) : n = n')
        self.assertFalse(result['previews']['missing']['available'])
        self.start_server()
        status, _, body = self.request('/api/runs/test-run/previews?file=Proof.lean&declaration=identity&declaration=missing')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), result)
        self.assertEqual(self.request('/api/runs/test-run/previews?file=Proof.lean')[0], 422)
        self.assertEqual(self.request('/api/runs/test-run/previews?file=../private.lean&declaration=identity')[0], 404)
        with self.assertRaises(ValueError):
            self.view.previews(self.run.name, 'Proof.lean', ['identity'] * 33)

    def test_change_check_tracks_working_code_evidence_context_and_worker(self):
        self.fixture()
        previous = self.view.changes(self.run.name)
        self.assertEqual(previous['revision'], self.view.changes(self.run.name)['revision'])
        self.assertEqual(previous['revision'], self.view.detail(self.run.name)['revision'])
        for name, text in [('round-0001/build.log', 'New build output'),
                           ('reader-context.local.json', '{}'), ('fine-correspondence.json', '{}'),
                           ('round-0002/build.json', '{}')]:
            path = self.run / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
            current = self.view.changes(self.run.name)
            self.assertNotEqual(previous['revision'], current['revision'])
            self.assertEqual(previous['code_revision'], current['code_revision'])
            previous = current
        (self.run / 'project/Proof.lean').write_text('def replacement := 1\n', encoding="utf-8")
        current = self.view.changes(self.run.name)
        self.assertNotEqual(previous['code_revision'], current['code_revision'])
        self.assertEqual(self.view.declarations(self.run.name)['declarations'][0]['name'], 'replacement')
        (self.run / 'project/Proof.lean').write_text('def later := 2\n', encoding="utf-8")
        self.assertEqual(self.view.declarations(self.run.name)['declarations'][0]['name'], 'later')
        with worker_lock(self.run / "run.lock"):
            active = self.view.changes(self.run.name)
            self.assertTrue(active['worker_active'])
        self.assertNotEqual(active['revision'], self.view.changes(self.run.name)['revision'])

    def test_change_check_does_not_decode_stored_project_and_cache_is_isolated(self):
        overlay = self.annotated_fixture()
        identity = overlay['artifact']
        with patch.object(self.view, '_artifact', wraps=self.view._artifact) as load:
            original = self.view.code(self.run.name, 'Proof.lean')
            self.assertEqual(self.view.code(self.run.name, 'Proof.lean'), original)
            self.assertEqual(load.call_count, 1)
            exposed = self.view.artifact(identity, project=True)
            exposed['project'].clear()
            self.assertEqual(self.view.code(self.run.name, 'Proof.lean'), original)
            self.assertEqual(load.call_count, 1)
        with patch.object(self.view, '_artifact', side_effect=AssertionError('Change check decoded an artifact')):
            before = self.view.changes(self.run.name)
            self.assertEqual(self.view.changes(self.run.name), before)
        catalog.record_human_review(self.db, identity, 'request_changes', 'Reviewer', 'A new decision')
        self.assertNotEqual(before['revision'], self.view.changes(self.run.name)['revision'])
        self.assertEqual(self.view.detail(self.run.name)['human_review'], 'request_changes')
        self.assertEqual(self.view.code(self.run.name, 'Proof.lean'), original)

    def test_wal_review_invalidates_cached_human_decisions(self):
        overlay = self.annotated_fixture()
        with closing(sqlite3.connect(self.db)) as db, db:
            self.addCleanup(db.close)
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('BEGIN')
            db.execute('SELECT count(*) FROM human_reviews').fetchone()
            before = self.view.changes(self.run.name)
            self.assertEqual(self.view.detail(self.run.name)['human_review'], 'approve')
            main_stamp = dashboard.file_stamp(self.db)
            catalog.record_human_review(self.db, overlay['artifact'], 'request_changes', 'Reviewer', 'Check hypotheses')
            self.assertEqual(dashboard.file_stamp(self.db), main_stamp)
            self.assertNotEqual(before['revision'], self.view.changes(self.run.name)['revision'])
            self.assertEqual(self.view.detail(self.run.name)['human_review'], 'request_changes')

    def test_static_assets_revalidate_and_run_responses_are_not_browser_cached(self):
        self.fixture()
        self.start_server()
        for path in ('/', '/app.js', '/vendor/tex-svg.js'):
            status, headers, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertIn('no-cache', headers['Cache-Control'])
            self.assertTrue(body)
            status, reused, body = self.request(path, headers={'If-None-Match': headers['ETag']})
            self.assertEqual(status, 304)
            self.assertEqual(body, b'')
            self.assertEqual(reused['ETag'], headers['ETag'])
        for path in ('/api/runs', '/api/runs/test-run', '/api/runs/test-run/changes'):
            status, headers, _ = self.request(path)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')

    def test_asset_revalidation_reuses_connection_and_errors_close_unread_bodies(self):
        self.start_server()
        connection = HTTPConnection('127.0.0.1', self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request('GET', '/app.js')
        response = connection.getresponse()
        etag = response.getheader('ETag')
        self.assertEqual(response.version, 11)
        self.assertEqual(response.status, 200)
        response.read()

        socket = connection.sock
        connection.request('GET', '/app.js', headers={'If-None-Match': etag})
        response = connection.getresponse()
        self.assertEqual(response.status, 304)
        self.assertEqual(response.read(), b'')
        self.assertIs(connection.sock, socket)
        connection.request('POST', '/api/runs/test-run/review', body='unread',
                           headers={'Content-Type': 'application/json'})
        response = connection.getresponse()
        self.assertEqual(response.status, 403)
        self.assertEqual(response.getheader('Connection'), 'close')
        response.read()

    def test_cancelled_browser_requests_do_not_retry_sending_an_error(self):
        server = dashboard.make_server(self.state, port=0)
        self.addCleanup(server.server_close)
        for failure in ([BrokenPipeError()], [None, ConnectionResetError()]):
            handler = server.RequestHandlerClass.__new__(server.RequestHandlerClass)
            handler.request_version = 'HTTP/1.1'
            handler.requestline = 'GET /api/runs HTTP/1.1'
            handler.wfile = Mock()
            handler.wfile.write.side_effect = failure
            handler.send(200, b'Retained evidence')
            self.assertTrue(handler.close_connection)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for dashboard client behavior checks')
    def test_client_batches_previews_and_serializes_refreshes(self):
        subprocess.run([shutil.which('node'), str(Path(__file__).with_name('dashboard_client.cjs')),
                        str(dashboard.ASSETS), str(dashboard.viewer_server.ASSETS)], check=True)


if __name__ == "__main__":
    unittest.main()
