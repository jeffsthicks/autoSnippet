"""Seed private Lake workspaces and prune generated build output."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

from formalization_viewer.schema import local_dependency_path

from .files import GIT_COMMAND, digest, is_link, project_files, remove_tree

if sys.platform == "linux":
    import fcntl


def _copy_file(source, destination):
    """Use copy-on-write when available, never shared writable hard links."""
    if not stat.S_ISREG(os.stat(source).st_mode):
        raise ValueError("Cache contains a non-regular file")
    if sys.platform != "linux":
        return shutil.copy2(source, destination)
    try:
        with open(source, "rb") as incoming, open(destination, "wb") as outgoing:
            fcntl.ioctl(outgoing.fileno(), 0x40049409, incoming.fileno())  # Linux FICLONE
        shutil.copystat(source, destination)
    except OSError:
        shutil.copy2(source, destination)
    return destination


def _check_links(root):
    """Allow relative internal file links that remain private after copying."""
    root = root.resolve()
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            path = Path(directory) / name
            if is_link(path) and (path.is_dir() or Path(os.readlink(path)).anchor
                                  or not path.resolve().is_relative_to(root)):
                raise ValueError("Cache contains an absolute, directory or external symlink")


def _git(root, *args):
    completed = subprocess.run([*GIT_COMMAND, "-C", str(root), *args], capture_output=True, encoding="utf-8", errors="replace",
                               check=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return completed.stdout.strip()


def _package_name(name):
    return (isinstance(name, str) and name not in ("", ".", "..")
            and not Path(name).anchor and not any(char in name for char in ("/", "\\", "\0")))


def pinned_dependencies(project):
    manifest = project / "lake-manifest.json"
    if not manifest.is_file():
        return []
    value = json.loads(manifest.read_bytes())
    packages_dir = value.get("packagesDir", ".lake/packages")
    if not isinstance(packages_dir, str) or Path(packages_dir) != Path(".lake/packages"):
        raise ValueError("Custom dependency directories need ordinary Lake preparation")
    if is_link(project / ".lake/packages"):
        raise ValueError("Dependency cache directory is a symlink")
    result = []
    for package in value.get("packages", []):
        name, revision = package.get("name"), package.get("rev")
        if package.get("type") == "path" and _package_name(name):
            relative = local_dependency_path(package)
            if any(is_link(project / p) for p in (relative, *relative.parents)):
                raise ValueError("Local dependency directory is a symlink")
            if not any((project / relative / file).is_file() for file in ("lakefile.toml", "lakefile.lean")):
                raise ValueError("Local dependency is missing its Lake configuration: " + name)
            continue  # Its inputs are copied as part of the project, never as a Git cache.
        if (package.get("type") != "git" or not _package_name(name)
                or not isinstance(revision, str) or not revision):
            raise ValueError("Cache reuse requires pinned Git dependencies")
        root = project / ".lake/packages" / name
        if not root.exists():
            continue  # Lake prepares missing dependencies normally.
        if is_link(root) or not (root / ".git").is_dir() or is_link(root / ".git"):
            raise ValueError("Dependency cache is not an isolated Git checkout")
        if _git(root, "rev-parse", "HEAD") != revision or _git(root, "status", "--porcelain", "--untracked-files=normal"):
            raise ValueError("Dependency checkout does not match its clean pinned revision: " + name)
        result.append(name)
    return result


def seed_cache(source, destination, expected_files):
    """Copy only existing build/dependency caches, with safe cold-start fallback.

    Compiled artifacts are candidates for reuse, not verification evidence.
    Lake's ordinary traces check compiler, options, sources and dependencies on
    the next build. Configuration caches are deliberately regenerated in the
    new workspace. Nothing is fetched or built here.
    """
    source, destination = Path(source).resolve(), Path(destination).resolve()
    cache = source / ".lake"
    target = destination / ".lake"
    report = {"status": "skipped", "source_project": str(source),
              "source_project_sha256": digest(expected_files)}
    if not cache.is_dir():
        return {**report, "reason": "No existing Lake cache"}
    if target.exists():
        raise ValueError("Destination cache already exists")
    try:
        if is_link(cache):
            raise ValueError("Seed cache is a symlink")
        packages = pinned_dependencies(source)
        roots = ([Path("build")] if (cache / "build").is_dir() else [])
        roots += [Path("packages") / name for name in packages]
        if not roots:
            return {**report, "reason": "No reusable build or pinned dependency cache"}
        for relative in roots:
            root = cache / relative
            if is_link(root):
                raise ValueError("Cache subtree is a symlink")
            _check_links(root)
            shutil.copytree(root, target / relative, copy_function=_copy_file, symlinks=True,
                            ignore=shutil.ignore_patterns(".env*", "*.local.json", ".codex", ".claude"))
        if pinned_dependencies(source) != packages or pinned_dependencies(destination) != packages:
            raise ValueError("Dependency cache changed while copying")
        report.update(status="seeded", copied=[p.as_posix() for p in roots],
                      validation="Lake validates traces on the next build; no proof approval is inherited")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if target.exists():
            remove_tree(target)
        report.update(reason=str(error))
    if project_files(source) != expected_files or project_files(destination) != expected_files:
        if target.exists():
            remove_tree(target)
        raise ValueError("Input project changed while copying its Lake cache")
    return report


def prune_builds(project, *, dry_run=False):
    """Remove generated default Lake build trees, keeping dependency checkouts."""
    builds, skipped = [], {}

    # Refuse mounted trees as well as symlinked parents. A bind mount can
    # expose another project's cache even when it has the same device number.
    mounts = set()
    mountinfo = Path("/proc/self/mountinfo")
    if mountinfo.is_file():
        for line in mountinfo.read_text(encoding="utf-8").splitlines():
            path = line.split()[4]
            for escape, value in [(r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")]:
                path = path.replace(escape, value)
            mounts.add(Path(path))

    def ordinary(path):
        return path.is_dir() and not is_link(path) and path not in mounts and not os.path.ismount(path)

    def prune(path, package=None):
        relative = path.relative_to(project).as_posix()
        if not ordinary(path.parent) or not ordinary(path) or any(path in m.parents for m in mounts):
            if path.exists() or is_link(path):
                skipped[relative] = "Build tree or its parent is linked, mounted, or irregular"
            return
        try:
            if package:
                root, revision = package
                if (not ordinary(root / ".git") or _git(root, "rev-parse", "HEAD") != revision
                        or _git(root, "ls-files", "--", ".lake/build")):
                    skipped[relative] = "Dependency does not have a pinned checkout with an untracked build tree"
                    return
            if not dry_run:
                remove_tree(path)
            builds.append(relative)
        except (OSError, subprocess.SubprocessError) as error:
            skipped[relative] = str(error)

    lake = project / ".lake"
    if not ordinary(project) or not ordinary(lake):
        if lake.exists() or is_link(lake):
            skipped[".lake"] = "Project or Lake directory is linked, mounted, or irregular"
        return {"builds": builds, "skipped": skipped}

    prune(lake / "build")
    manifest_path = project / "lake-manifest.json"
    packages = lake / "packages"
    if ordinary(packages) and manifest_path.is_file() and not is_link(manifest_path):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("packages"), list):
                raise ValueError("Invalid Lake dependency manifest")
            if manifest.get("packagesDir", ".lake/packages") == ".lake/packages":
                for package in manifest["packages"]:
                    if not isinstance(package, dict):
                        raise ValueError("Invalid Lake dependency manifest entry")
                    name, revision = package.get("name"), package.get("rev")
                    if package.get("type") == "git" and _package_name(name) and isinstance(revision, str) and revision:
                        root = packages / name
                        if ordinary(root):
                            prune(root / ".lake/build", (root, revision))
        except (OSError, ValueError) as error:
            skipped[".lake/packages"] = str(error)
    elif packages.exists() or is_link(packages):
        skipped[".lake/packages"] = "Missing regular manifest or dependency directory"
    return {"builds": builds, "skipped": skipped}


def prune_after_completion(project, config):
    if config.get("keep_completed_cache", False):
        return
    try:
        for path, reason in prune_builds(project)["skipped"].items():
            print(f"autoformalizer: retained cache at {project / path}: {reason}", file=sys.stderr)
    except OSError as error:
        print(f"autoformalizer: cache cleanup failed for {project}: {error}", file=sys.stderr)
