"""Resolve retained Lean sources and local dependencies using the Lake package layout."""

import json
from pathlib import Path, PurePosixPath
import posixpath
import tempfile
import tomllib

from .process import execute


def _package_config(directory, filename, lake, timeout):
    if filename.suffix == ".toml":
        return tomllib.loads(filename.read_text(encoding="utf-8-sig"))
    # Load the package, without materializing dependencies. Keep Lake's compiled
    # configuration and translated TOML outside the original (possibly read-only) library.
    with tempfile.TemporaryDirectory(prefix="autoformalizer-lake-") as temp:
        scratch = Path(temp)
        translated, log = scratch / "package.toml", scratch / "lake.log"
        command = [lake, "-d", str(scratch), "-f", str(filename), "translate-config", "toml", str(translated)]
        if execute(command, cwd=directory, log=log, timeout=timeout):
            raise ValueError(f"Lake could not load {filename}: " + log.read_text(encoding="utf-8", errors="replace").strip())
        return tomllib.loads(translated.read_text(encoding="utf-8-sig"))


def _source_files(files, package_dir, config, project=None):
    """Use Lake's ordered library source path; Lean resolves each top-level namespace in its first directory."""
    def join(base, value):
        path = PurePosixPath(posixpath.normpath(str(base / value.replace("\\", "/"))))
        if project is not None and Path(path).is_absolute() and Path(path).is_relative_to(project):
            return PurePosixPath(Path(path).relative_to(project).as_posix())
        return path

    base = join(package_dir, config.get("srcDir", "."))
    dirs = [join(base, target.get("srcDir", ".")) for target in config.get("lean_lib", [])]
    result = {}
    owners = {}
    for directory in dict.fromkeys(dirs or [base]):
        for filename in files:
            path = PurePosixPath(filename)
            if path.suffix != ".lean" or not path.is_relative_to(directory):
                continue
            parts = path.relative_to(directory).with_suffix("").parts
            if not any("." in part for part in parts) and owners.setdefault(parts[0], directory) == directory:
                result[".".join(parts)] = filename
    for target in config.get("lean_exe", []):
        module = target.get("root", target["name"])
        filename = (join(base, target.get("srcDir", ".")) / (module.replace(".", "/") + ".lean")).as_posix()
        if filename in files:
            result[module] = filename
    return result


def retained_modules(files, toml_text=None):
    """Offline lookup for artifacts recorded before the build retained a module index."""
    config = tomllib.loads(toml_text.removeprefix("\ufeff")) if toml_text else {}
    return _source_files(files, PurePosixPath("."), config)


def artifact_modules(files, verification):
    modules = verification["build"].get("module_sources")
    if modules is None:
        toml = files.get("lakefile.toml", {}) if "lakefile.lean" not in files else {}
        modules = retained_modules(files, toml.get("content"))
    return {**modules, **verification["axioms"].get("module_sources", {})}


def project_layout(project, files, *, lake="lake", timeout=0, check_paths=True):
    root = Path(project).resolve()
    modules, seen = {}, set()

    def visit(directory, config_file=None):
        filename = directory / (config_file or ("lakefile.lean" if (directory / "lakefile.lean").is_file() else "lakefile.toml"))
        if filename in seen:
            return
        seen.add(filename)
        config = _package_config(directory, filename, lake, timeout)
        dependencies = [(d["name"], d["path"], d.get("configFile"), False) for d in config.get("require", []) if "path" in d]
        manifest = directory / "lake-manifest.json"
        if manifest.is_file():
            dependencies.extend((d["name"], d["dir"], d.get("configFile"), d.get("inherited", False))
                                for d in json.loads(manifest.read_bytes()).get("packages", []) if d.get("type") == "path")
        for name, path, dep_config, inherited in dependencies:
            dep = (directory / path).resolve()
            if Path(path).anchor or not dep.is_relative_to(root):
                if check_paths:
                    raise ValueError(f"Local Lake dependency {name!r} at {path!r} cannot be relocated into the run. "
                                     "Use a relative dependency inside the input project or pin it through Git.")
                continue
            if dep_config and (Path(dep_config).anchor or not (dep / dep_config).resolve().is_relative_to(root)):
                if check_paths:
                    raise ValueError(f"Lake configuration for {name!r} is outside the input project")
                continue
            in_cache = ".lake" in dep.relative_to(root).parts
            if in_cache or not dep.is_dir():
                # Lake materializes inherited packages under its own cache on the next build.
                if check_paths and not (inherited and in_cache):
                    raise ValueError(f"Local Lake dependency {name!r} at {path!r} is missing from the copied sources")
                continue
            visit(dep, dep_config)
        relative = PurePosixPath(directory.relative_to(root).as_posix())
        modules.update(_source_files(files, relative, config, root))

    visit(root)
    return modules
