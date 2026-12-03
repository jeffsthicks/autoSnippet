"""Resolve source modules from Lake's configured package and library roots."""

from collections import defaultdict
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tomllib

from formalization_viewer.schema import module_files, module_matches_glob

from .process import execute_lean, log_tail
from .verify import lake_environment


def run(config, project, args, log):
    if execute_lean(config, [config["lake"], *args], cwd=project, env=lake_environment(config),
                    log=log, timeout=config["build_timeout_seconds"]):
        raise ValueError("Lake failed: " + log_tail(log, 1800))


def module_imports(config, project, files):
    """Read direct imports using Lean's parser, without elaborating the files."""
    env = lake_environment(config)
    lean = shutil.which("lean", path=env["PATH"])
    if not lean:
        raise ValueError("Lean is unavailable beside the configured Lake executable")
    files = sorted(files)
    for start in range(0, len(files), 128):
        batch = files[start:start + 128]
        result = subprocess.run(
            [lean, "--deps-json", *("./" + file for file in batch)], cwd=project,
            capture_output=True, text=True, env=env, timeout=config["build_timeout_seconds"] or None,
        )
        if result.returncode:
            raise ValueError("Lean could not read imports: " + result.stderr.strip())
        for file, header in zip(batch, json.loads(result.stdout)["imports"], strict=True):
            if header["errors"] or not header.get("result"):
                raise ValueError("Lean could not read imports from " + file)
            yield file, [item["module"] for item in header["result"]["imports"]]


def package_config(config, project, scratch):
    path = project / "lakefile.toml"
    if path.is_file():
        return tomllib.loads(path.read_text(encoding="utf-8"))
    if not (project / "lakefile.lean").is_file():
        raise ValueError("The checkout has no Lake configuration")
    if scratch is None:
        with TemporaryDirectory() as tmp:
            return package_config(config, project, Path(tmp))
    path = scratch / "package.toml"
    run(config, project, ["translate-config", "toml", str(path)], scratch / "translate.log")
    return tomllib.loads(path.read_text(encoding="utf-8"))


def layout(config, project, files, *, scratch=None):
    spec = package_config(config, project, scratch)
    modules = module_files(spec, files)
    if not modules:
        raise ValueError("Lake configuration contains no tracked library modules")
    return (spec["name"], modules,
            project / spec.get("buildDir", ".lake/build") / spec.get("leanLibDir", "lib/lean"))


def configured_modules(config, project, files):
    """An unavailable layout leaves callers free to widen the review scope."""
    try:
        return layout(config, Path(project), files)[1]
    except (KeyError, OSError, TypeError, ValueError):
        return None


def archived_module_paths(files):
    """Find possible paths from a file list whose Lake configuration is unavailable."""
    paths = defaultdict(list)
    for file in files:
        if file.endswith(".lean"):
            parts = Path(file).with_suffix("").parts
            for start in range(len(parts)):
                paths[".".join(parts[start:])].append(file)
    return paths
