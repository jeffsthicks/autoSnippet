import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from shutil import copyfileobj

from formalization_viewer.schema import ALLOWED_AXIOMS, lean_name, validate_matches

from .files import atomic_json, digest, project_files
from .lake_layout import project_layout
from .process import execute_lean, log_tail

def lake_environment(config):
    env = os.environ.copy()

    def git_option(key, value):
        index = int(env.get("GIT_CONFIG_COUNT", "0"))
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
        env["GIT_CONFIG_COUNT"] = str(index + 1)

    if os.name == "nt":
        git_option("core.longpaths", "true")
    env["PATH"] = str(Path(config["lake"]).parent) + os.pathsep + env.get("PATH", "")
    if config.get("distribution_build"):
        # Resolve the delivered pins with the recipient's checkout alone.
        env["GIT_ALLOW_PROTOCOL"] = "https:http:ssh:git"
        for key in ("LEAN_PATH", "LEAN_SRC_PATH", "LAKE_PACKAGES_DIR"):
            env.pop(key, None)
        return env
    root = (config.get("library") or {}).get("project")
    if root:
        project = Path(root).expanduser().resolve()
        manifest = project / "lake-manifest.json"
        if manifest.is_file():
            packages = json.loads(manifest.read_bytes()).get("packages", [])
            for package in packages:
                url = package.get("url") or ""
                if package.get("type") != "git" or not url.startswith(("./", "../")):
                    continue
                checkout = (project / url).resolve()
                if (checkout / ".git").exists():
                    # Git runs from the dependency checkout even in isolated Lake worktrees.
                    git_option(f"url.{checkout.as_uri()}.insteadOf", url)
    return env


def build(config, project, directory, *, modules=(), targets=(), packages=(), allow_empty=False):
    before = project_files(project)
    try:
        module_sources = project_layout(project, before, lake=config["lake"], timeout=config["build_timeout_seconds"])
    except (OSError, ValueError) as error:
        (directory / "build.log").write_text(str(error) + "\n", encoding="utf-8", newline="")
        report = {"passed": False, "returncode": None, "error": str(error), "files": before, "project_sha256": digest(before)}
        atomic_json(directory / "build.json", report)
        return report
    if not all(lean_name(m) for m in targets):
        raise ValueError("Invalid Lean build target")
    code = execute_lean(
        config, [config["lake"], *(["--allow-empty"] if allow_empty else []), "build", *("+" + m for m in sorted(set(targets)))],
        cwd=project, log=directory / "build.log", timeout=config["build_timeout_seconds"], env=lake_environment(config),
    )
    if code == 0 and (modules or packages):
        if not all(lean_name(m) for m in modules) or not all(re.fullmatch(r"[\w.'-]+", p) for p in packages):
            raise ValueError("Invalid revision build module or package")
        log = directory / "revision-modules.log"
        code = execute_lean(
            config, [config["lake"], "build", *("+" + m for m in sorted(modules)), *("@" + pkg for pkg in sorted(packages))],
            cwd=project, log=log, timeout=config["build_timeout_seconds"], env=lake_environment(config),
        )
        with (directory / "build.log").open("ab") as output, log.open("rb") as diagnostics:
            copyfileobj(diagnostics, output, length=1024 * 1024)
    after = project_files(project)
    # Lake may create its dependency manifest on the first build. Freeze the result.
    changed = [name for name in before if before[name] != after.get(name)]
    if changed:
        raise RuntimeError("Project sources changed during build: " + ", ".join(changed))
    report = {"passed": code == 0, "returncode": code, "files": after, "project_sha256": digest(after)}
    if modules:
        report["revision_modules"] = sorted(modules)
    if targets:
        report["targets"] = sorted(set(targets))
    if packages:
        report["dependency_packages"] = sorted(set(packages))
    if code == 0:
        if any(name.endswith(".lean") for name in after.keys() - before.keys()):
            module_sources = project_layout(project, after, lake=config["lake"], timeout=config["build_timeout_seconds"])
        report["module_sources"] = module_sources
    atomic_json(directory / "build.json", report)
    return report


def parse_axioms(text, declarations):
    result = {}
    for name in declarations:
        pattern = re.compile(r"'" + re.escape(name) + r"' (?:does not depend on any axioms|depends on axioms:\s*\[([^\]]*)\])", re.S)
        found = pattern.findall(text)
        if len(found) != 1:
            raise ValueError(f"Missing or ambiguous axiom evidence for {name}")
        axioms = [a.strip() for a in found[0].split(",") if a.strip()]
        result[name] = axioms
    return result


def bridge_endpoints(sources):
    return [{"module": module, "declaration": declaration} for module, declaration in sorted({
        (source["bridge"][side]["module"], source["bridge"][side]["declaration"])
        for source in sources if source.get("kind") == "bridge" for side in ("local", "external")})]


def _import_sources(config, project, modules):
    """Ask Lean to resolve the actual source of each import in the built Lake workspace."""
    project = Path(project).resolve()
    resolved = dict.fromkeys(modules)
    with tempfile.TemporaryDirectory(prefix="autoformalizer-imports-") as temp:
        output = Path(temp) / "paths"

        def lookup(names):
            imports = "prelude\n" + "".join("import " + name + "\n" for name in names)
            code = execute_lean(config, [config["lake"], "env", "lean", "--src-deps", "--stdin"], cwd=project,
                           stdin=imports, log=output, stderr=Path(temp) / "diagnostics",
                           timeout=config["build_timeout_seconds"], env=lake_environment(config))
            paths = output.read_text(encoding="utf-8").splitlines()
            if code or len(paths) != len(names):
                return False
            for module, name in zip(names, paths):
                path = (project / name).resolve()
                if path.is_relative_to(project) and path.is_file():
                    resolved[module] = path.relative_to(project).as_posix()
            return True

        try:
            if not lookup(modules) and len(modules) > 1:
                # A compiled-only dependency can lack source. Keep the other links.
                for module in modules:
                    lookup([module])
        except subprocess.TimeoutExpired:
            # Source navigation is optional after Lean has checked the proof.
            pass
    return resolved


def audit(config, project, directory, matches, sources=(), *, rebuild=(), check_origins=False):
    endpoints = bridge_endpoints(sources)
    modules = sorted({m["module"] for m in [*matches, *endpoints]})
    declarations = sorted({m["declaration"] for m in matches})
    if not declarations and sources and all(source.get("kind", "snippet") == "snippet" for source in sources):
        # A validated all-context correspondence has no Lean declarations to audit.
        report = {"passed": True, "returncode": 0, "axioms": {}, "forbidden_axioms": {}, "error": None,
                  "allowed_axioms": sorted(ALLOWED_AXIOMS), "checked_bridge_endpoints": []}
        if check_origins:
            report["declaration_modules"] = {}
        atomic_json(directory / "axioms.json", report)
        return report
    if not declarations or not all(lean_name(x) for x in modules + declarations + [e["declaration"] for e in endpoints]):
        raise ValueError("Cannot audit an empty or invalid declaration set")
    origin_check = []
    if check_origins:
        # A cited upstream module can be outside the local library's import graph.
        # Lean's own modules come from the toolchain and are already compiled.
        toolchain_roots = {"Init", "Lean", "Std", "Lake"}
        rebuild = set(rebuild) | {m for m in modules if m.split(".", 1)[0] not in toolchain_roots}
        pairs = sorted({(m["declaration"], m["module"]) for m in matches})
        entries = ",\n    ".join(f'("{name}", "{module}")' for name, module in pairs)
        origin_check = [
            "run_cmd do", "  let env ← Lean.getEnv",
            f"  let mappings : List (String × String) := [{entries}]",
            "  for (decl, expected) in mappings do",
            "    let actual := (env.getModuleIdxFor? decl.toName).map fun i => env.allImportedModuleNames[i.toNat]!.toString",
            "    unless actual == some expected do",
            '      throwError "Expected {decl} in {expected}, found {actual}"',
        ]
    source = "\n".join([*(["import Lean"] if check_origins else []), *("import " + x for x in modules), "", *origin_check,
                        *("#check @" + e["declaration"] for e in endpoints),
                        *("#print axioms " + x for x in declarations), ""])
    path = directory / "axioms.lean"
    path.write_text(source, encoding="utf-8", newline="\n")
    code, problem = 0, None
    if rebuild:
        code = execute_lean(
            config, [config["lake"], "build", *("+" + m for m in sorted(rebuild))], cwd=project,
            log=directory / "matched-modules.log",
            timeout=config["build_timeout_seconds"], env=lake_environment(config),
        )
        if code:
            problem = "Could not build the matched modules. See " + str(directory / "matched-modules.log")
    if not code:
        code = execute_lean(
            config, [config["lake"], "lean", str(path.resolve())],
            cwd=project, log=directory / "axioms.log", timeout=config["build_timeout_seconds"], env=lake_environment(config),
        )
        if code:
            problem = "Lean could not check the matched declarations. " + log_tail(directory / "axioms.log", 1800)
    axioms = {}
    if code == 0:
        try:
            axioms = parse_axioms((directory / "axioms.log").read_text(encoding="utf-8"), declarations)
        except ValueError as error:
            problem = str(error)
    forbidden = {name: sorted(set(values) - ALLOWED_AXIOMS) for name, values in axioms.items() if set(values) - ALLOWED_AXIOMS}
    report = {"passed": code == 0 and not problem and not forbidden,
              "returncode": code, "axioms": axioms, "forbidden_axioms": forbidden, "error": problem,
              "allowed_axioms": sorted(ALLOWED_AXIOMS), "checked_bridge_endpoints": endpoints if code == 0 else []}
    if rebuild:
        report["build_modules"] = sorted(rebuild)
    if check_origins and report["passed"]:
        report["declaration_modules"] = dict(pairs)
    if report["passed"]:
        report["module_sources"] = _import_sources(config, project, modules)
    atomic_json(directory / "axioms.json", report)
    return report
