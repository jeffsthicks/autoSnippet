"""Package checked article editions and the Lean modules they use."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import shlex
import subprocess
from tempfile import TemporaryDirectory
import tomllib
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from . import library, portable, verify
from .cache import local_dependency_path
from .files import is_project_file
from .lake_project import module_files, module_imports, package_config
from .library_updates import active_lake
from .process import log_tail


def public_correspondence(document):
    report = document["correspondence"]
    return {
        "verdict": report["verdict"],
        "summary": report["summary"],
        "matches": [
            {key: match[key] for key in ("source_id", "module", "declaration", "explanation", "source_excerpt")
             if key in match}
            for match in report["matches"]
        ],
        "unmatched": [{"source_id": row["source_id"], "reason": row["reason"]} for row in report["unmatched"]],
        "context_only": [{"source_id": row["source_id"], "reason": row["reason"]}
                         for row in report.get("context_only", [])],
    }


def add_article(archive, document, repository):
    identity = document["id"]
    paper = document["article"]
    sources = []
    written = {}
    for source in paper["sources"]:
        path = source["path"]
        data = source["text"].encode()
        checksum = hashlib.sha256(data).hexdigest()
        if (not library.relative_path(path) or "\\" in path or checksum != source["sha256"]
                or written.get(path, checksum) != checksum):
            raise ValueError("Invalid retained bytes for passage " + source["id"])
        member = f"paper/{identity}/{path}"
        if path not in written:
            archive.writestr(member, data)
            written[path] = checksum
        sources.append({"id": source["id"], "path": path, "sha256": checksum, "file": member})

    notices = []
    names = library.git(repository, "ls-tree", "-z", "--name-only", paper["revision"]).decode().split("\0")
    for path in names:
        if re.fullmatch(r"(LICENSE|COPYING|NOTICE)([.-].*)?", path, re.I):
            member = f"paper/{identity}/{path}"
            if path not in written:
                archive.writestr(member, library.blob(repository, paper["revision"], path))
            notices.append(member)

    verification = document["verification"]
    axioms = verification["axioms"]
    manifest = {
        "format": "autoformalizer.release-correspondence.v1",
        "id": identity,
        "article": {key: paper[key] for key in ("id", "title", "revision") if key in paper} | {"sources": sources, "notices": notices},
        "library": {key: document["library"][key] for key in ("name", "revision")},
        "correspondence": public_correspondence(document),
        "matcher": {key: document["matcher"][key] for key in ("model", "reasoning_effort")
                    if key in document.get("matcher", {})},
        "verification": {
            "build": {key: verification["build"][key] for key in ("passed", "project_sha256")
                      if key in verification["build"]},
            "axioms": {key: axioms[key] for key in ("passed", "allowed_axioms", "axioms", "declaration_modules")
                       if key in axioms},
        },
        "human_review": document["human_review"],
    }
    member = f"correspondence/{identity}.json"
    archive.writestr(member, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return member


def network_git_url(url):
    if not isinstance(url, str):
        return False
    if "://" in url:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https", "git", "ssh"} and bool(parsed.hostname)
    return bool(re.fullmatch(r"(?:[\w.-]+@)?[\w.-]+:[^:\\].*", url) and not re.match(r"^[A-Za-z]:", url))


def stage_modules(config, project, revision, stage, roots, assets):
    entries = library.git(project, "ls-tree", "-rz", revision).decode().split("\0")
    modes = {path: header.split()[0] for entry in entries if entry
             for header, path in [entry.split("\t", 1)]}
    tracked = set(modes)
    configs = tracked.intersection(("lakefile.toml", "lakefile.lean"))
    if len(configs) != 1 or "lean-toolchain" not in tracked:
        raise ValueError("Release requires one committed Lake configuration and lean-toolchain")
    files = configs | (tracked & {"lean-toolchain", "lake-manifest.json", "LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE", "COPYING"})
    for path in assets:
        if not library.relative_path(path) or "\\" in path or not is_project_file(Path(path)):
            raise ValueError("Use a repository-relative build input with --asset")
        files.add(path)

    if "lake-manifest.json" in files:
        manifest = json.loads(library.blob(project, revision, "lake-manifest.json"))
        for package in manifest["packages"]:
            if package["type"] == "path":
                directory = local_dependency_path(package).as_posix() + "/"
                files.update(path for path in tracked if path.startswith(directory) and is_project_file(Path(path))
                             and not set(Path(path).parts) & {".gitignore", ".gitattributes", ".github"})
            elif package["type"] == "git":
                if (not network_git_url(package.get("url"))
                        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", package.get("rev") or "")):
                    raise ValueError("Release dependency " + package["name"]
                                     + " needs a network Git URL and full commit, or a vendored path inside the package")

    def stage_file(path):
        data = library.blob(project, revision, path)
        target = stage / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if modes[path] == "100755":
            target.chmod(0o755)

    for path in sorted(files):
        stage_file(path)
    config = active_lake(config, stage)
    config = {**config, "library": {**config["library"], "project": str(stage)}, "distribution_build": True}
    specification = package_config(config, stage, stage.parent)
    if "lake-manifest.json" not in files and specification.get("require"):
        raise ValueError("Commit lake-manifest.json to pin the release dependencies")
    for requirement in specification.get("require", []):
        if "git" in requirement and not network_git_url(requirement["git"]):
            raise ValueError("Release requires a network Git URL for " + requirement["name"])
    library.pinned_dependencies(stage)
    modules = module_files(specification, {path for path in tracked if "\\" not in path and is_project_file(Path(path))})
    pending = roots & modules.keys()
    included = set()
    while pending:
        batch = {modules[module] for module in pending}
        for path in sorted(batch):
            stage_file(path)
        included.update(pending)
        try:
            pending = {dependency for _, imports in module_imports(config, stage, batch)
                       for dependency in imports if dependency in modules and dependency not in included}
        except (subprocess.SubprocessError, KeyError, TypeError) as error:
            raise ValueError("Could not determine the release's Lean imports") from error
        files.update(batch)
    selected = {module: modules[module] for module in sorted(included)}
    scope_package(stage, specification, selected)
    return config, (files - configs) | {"lakefile.toml"}, selected


def toml_value(value):
    if isinstance(value, dict):
        pairs = (f"{json.dumps(key)} = {toml_value(item)}" for key, item in value.items())
        return "{ " + ", ".join(pairs) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(map(toml_value, value)) + "]"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (str, bool, int)):
        return json.dumps(value, ensure_ascii=False)
    return value.isoformat()


def scope_package(stage, specification, modules):
    """Keep Lake's build options and declare only libraries and roots in the slice."""
    selected = []
    for lib in specification.get("lean_lib", []):
        spec = {**specification, "lean_lib": [lib]}
        names = sorted(module_files(spec, modules.values()))
        if names:
            selected.append({**lib, "roots": names, "globs": names})
    unrelated = {"lean_lib", "lean_exe", "input_file", "input_dir", "testDriver", "lintDriver",
                 "testDriverArgs", "lintDriverArgs", "defaultTargets"}
    scoped = {key: value for key, value in specification.items() if key not in unrelated}
    scoped["defaultTargets"] = [lib["name"] for lib in selected]
    scoped["lean_lib"] = selected
    text = "\n".join(f"{json.dumps(key)} = {toml_value(value)}" for key, value in scoped.items()) + "\n"
    if tomllib.loads(text) != scoped:
        raise ValueError("Could not retain the release's Lake build options")
    (stage / "lakefile.lean").unlink(missing_ok=True)
    (stage / "lakefile.toml").write_text(text, encoding="utf-8", newline="")


def write_member(root, path, data):
    portable.require_path(path)
    target = root / path
    if target.exists():
        if not target.is_file() or target.read_bytes() != data:
            raise ValueError("Conflicting companion files: " + path)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def write_record(root, path, value):
    write_member(root, path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def upstream_module(repo, checkout, packages, module, doc, config):
    held = doc.get("dependency_sources", {}).get(module)
    if not held:
        raise ValueError("Missing retained dependency source for " + module)
    package = held["package"]
    pin = packages.get(package)
    if pin and pin["type"] == "path":
        path = held["path"]
        portable.require_path(path)
        data = (repo / path).read_bytes()
    else:
        suffix = module.replace(".", "/") + ".lean"
        if pin and pin["type"] == "git":
            directory = checkout / ".lake/packages" / package
            data = library.blob(directory, pin["rev"], held["path"])
            names = library.git(directory, "ls-tree", "--name-only", pin["rev"]).decode().splitlines()
            notices = {n: library.blob(directory, pin["rev"], n) for n in names
                       if re.fullmatch(r"(LICENSE|COPYING|NOTICE)([.-].*)?", n, re.I)}
            origin = {"package": package, "url": pin["url"], "revision": pin["rev"]}
            group = package
        else:
            toolchain = (repo / "lean-toolchain").read_text(encoding="utf-8").strip()
            if package != toolchain:
                raise ValueError("No pinned source for " + module)
            result = subprocess.run([config["lake"], "env", "lean", "--print-prefix"], cwd=checkout,
                                    env=verify.lake_environment(config), capture_output=True, text=True, check=True)
            prefix = Path(result.stdout.strip())
            sources = [prefix / source / suffix for source in ("src/lean", "src/lean/lake")]
            data = next((file.read_bytes() for file in sources if file.is_file()), None)
            notices = {file.name: file.read_bytes() for file in prefix.glob("LICENSE*") if file.is_file()}
            origin = {"package": package, "toolchain": toolchain}
            group = "lean-toolchain"
        if not notices:
            raise ValueError("Missing upstream license for " + package)
        directory = "correspondence/upstream/" + group + "/"
        for filename, content in notices.items():
            write_member(repo, directory + filename, content)
        write_record(repo, directory + "origin.json", origin)
        path = directory + suffix
        if data is None:
            raise ValueError("Missing pinned toolchain source for " + module)
        write_member(repo, path, data)
    if data != held["source"].encode():
        raise ValueError("Dependency source differs from its retained edition: " + module)
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "package": package}


def make_companion(checkout, recipient, files, modules, documents, name, title, audit, config, output):
    repo = recipient / "companion"
    repo.mkdir()
    inputs = {}
    for path in sorted(files):
        data = (checkout / path).read_bytes()
        # Build assets can include hidden project files; companion paths are public.
        inputs[path] = write_member(repo, path, data)
        shutil.copymode(checkout / path, repo / path)
    packages = {}
    if "lake-manifest.json" in files:
        packages = {p["name"]: p for p in json.loads((repo / "lake-manifest.json").read_bytes())["packages"]}
    articles = []
    for doc in documents:
        article = doc["article"]
        prefix = "paper/" + doc["id"] + "/"
        released = json.loads((recipient / "correspondence" / (doc["id"] + ".json")).read_bytes())
        for path in released["article"]["notices"]:
            write_member(repo, path, (recipient / path).read_bytes())
        refs = []
        for source in article["sources"]:
            path = prefix + source["path"]
            checksum = write_member(repo, path, (recipient / path).read_bytes())
            refs.append({"id": source["id"], "path": path, "sha256": checksum})
        manifest = "articles/" + doc["id"] + ".json"
        write_record(repo, manifest, {k: article[k] for k in ("id", "title") if k in article} | {"sources": refs})
        cited = {}
        declarations = {}
        for match in doc["correspondence"]["matches"]:
            module = match["module"]
            declarations[match["declaration"]] = module
            if module not in cited:
                if module in modules:
                    path = modules[module]
                    cited[module] = {"path": path, "sha256": inputs[path]}
                else:
                    cited[module] = upstream_module(repo, checkout, packages, module, doc, config)
        report = "correspondence/" + doc["id"] + ".json"
        write_record(repo, report, {
            "format": "autoformalizer.repository-correspondence.v1", "article": article["id"],
            "sources": {s["id"]: s["sha256"] for s in refs}, "build_inputs": inputs, "modules": cited,
            "correspondence": released["correspondence"], "matcher": released["matcher"],
            "human_review": doc["human_review"],
            "source_edition": {"annotation": doc["id"], "article_revision": article["revision"],
                               "library": {k: doc["library"][k] for k in ("name", "revision")}},
            "verification": {"build": {"passed": True}, "axioms": {
                "passed": True, "declaration_modules": declarations,
                "axioms": {d: audit["axioms"][d] for d in declarations}}},
        })
        articles.append({"manifest": manifest, "correspondence": report})
    write_record(repo, "autoformalizer.json", {"format": "autoformalizer.repository.v1",
                 "name": name, "title": title, "articles": articles})
    if not (repo / ".gitignore").exists():
        (repo / ".gitignore").write_text(".lake/\n*.local.json\n", encoding="utf-8", newline="")
    library.git(repo, "init", "-q", "--initial-branch=main")
    library.git(repo, "-c", "core.autocrlf=false", "add", "-f", "--", ".")
    library.git(repo, "-c", "user.name=Autoformalizer", "-c", "user.email=autoformalizer@localhost",
                "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", "commit", "-qm", title)
    portable.validate(repo)
    library.git(repo, "bundle", "create", str(output), "refs/heads/main", "HEAD")


def export(config, identities, output, *, assets=(), check=False, repository=None, companion=False, title=None):
    name, project, repositories = library.settings(config)
    output = Path(output).expanduser().resolve()
    if output.exists() or any(output.is_relative_to(root) for root in (project, *repositories.values())):
        raise ValueError("Choose a new release archive outside the input repositories")
    documents = [library.annotations(config["database"], identity=identity) for identity in dict.fromkeys(identities)]
    if not documents or any(
        doc.get("legacy") or doc["library"]["name"] != name or doc["correspondence"]["verdict"] != "match"
        or not all(doc.get("verification", {}).get(kind, {}).get("passed") for kind in ("build", "axioms"))
        for doc in documents
    ):
        raise ValueError("Choose checked, library-backed annotations for this release")
    if companion and (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) or title is not None and not title.strip()):
        raise ValueError("Companions need a stable library name and a nonempty title")
    if companion and len({doc["article"]["id"] for doc in documents}) != len(documents):
        raise ValueError("Select one edition of each article for a companion")
    owners = {library.repository_key(repositories, doc["article"].get("repository") or doc.get("source_repository"))
              for doc in documents}
    if len(owners) != 1 or None in owners:
        raise ValueError("A release must contain annotations owned by one registered article repository")
    if repository is not None and library.select_repository(repositories, repository)[0] not in owners:
        raise ValueError("A release annotation belongs to a different article repository")
    revision = documents[0]["library"]["revision"]
    if any(doc["library"]["revision"] != revision for doc in documents):
        raise ValueError("Release annotations must cite the same Lean revision")
    pinned = library.git(project, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
    if pinned != revision:
        raise ValueError("Release requires a full Lean commit id")

    matches = [match for doc in documents for match in doc["correspondence"]["matches"]]
    roots = {match["module"] for match in matches}
    targets = sorted(module for module in roots if module.split(".", 1)[0] not in {"Init", "Lean", "Std", "Lake"})
    if not all(verify.lean_name(module) for module in roots):
        raise ValueError("Invalid release module name")
    commands = [["lake", "build", *("+" + module for module in targets)]] if targets else []
    with TemporaryDirectory() as directory:
        root = Path(directory)
        stage = root / "lean"
        stage.mkdir()
        config, files, modules = stage_modules(config, project, revision, stage, roots, assets)
        before = {path: (stage / path).read_bytes() for path in files}
        manifest = {
            "format": "autoformalizer.release.v1",
            "library": {"name": name, "revision": revision},
            "local_modules": modules,
            "cited_modules": sorted(roots),
            "build_commands": commands,
        }
        with TemporaryDirectory(dir=output.parent) as delivery:
            staged = Path(delivery) / "release.zip"
            with ZipFile(staged, "w", compression=ZIP_DEFLATED) as archive:
                for path in sorted(files):
                    archive.write(stage / path, "lean/" + path)
                owner = repositories[next(iter(owners))]
                manifest["correspondence"] = [add_article(archive, doc, owner) for doc in documents]

            audit = None
            if check or companion:
                # Check only files actually delivered, with a fresh dependency cache.
                recipient = root / "recipient"
                with ZipFile(staged) as archive:
                    archive.extractall(recipient)
                    for entry in archive.infolist():
                        if entry.external_attr >> 16 & 0o111:
                            (recipient / entry.filename).chmod(0o755)
                checkout = recipient / "lean"
                config = {**config, "library": {**config["library"], "project": str(checkout)}}
                pin = (checkout / "lean-toolchain").read_text(encoding="utf-8").strip()
                if pin.startswith("leanprover/lean4:v"):
                    version = subprocess.run([config["lake"], "--version"], cwd=checkout, capture_output=True,
                                             text=True, env=verify.lake_environment(config),
                                             timeout=config["build_timeout_seconds"] or None)
                    if version.returncode or "(Lean version " + pin.split(":v")[1] + ")" not in version.stdout:
                        raise ValueError("Use Lake from the pinned release toolchain " + pin)
                if not verify.build(config, checkout, root, allow_empty=not modules)["passed"]:
                    raise ValueError("The released Lake package failed to build: " + log_tail(root / "build.log", 1800))
                if matches:
                    audit = verify.audit(config, checkout, root, matches, check_origins=True)
                    if not audit["passed"]:
                        raise ValueError("The release failed its Lean build or axiom audit: " + str(audit["error"]))
                if any(data != (checkout / path).read_bytes() for path, data in before.items()):
                    raise ValueError("Lake changed a delivered build input during verification")

            manifest["bundle_axiom_audit"] = (
                {key: audit[key] for key in ("passed", "axioms", "declaration_modules")} if audit else None
            )
            if companion:
                staged = Path(delivery) / "companion.bundle"
                make_companion(checkout, recipient, files, modules, documents, name, title or name, audit, config, staged)
            else:
                with ZipFile(staged, "a", compression=ZIP_DEFLATED) as archive:
                    archive.writestr("release.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
                    instructions = "From the lean directory, run:\n\n" + "\n".join(map(shlex.join, commands))
                    if not commands:
                        instructions = "This edition has no cited modules that require a Lake build."
                    archive.writestr("README.txt", instructions + "\n\nSee release.json for pinned revisions and correspondence paths.\n")
            # Publish atomically and preserve an existing archive if another export won the race.
            output.hardlink_to(staged)
    if companion:
        return {"bundle": str(output), "format": "autoformalizer.repository.v1", "library": manifest["library"],
                "articles": [doc["article"]["id"] for doc in documents]}
    return {"archive": str(output), **manifest}
