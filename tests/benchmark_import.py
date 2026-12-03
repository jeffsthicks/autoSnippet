"""Measure a pinned companion import and warm rebuild in an isolated local workspace."""

import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import app, library, library_index, portable, workspaces
from autoformalizer.files import atomic_json, digest, external_state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--lake", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="new external directory for results and logs")
    parser.add_argument("--seed-dependencies", action="store_true", help="copy the source checkout's .lake/packages")
    parser.add_argument("--declaration", help="open this declaration through Explorer after indexing")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    lake = args.lake.resolve(strict=True)
    revision = library.git(source, "rev-parse", "--verify", "refs/heads/" + args.branch).decode().strip()
    if revision != args.revision or library.clean_revision(source) != revision:
        parser.error("the branch and clean source checkout must both match the requested revision")
    output = external_state(args.output)
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="af-") as tmp, ExitStack() as stack:
        root = Path(tmp)
        checkout = root / "checkout"
        registry = root / "dashboard.local.json"
        state = root / "state/workspaces/benchmark"
        atomic_json(registry, {"state_dir": str(root / "state"), "lake": str(lake)})
        if os.name == "nt":
            from autoformalizer import windows_worker
            limit = windows_worker.read_commit_limit(windows_worker.policy_path())
            policy = root / "worker.local.json"
            atomic_json(policy, {"commit_limit_mib": limit, "adaptive_build_threads": True})
            stack.enter_context(patch.object(windows_worker, "policy_path", return_value=policy))
        elif sys.platform == "linux":
            limit = 16384
            atomic_json(state / "lean-worker.local.json", {"memory_mib": limit, "mcp_python": sys.executable,
                                                          "adaptive_build_threads": True})
        else:
            parser.error("adaptive measurements require Windows or Linux with a systemd user manager")

        evidence = {"platform": sys.platform, "revision": revision, "worker_limit_mib": limit,
                    "seeded_dependencies": args.seed_dependencies}

        def report(stage, log=None):
            print(stage, log or "", flush=True)
            if stage == "building" and args.seed_dependencies:
                started = time.monotonic()
                shutil.copytree(source / ".lake/packages", checkout / ".lake/packages")
                evidence["dependency_copy_seconds"] = round(time.monotonic() - started, 3)

        try:
            started = time.monotonic()
            result = workspaces.initialize(registry, "Benchmark", directory=checkout, remote=str(source),
                                           branch=args.branch, report=report)
            evidence["import_seconds_including_copy"] = round(time.monotonic() - started, 3)
            config = app.configuration(Path(result["config"]), require_agents=False)
            with closing(library_index.connect(state)) as db:
                rows = list(db.execute("SELECT m.module,d.name,d.kind,d.signature FROM modules m "
                                       "JOIN declarations d ON d.version=m.version WHERE m.library=? AND m.revision=? "
                                       "ORDER BY m.module,d.name", ("benchmark", revision)))
                evidence["declaration_digest"] = digest([tuple(row) for row in rows])
                evidence["declarations"] = len(rows)
            evidence["modules"] = len(library_index.indexed_modules(state, "benchmark", revision))
            evidence["companion"] = portable.validate(checkout)
            if args.declaration:
                page = library_index.browse(state, result["database"], config["library"], revision=revision,
                                            declaration=args.declaration, explorer=True)
                evidence["explorer"] = [page["node"]["module"], page["node"]["name"]]
                if page["node"]["name"] != args.declaration:
                    raise ValueError("Explorer returned a different declaration")
            warm = output / "warm"
            warm.mkdir()
            started = time.monotonic()
            evidence["warm_index"] = library_index.prepare(config, build_default=True, work_dir=warm,
                                                           expected_revision=revision)
            evidence["warm_seconds"] = round(time.monotonic() - started, 3)
            if evidence["warm_index"]["declarations"] != len(rows) or evidence["warm_index"]["modules"] != evidence["modules"]:
                raise ValueError("Warm index counts changed")
        finally:
            for attempt in (state / "workspace-import").glob("attempt-*"):
                shutil.copytree(attempt, output / attempt.name)
            atomic_json(output / "result.json", evidence)
        print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    main()
