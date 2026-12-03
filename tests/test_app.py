import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from link_fixtures import directory_link, make_symlink

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import agents, app, bridges, catalog, dashboard, explorer, verify
from autoformalizer.files import atomic_json, copy_project, digest, project_files, read_atomic_json, read_sources
from autoformalizer.locking import worker_lock

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/arithmetic"
LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


def matching():
    return {"verdict": "match", "summary": "Both universal natural-number identities match.", "unmatched": [],
            "matches": [{"source_id": "nat:add_zero", "module": "Formalization", "declaration": "Example.add_zero", "explanation": "All natural numbers, with exactly the requested identity."},
                        {"source_id": "nat:add_comm", "module": "Formalization", "declaration": "Example.add_comm", "explanation": "Both variables range over all natural numbers."}]}


GOOD = """import Std
namespace Example
theorem add_zero (n : Nat) : n + 0 = n := Nat.add_zero n
theorem add_comm (m n : Nat) : m + n = n + m := Nat.add_comm m n
end Example
"""


class Contracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sources = read_sources([EXAMPLE / "statements.json"])

    @unittest.skipUnless(os.name == "nt", "Windows sharing during atomic replacement")
    def test_status_read_retries_a_transient_sharing_error(self):
        path = self.root / "status.json"
        with patch.object(Path, "read_bytes", side_effect=[PermissionError(13, "Access denied"), b'{"round":2}']):
            self.assertEqual(read_atomic_json(path), {"round": 2})
        with (patch.object(Path, "read_bytes", side_effect=PermissionError(13, "Access denied")),
              patch("autoformalizer.files.time.monotonic", side_effect=[0, 2])):
            with self.assertRaises(PermissionError):
                read_atomic_json(path)

    def test_match_must_cover_all_original_ids(self):
        value = matching()
        value["matches"].pop()
        with self.assertRaisesRegex(ValueError, "every requested statement"):
            verify.validate_matches(value, self.sources)

    def test_unknown_ids_and_injectable_names_rejected(self):
        for key, value in (("source_id", "invented"), ("declaration", "X\n#print axioms True.intro"), ("module", "../Formalization")):
            report = matching()
            report["matches"][0][key] = value
            with self.assertRaises(ValueError):
                verify.validate_matches(report, self.sources)

    def test_match_cannot_hide_an_unmatched_claim(self):
        report = matching()
        report["unmatched"] = [{"source_id": "nat:add_zero", "reason": "not proved"}]
        with self.assertRaises(ValueError):
            verify.validate_matches(report, self.sources)

    def test_container_requires_explicit_context_review_without_a_dummy_theorem(self):
        sources = self.sources + [{"id": "article", "text": "\\input{nat_add_zero}\\input{nat_add_comm}"}]
        report = matching()
        with self.assertRaisesRegex(ValueError, "every requested statement"):
            verify.validate_matches(report, sources)
        report["context_only"] = [{"source_id": "article", "reason": "Only includes the two separately reviewed identities."}]
        verify.validate_matches(report, sources)
        report["matches"].pop()
        with self.assertRaisesRegex(ValueError, "every requested statement"):
            verify.validate_matches(report, sources)

    def test_context_review_rejects_conflicts_unknown_ids_and_proof_obligations(self):
        source = {"id": "context", "text": "Introductory heading"}
        item = {"source_id": "context", "reason": "Heading only."}
        for entries in (None, [None], [dict(item, source_id="unknown")],
                        [dict(item, reason=" ")], [item, item],
                        [dict(item, source_id="nat:add_zero")]):
            report = dict(matching(), context_only=entries)
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                verify.validate_matches(report, self.sources + [source])
        report = dict(matching(), context_only=[item])
        report['unmatched'] = [dict(item)]
        with self.assertRaises(ValueError):
            verify.validate_matches(report, self.sources + [source])
        for kind in ("black_box", "bridge"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "Proof obligations"):
                verify.validate_matches(dict(matching(), context_only=[item]), self.sources + [dict(source, kind=kind)])

    def test_match_excerpt_must_be_a_unique_exact_source_passage(self):
        report = matching()
        text = self.sources[0]["text"]
        report["matches"][0]["source_excerpt"] = text
        verify.validate_matches(report, self.sources)
        report["matches"][0]["source_excerpt"] = ""
        verify.validate_matches(report, self.sources)
        for excerpt in ("not in the source", " ", 123):
            report["matches"][0]["source_excerpt"] = excerpt
            with self.subTest(excerpt=excerpt), self.assertRaises(ValueError):
                verify.validate_matches(report, self.sources)
        repeated = [{"id": "nat:add_zero", "text": "a claim and a claim"}, self.sources[1]]
        report["matches"][0]["source_excerpt"] = "a claim"
        with self.assertRaisesRegex(ValueError, "exactly once"):
            verify.validate_matches(report, repeated)
        report["verdict"] = "blocked"
        cleaned = verify.validate_matches(report, repeated, omit_ambiguous_excerpts=True)
        self.assertEqual(cleaned["verdict"], "blocked")
        self.assertEqual(cleaned["matches"][0], dict(report["matches"][0], source_excerpt=""))
        self.assertEqual(report["matches"][0]["source_excerpt"], "a claim")
        verify.validate_matches(cleaned, repeated)
        report["matches"][0]["source_excerpt"] = "invented"
        with self.assertRaises(ValueError):
            verify.validate_matches(report, repeated, omit_ambiguous_excerpts=True)

    def test_axiom_parser_requires_exact_complete_evidence(self):
        self.assertEqual(verify.parse_axioms("'X' does not depend on any axioms\n'Y' depends on axioms: [propext,\n sorryAx]\n", ["X", "Y"]), {"X": [], "Y": ["propext", "sorryAx"]})
        for text in ("'Other' does not depend on any axioms", "'X' does not depend on any axioms\n'X' depends on axioms: [sorryAx]"):
            with self.assertRaises(ValueError):
                verify.parse_axioms(text, ["X"])

    def test_matcher_uses_fresh_neutral_working_directory(self):
        config = {"codex": "codex", "author_model": "gpt-6-astra", "matcher_model": "gpt-6-astra", "reasoning_effort": "xhigh", "mcp_command": ["lean-lsp-mcp"]}
        output = self.root / "review/response.json"
        command = agents.agent_command(config, self.root / "project", "matcher", output)
        self.assertEqual(command[command.index("-C") + 1], str(output.parent))
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertIn("--ephemeral", command)
        self.assertNotIn("resume", command)

    def test_author_uses_the_shared_cache_when_the_library_cache_is_a_symlink(self):
        library = self.root / "library"
        draft = self.root / "draft"
        cache = self.root / "shared-cache"
        for directory in (library, draft, cache):
            directory.mkdir()
        directory_link(library / ".lake", cache)
        directory_link(draft / ".lake", (library / ".lake").resolve())
        config = {"codex": "codex", "author_model": "gpt-6.2-astra", "reasoning_effort": "xhigh",
                  "mcp_command": ["lean-lsp-mcp"], "library": {"project": library}}
        command = agents.agent_command(config, draft, "author", self.root / "response.md")
        self.assertEqual(command[command.index("--add-dir") + 1], str(cache))

    def test_fresh_sessions_keep_only_the_windows_sandbox_selection(self):
        path = self.root / "config.toml"
        config = {"codex": "codex", "author_model": "author", "matcher_model": "matcher",
                  "reasoning_effort": "high", "mcp_command": ["lean-lsp-mcp"]}
        self.assertEqual(app.windows_sandbox_settings(path), {"windows_sandbox": None, "prefer_mxc": None})
        path.write_text('model = "unrelated"\n[windows]\nsandbox = "unelevated"\n'
                        '[features]\nprefer_mxc = false\n', encoding="utf-8-sig")
        config.update(app.windows_sandbox_settings(path))
        for role, profile in (("author", "workspace-write"), ("matcher", "read-only")):
            with self.subTest(role=role):
                command = agents.agent_command(config, self.root, role, self.root / "response")
                self.assertIn("--ignore-user-config", command)
                self.assertIn('windows.sandbox="unelevated"', command)
                self.assertIn("features.prefer_mxc=false", command)
                self.assertIn('approval_policy="never"', command)
                self.assertEqual(command[command.index("--sandbox") + 1], profile)
                self.assertNotIn("unrelated", " ".join(command))

    def exercise_agent_events(self, events):
        config = {"codex": "codex", "lake": "lake", "author_model": "gpt-6-astra", "matcher_model": "gpt-6-astra", "reasoning_effort": "xhigh", "mcp_command": ["lean-lsp-mcp"], "agent_timeout_seconds": 0}
        def execute_worker(_policy, command, **kwargs):
            Path(command[command.index("-o") + 1]).write_text("Completed formalization", encoding="utf-8")
            Path(kwargs["log"]).write_text("\n".join(json.dumps({"type": kind}) for kind in events) + "\n", encoding="utf-8")
            return 0
        with patch.object(agents, "execute_lean_worker", execute_worker):
            return agents.run_agent(config, self.root, "author", self.root / "agent", "Formalize the statement")

    def test_recovered_transport_notification_does_not_reject_completed_turn(self):
        self.assertEqual(self.exercise_agent_events(["error", "turn.completed"]), "Completed formalization")

    def test_final_message_cannot_hide_a_failed_turn(self):
        with self.assertRaisesRegex(RuntimeError, "did not complete successfully"):
            self.exercise_agent_events(["turn.completed", "turn.failed"])

    def test_copy_preserves_input_and_excludes_agent_config(self):
        source = self.root / "input"
        copy_project(EXAMPLE / "project", source)
        (source / ".codex").mkdir()
        (source / ".codex/config.toml").write_text("private config", encoding="utf-8")
        (source / ".git").write_text("gitdir: ../worktree-metadata\n", encoding="utf-8")
        before = project_files(source)
        copy_project(source, self.root / "copy")
        (self.root / "copy/Formalization.lean").write_text("-- changed", encoding="utf-8")
        self.assertEqual(project_files(source), before)
        self.assertFalse((self.root / "copy/.codex").exists())
        self.assertFalse((self.root / "copy/.git").exists())

    def test_source_copy_rejects_symlink_escape(self):
        source = self.root / "input"
        copy_project(EXAMPLE / "project", source)
        make_symlink(source / "Escape.lean", EXAMPLE / "project/Formalization.lean")
        with self.assertRaisesRegex(ValueError, "symlink"):
            copy_project(source, self.root / "copy")

    def test_source_copy_rejects_linked_directories(self):
        source = self.root / "input"
        copy_project(EXAMPLE / "project", source)
        directory_link(source / "elsewhere", EXAMPLE / "project")
        with self.assertRaisesRegex(ValueError, "symlink"):
            copy_project(source, self.root / "copy")

    def test_duplicate_source_labels_rejected(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            read_sources([EXAMPLE / "statements.json", EXAMPLE / "statements.json"])

    def test_status_only_reads_state_and_distinguishes_an_active_lock(self):
        atomic_json(self.root / "run.json", {"status": "ready"})
        self.assertFalse(app.status(self.root)["worker_active"])
        self.assertFalse((self.root / "run.lock").exists())
        with worker_lock(self.root / "run.lock"):
            self.assertTrue(app.status(self.root)["worker_active"])
        self.assertFalse(app.status(self.root)["worker_active"])

    def test_tex_snippet_keeps_its_existing_stable_label(self):
        source = self.root / "lem_example.tex"
        for ending in ("\n", "\r\n"):
            with self.subTest(ending=ending):
                text = "\\begin{lemma}\\label{lem:example}" + ending + "∀ α, α = α. \\end{lemma}" + ending
                source.write_bytes(text.encode("utf-8"))
                result = read_sources([source])
                self.assertEqual(result[0]["id"], "lem:example")
                self.assertEqual(result[0]["text"], text)

    def test_native_snippet_header_identifies_the_source_before_an_equation_label(self):
        source = self.root / "def_example.tex"
        text = '%label:"def:example"\n%type:"definition"\n\n\\begin{equation}\\label{eq:one}x=1\\end{equation}\n'
        source.write_bytes(text.encode("utf-8"))
        result = read_sources([source])
        self.assertEqual(result[0]["id"], "def:example")
        self.assertEqual(result[0]["text"], text)

    def test_tex_snippet_preserves_original_line_endings(self):
        source = self.root / "claim.tex"
        original = b'%label: "lem:example"\r\n\r\nA human statement.\r\n'
        source.write_bytes(original)
        (record,) = read_sources([source])
        self.assertEqual(record["id"], "lem:example")
        self.assertEqual(record["text"].encode(), original)

    def test_existing_platform_database_is_never_modified(self):
        path = self.root / "old.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE requests(id TEXT)")
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "another application's database"):
            with catalog.database(path):
                pass
        self.assertEqual(path.read_bytes(), before)

    def test_catalog_creation_is_atomic_across_workers(self):
        path = self.root / "new/catalog.sqlite"
        barrier = Barrier(8)
        def open_first(_):
            barrier.wait(timeout=10)
            with catalog.database(path) as db:
                return db.execute("SELECT count(*) FROM artifacts").fetchone()[0]
        with ThreadPoolExecutor(max_workers=8) as workers:
            self.assertEqual(list(workers.map(open_first, range(8))), [0] * 8)
        with catalog.database(path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM autoformalizer_meta").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM autoformalizer_meta")

    def test_catalog_lookup_and_review_do_not_create_a_missing_catalog(self):
        path = self.root / "missing/catalog.sqlite"
        with self.assertRaises(FileNotFoundError):
            catalog.export(path, "missing")
        with self.assertRaises(FileNotFoundError):
            catalog.record_human_review(path, "missing", "approve", "Fixture", "Test")
        self.assertFalse(path.parent.exists())


@unittest.skipUnless(LAKE, "Set AUTOFORMALIZER_TEST_LAKE for real Lean integration")
class LeanIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {"state_dir": str(self.root / "state"), "database": str(self.root / "catalog.sqlite"),
                       "lake": LAKE, "max_rounds": 1, "agent_timeout_seconds": 0, "build_timeout_seconds": 60,
                       "author_model": "fixture-author", "matcher_model": "fixture-matcher", "reasoning_effort": "fixture"}
        self.run = app.create_run(self.config, EXAMPLE / "project", [EXAMPLE / "statements.json"])

    def agent(self, config, project, role, directory, prompt):
        directory.mkdir(parents=True)
        if role == "author":
            (project / "Formalization.lean").write_text(GOOD, encoding="utf-8", newline="\n")
            return "Two identities proved."
        return matching()

    def test_real_build_axioms_independent_match_and_database_export(self):
        before = project_files(EXAMPLE / "project")
        result = app.continue_run(self.run, self.agent)
        self.assertEqual(result["status"], "model_matched")
        self.assertFalse((self.run / "project/.lake/build").exists())
        exported = catalog.export(self.config["database"], result["artifact"])
        self.assertEqual(exported["human_review"], "pending")
        self.assertFalse(exported["provenance"]["human_approval"])
        self.assertTrue(exported["verification"]["axioms"]["passed"])
        self.assertEqual(exported["verification"]["axioms"]["declaration_modules"],
                         {"Example.add_zero": "Formalization", "Example.add_comm": "Formalization"})
        self.assertEqual(project_files(EXAMPLE / "project"), before)
        repeated = app.continue_run(self.run, lambda *args: self.fail("Completed run must not start another agent"))
        self.assertEqual(repeated["artifact"], result["artifact"])
        catalog.record_human_review(self.config["database"], result["artifact"], "approve", "Fixture operator", "Explicit test review")
        self.assertEqual(catalog.export(self.config["database"], result["artifact"])["human_review"], "approve")
        self.assertEqual(app.status(self.run)["human_review"], "approve")
        self.assertEqual(app.continue_run(self.run)["human_review"], "approve")
        catalog.record_human_review(self.config["database"], result["artifact"], "request_changes", "Fixture operator", "Second decision")
        self.assertEqual(app.status(self.run)["human_review"], "request_changes")
        Path(self.config["database"]).rename(self.root / "archived.sqlite")
        self.assertEqual(app.status(self.run)["human_review"], "unavailable")
        self.assertFalse(Path(self.config["database"]).exists())

    def test_exposition_only_is_a_completed_review(self):
        source = self.root / "intro.md"
        source.write_text("The following sections introduce the examples.", encoding="utf-8")
        run = app.create_run(self.config, EXAMPLE / "project", [source])
        report = {"summary": "Section introduction.", "verdict": "match", "matches": [], "unmatched": [],
                  "context_only": [{"source_id": "intro", "reason": "Expository introduction."}]}
        def agent(config, project, role, directory, prompt):
            directory.mkdir(parents=True)
            return report if role == "matcher" else "Exposition only."
        result = app.continue_run(run, agent)
        self.assertEqual(result["status"], "context_only")
        self.assertEqual(result["human_review"], "not_applicable")
        self.assertIsNone(result["artifact"])
        self.assertFalse(Path(self.config["database"]).exists())
        rd = run / "round-0001"
        self.assertEqual(json.loads((rd / "correspondence.json").read_bytes()), report)
        self.assertFalse((rd / "axioms.json").exists())
        self.assertEqual(app.continue_run(run, lambda *_: self.fail("Completed review restarted")), result)
        from autoformalizer.dashboard import Dashboard
        detail = Dashboard(self.config["state_dir"]).detail(run.name)
        self.assertEqual(detail["human_review"], "not_applicable")
        self.assertEqual(detail["evidence"][0]["correspondence"], report)
        output = subprocess.check_output([sys.executable, "-B", "-m", "autoformalizer", "resume", str(run)],
                                         env={**os.environ, "PYTHONPATH": str(EXAMPLE.parents[1] / "src")})
        self.assertEqual(json.loads(output)["status"], "context_only")

    def test_interrupted_run_resumes_with_exact_unicode_source_and_module(self):
        first = self.root / "identité.tex"
        text = "\\label{nat:add_zero}\r\n∀ n : ℕ, n + 0 = n.\r\n"
        first.write_bytes(text.encode("utf-8"))
        second = self.root / "second.json"
        atomic_json(second, {"statements": [read_sources([EXAMPLE / "statements.json"])[1]]})
        run = app.create_run(dict(self.config, max_rounds=2), EXAMPLE / "project", [first, second])
        module = ("-- ∀ n : ℕ\n" + GOOD).replace("\n", "\r\n").encode("utf-8")
        def interrupt(config, project, role, directory, prompt):
            self.assertEqual(role, "author")
            (project / "Formalization.lean").write_bytes(module)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            app.continue_run(run, interrupt)
        self.assertEqual(app.status(run)["status"], "interrupted")
        self.assertFalse(app.status(run)["worker_active"])

        def resume(config, project, role, directory, prompt):
            self.assertEqual((project / "Formalization.lean").read_bytes(), module)
            if os.name == "nt":
                self.assertIn("windows_sandbox", config)
            if role == "author":
                return "Retained the two proofs."
            report = matching()
            report["matches"][0]["source_excerpt"] = text
            return report
        result = app.continue_run(run, resume)
        self.assertEqual((result["status"], result["rounds"]), ("model_matched", 2))
        src = Path(__file__).resolve().parents[1] / "src"
        output = subprocess.check_output([sys.executable, "-B", "-m", "autoformalizer", "export",
                                          "--database", self.config["database"], result["artifact"]],
                                         env={**os.environ, "PYTHONPATH": str(src), "PYTHONIOENCODING": "cp1252"})
        artifact = json.loads(output.decode("utf-8"))
        self.assertEqual(artifact["sources"][0]["text"], text)
        self.assertEqual(artifact["correspondence"]["matches"][0]["source_excerpt"], text)
        self.assertEqual(artifact["project"]["Formalization.lean"]["content"].encode("utf-8"), module)
        inventory = bridges.inventory(self.config["database"], self.root / "inventory")
        self.assertEqual((Path(inventory[0]["project"]) / "Formalization.lean").read_bytes(), module)

    def test_declaration_cannot_be_attributed_to_a_module_that_imports_it(self):
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "author":
                (project / "Formalization").mkdir()
                (project / "Formalization/Proofs.lean").write_text(GOOD, encoding="utf-8")
                (project / "Formalization.lean").write_text("import Formalization.Proofs\n", encoding="utf-8")
            return result

        result = app.continue_run(self.run, agent)
        self.assertEqual(result["status"], "round_limit")
        evidence = self.run / "round-0001"
        self.assertTrue(json.loads((evidence / "build.json").read_text(encoding="utf-8"))["passed"])
        audit = json.loads((evidence / "axioms.json").read_text(encoding="utf-8"))
        self.assertFalse(audit["passed"])
        self.assertIn("Expected Example.add_comm in Formalization, found some (Formalization.Proofs)", audit["error"])
        self.assertFalse(Path(self.config["database"]).exists())

    def test_reverification_keeps_new_and_original_evidence_at_the_same_artifact(self):
        audit = verify.audit

        def old_audit(*args, **kwargs):
            return audit(*args, **dict(kwargs, check_origins=False))

        with patch.object(verify, "audit", side_effect=old_audit):
            original = app.continue_run(self.run, self.agent)["artifact"]
        catalog.record_human_review(self.config["database"], original, "approve", "Reviewer", "Checked the identities")
        rerun = app.create_run(self.config, EXAMPLE / "project", [EXAMPLE / "statements.json"])
        self.assertEqual(app.continue_run(rerun, self.agent)["artifact"], original)

        latest = catalog.export(self.config["database"], original)
        historic = catalog.export(self.config["database"], original, run_id=self.run.name)
        self.assertEqual(latest["run_id"], rerun.name)
        self.assertIn("declaration_modules", latest["verification"]["axioms"])
        self.assertNotIn("declaration_modules", historic["verification"]["axioms"])
        self.assertEqual(latest["human_review"], "approve")
        self.assertEqual([item["run_id"] for item in latest["verification_runs"]], [self.run.name, rerun.name])
        viewer = dashboard.Dashboard(self.config["state_dir"], database=self.config["database"])
        self.assertEqual(viewer.artifact(original, run_id=self.run.name)["verification"], historic["verification"])

    def test_explorer_uses_compiled_notation_and_rejects_later_edits(self):
        result = app.continue_run(self.run, self.agent)
        self.assertEqual(explorer.prepare(self.run)["artifact"], result["artifact"])
        self.assertFalse((self.run / "project/.lake/build").exists())
        view = dashboard.Dashboard(self.config["state_dir"], database=self.config["database"])
        root = view.explorer_node(self.run.name, "Example.add_zero")["node"]
        self.assertIsNone(root["body"])
        self.assertIn([" + ", {"name": "HAdd.hAdd"}], root["signature"])
        self.assertIn("instAddNat", root["components"])
        nat = view.explorer_node(self.run.name, "Nat")["node"]
        self.assertIn("Nat.succ", nat["components"])
        self.assertIn("Nat.zero", nat["components"])
        (self.run / "project/Formalization.lean").write_text("def later := 2", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs from the admitted build"):
            explorer.prepare(self.run)

    def test_explorer_specialization_requires_a_checked_equality(self):
        result = app.continue_run(self.run, self.agent)
        extra = self.run / "explorer-specializations.lean"
        source = ("-- artifact: " + result["artifact"] + "\n"
                  "theorem ExplorerSpecializations.natAdd (a b : Nat) : Nat.add a b = a + b := ")
        extra.write_text(source + "rfl\n", encoding="utf-8")
        explorer.prepare(self.run)
        view = dashboard.Dashboard(self.config["state_dir"], database=self.config["database"])
        def links():
            return view.explorer_node(self.run.name, "Nat.add")["node"]["specializations"]
        self.assertEqual(links()[0]["target"], "HAdd.hAdd")
        self.assertEqual(links()[0]["axioms"], [])
        extra.write_text(source + "by sorry\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unexpected axioms"):
            explorer.prepare(self.run)
        self.assertEqual(links()[0]["axioms"], [])

    def test_context_review_is_retained_separately_from_lean_evidence(self):
        sources = self.root / "with-context.json"
        original = json.loads((EXAMPLE / "statements.json").read_text(encoding="utf-8"))
        original["statements"].append({"id": "article", "text": "The following sections contain the two identities."})
        atomic_json(sources, original)
        run = app.create_run(self.config, EXAMPLE / "project", [sources])
        context = [{"source_id": "article", "reason": "Introduction to the two separately matched identities."}]
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "matcher":
                result["context_only"] = context
            return result
        result = app.continue_run(run, agent)
        self.assertEqual(result["status"], "model_matched")
        exported = catalog.export(self.config["database"], result["artifact"])
        self.assertEqual(exported["correspondence"]["context_only"], context)
        self.assertEqual(len(exported["sources"]), 3)
        self.assertEqual(set(exported["verification"]["axioms"]["axioms"]), {"Example.add_zero", "Example.add_comm"})
        self.assertEqual(exported["human_review"], "pending")
        revised = copy.deepcopy(exported["correspondence"])
        revised["context_only"][0]["reason"] = "Heading without an independent mathematical assertion."
        other = catalog.admit(self.config["database"], run_id=run.name, project=run / "project",
            sources=exported["sources"], correspondence=revised, verification=exported["verification"],
            provenance=exported["provenance"])
        self.assertNotEqual(other, result["artifact"])

    def test_sorry_cannot_enter_catalog_even_if_matcher_approves(self):
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "author":
                (project / "Formalization.lean").write_text(GOOD.replace("Nat.add_comm m n", "by sorry"), encoding="utf-8")
            return result
        result = app.continue_run(self.run, agent)
        self.assertEqual(result["status"], "round_limit")
        evidence = json.loads((self.run / "round-0001/axioms.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence["forbidden_axioms"], {"Example.add_comm": ["sorryAx"]})
        self.assertFalse(Path(self.config["database"]).exists())

    def test_extra_axiom_cannot_enter_catalog(self):
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "author":
                (project / "Formalization.lean").write_text(GOOD.replace("theorem add_comm (m n : Nat) : m + n = n + m := Nat.add_comm m n", "axiom add_comm (m n : Nat) : m + n = n + m"), encoding="utf-8")
            return result
        self.assertEqual(app.continue_run(self.run, agent)["status"], "round_limit")
        self.assertFalse(Path(self.config["database"]).exists())

    def test_failed_build_never_reaches_matcher_or_database(self):
        def agent(config, project, role, directory, prompt):
            self.assertEqual(role, "author")
            directory.mkdir(parents=True)
            (project / "Formalization.lean").write_text("theorem broken : False := by exact True.intro\n", encoding="utf-8")
            return "Incomplete"
        self.assertEqual(app.continue_run(self.run, agent)["status"], "round_limit")
        self.assertFalse(Path(self.config["database"]).exists())

    def test_correct_compilation_does_not_override_negative_matching(self):
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "matcher":
                result.update(verdict="blocked", summary="Ambiguous source definition requires human clarification.")
            return result
        self.assertEqual(app.continue_run(self.run, agent)["status"], "blocked")
        self.assertFalse(Path(self.config["database"]).exists())

    def test_mutation_during_review_invalidates_evidence(self):
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "matcher":
                (project / "Formalization.lean").write_text(GOOD + "\n-- changed\n", encoding="utf-8")
            return result
        with self.assertRaisesRegex(ValueError, "changed during independent matching"):
            app.continue_run(self.run, agent)
        self.assertFalse(Path(self.config["database"]).exists())

    def test_original_sources_cannot_change_between_review_and_admission(self):
        def agent(config, project, role, directory, prompt):
            result = self.agent(config, project, role, directory, prompt)
            if role == "matcher":
                atomic_json(self.run / "sources.json", [{"id": "changed", "text": "Different statement"}])
            return result
        with self.assertRaisesRegex(ValueError, "human mathematics changed"):
            app.continue_run(self.run, agent)
        self.assertFalse(Path(self.config["database"]).exists())

    def test_revision_feedback_reaches_author_without_a_graph(self):
        self.config["max_rounds"] = 2
        self.run = app.create_run(self.config, EXAMPLE / "project", [EXAMPLE / "statements.json"])
        reviews = 0
        def agent(config, project, role, directory, prompt):
            nonlocal reviews
            if role == "author" and reviews:
                self.assertIn("Explain all quantifiers", prompt)
            result = self.agent(config, project, role, directory, prompt)
            if role == "matcher":
                reviews += 1
                if reviews == 1:
                    result.update(verdict="revise", summary="Explain all quantifiers")
            return result
        self.assertEqual(app.continue_run(self.run, agent)["status"], "model_matched")
        self.assertEqual(reviews, 2)


if __name__ == "__main__":
    unittest.main()
