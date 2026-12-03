"""Local dashboard workspace registration and Lake project setup."""

from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory, mkdtemp

from . import app, catalog, library, library_index, portable, verify
from .locking import worker_lock
from .files import GIT_COMMAND, atomic_json, digest, external_state, is_link, read_atomic_json, read_settings, remove_tree
from .process import execute, log_tail
from .workspace_git import display_url


SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
RESERVED = {"activity", "api", "articles", "explorer", "library", "snippets", "vendor"}
DEFAULT_STATE = Path.home() / ".local/state/autoformalizer"


def prefix(title, slug=None):
    if slug is None:
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if not isinstance(slug, str) or not re.fullmatch(SLUG, slug) or slug in RESERVED:
        raise ValueError("Invalid workspace URL slug for " + title)
    return "/" + slug


def read_config(path):
    value = read_atomic_json(path)
    if not isinstance(value, dict):
        raise ValueError("Workspace configuration must be a JSON object")
    return value


@dataclass
class Registration:
    title: str
    prefix: str
    config: Path | None = None
    settings: dict | None = None
    companion: Path | None = None

    @property
    def project(self):
        project = ((self.settings or {}).get("library") or {}).get("project")
        return self.companion or (Path(project).expanduser().resolve() if project else None)

    @property
    def state(self):
        return Path(self.settings.get("state_dir") or DEFAULT_STATE).expanduser().resolve()

    @property
    def database(self):
        return Path(self.settings.get("database") or self.state / "catalog.sqlite").expanduser().resolve()


def registrations(path, root):
    title = root.get("workspace_title") or "Autoformalizer"
    if not isinstance(title, str):
        raise ValueError("The main workspace title must be text")
    children = root.get("workspaces", {})
    if not isinstance(children, dict):
        raise ValueError("Workspaces must map a name to a config path and optional URL slug")
    entries = [Registration(title, prefix(title, root.get("workspace_slug")) if children else "", path, root)]
    for name, entry in children.items():
        if not name.strip() or not isinstance(entry, dict):
            raise ValueError("Each workspace needs a local config path")
        mount = prefix(name, entry.get("slug"))
        if set(entry) <= {"repository", "slug"} and entry.get("repository"):
            repository = (path.parent / Path(entry["repository"]).expanduser()).resolve()
            entries.append(Registration(name, mount, companion=repository))
            continue
        if not isinstance(entry.get("config"), str) or not entry["config"].strip():
            raise ValueError("Each workspace needs a local config path")
        child = (path.parent / Path(entry["config"]).expanduser()).resolve()
        settings = read_settings(child)
        if not settings.get("library"):
            raise ValueError("Choose a library config for " + name)
        entries.append(Registration(name, mount, child, settings))
    if len(entries) > 1:
        local = [entry for entry in entries if entry.settings is not None]
        projects = [entry.project for entry in entries if entry.project]
        groups = ([entry.prefix for entry in entries], [entry.config for entry in local],
                  [entry.state for entry in local], [entry.database for entry in local],
                  projects, [entry.title for entry in entries])
        if any(len(set(items)) != len(items) for items in groups):
            raise ValueError("Use a distinct URL slug, config, state directory, catalog, Lean checkout and title for each workspace")
    return entries


def local_config(path):
    return path is not None and Path(path).name.endswith(".local.json")


def load_registry(path):
    if path is None or (local_config(path) and not path.exists()):
        return {}
    return read_settings(path)


def seed_project(project, title, slug, config, primary):
    lake = config["lake"]
    env = verify.lake_environment({"lake": lake})

    def command(*args):
        try:
            return subprocess.run([lake, *args], cwd=project, env=env, capture_output=True, text=True,
                                  timeout=config["build_timeout_seconds"] or None)
        except subprocess.TimeoutExpired as error:
            raise ValueError("Lake timed out during workspace setup") from error

    pin = primary / "lean-toolchain" if primary else None
    if pin and pin.is_file():
        toolchain = pin.read_text(encoding="utf-8").strip()
    else:
        version = command("--version")
        match = re.search(r"\bLean version ([0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.]+)?)\)", version.stdout)
        if version.returncode or not match:
            raise ValueError("Unable to identify the Lean toolchain from Lake: " + version.stderr.strip())
        toolchain = "leanprover/lean4:v" + match[1]
    module = "".join(part.capitalize() for part in slug.split("-"))
    if module[0].isdigit():
        module = "Project" + module
    (project / "lean-toolchain").write_text(toolchain + "\n", encoding="utf-8", newline="")
    (project / "lakefile.toml").write_text(
        f'name = "{slug.replace("-", "_")}"\nversion = "0.1.0"\n'
        f'defaultTargets = ["{module}"]\n\n[[lean_lib]]\nname = "{module}"\n', encoding="utf-8", newline=""
    )
    (project / (module + ".lean")).write_text("/-! # " + title.replace("/-", "/ -").replace("-/", "- /") + " -/\n", encoding="utf-8", newline="")
    (project / ".gitignore").write_text("/.lake/\n*.local.json\n", encoding="utf-8", newline="")
    build = command("build")
    if build.returncode:
        raise ValueError("Initial Lake build failed: " + (build.stderr + build.stdout).strip()[-1800:])
    library.git(project, "init", "--initial-branch=main")
    library.git(project, "config", "core.autocrlf", "false")
    library.git(project, "add", "--", ".gitignore", module + ".lean", "lakefile.toml", "lean-toolchain", "lake-manifest.json")
    library.git(project, "-c", "user.name=Autoformalizer", "-c", "user.email=autoformalizer@localhost",
                "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", "commit", "-m", "Initialize " + title)


def check_project(project):
    if Path(library.git(project, "rev-parse", "--show-toplevel").decode().strip()).resolve() != project:
        raise ValueError("Choose the root of a Git checkout")
    library.blob(project, "HEAD", "lean-toolchain")
    if not any(library.git(project, "ls-tree", "HEAD", "--", name).startswith((b"100644 blob ", b"100755 blob "))
               for name in ("lakefile.toml", "lakefile.lean")):
        raise ValueError("The checkout needs a committed Lake configuration")


def clone_project(checkout, remote, branch, *, cwd):
    command = [*GIT_COMMAND, "-c", "protocol.ext.allow=never", "clone", "--quiet", "--no-local",
               "--no-recurse-submodules", "--config", "core.autocrlf=false", "--origin", "origin"]
    if branch:
        command.append("--branch=" + branch)
    command.extend(("--", os.path.expanduser(remote), str(checkout)))
    with TemporaryDirectory(prefix="autoformalizer-clone-") as scratch:
        log = Path(scratch) / "clone.log"
        try:
            code = execute(command, cwd=cwd, log=log, timeout=300, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except subprocess.TimeoutExpired as error:
            raise ValueError("Git clone timed out") from error
        except RuntimeError as error:
            raise ValueError(f"Git clone stopped: {error}") from error
        if code:
            detail = log_tail(log, 2000).strip().replace(remote, display_url(remote))
            raise ValueError("Git clone failed" + (": " + detail if detail else ""))
    try:
        library.git(checkout, "symbolic-ref", "HEAD")
    except ValueError as error:
        raise ValueError("Choose a Git branch for an editable workspace") from error
    check_project(checkout)


def import_checkout(checkout):
    check_project(checkout)
    return {
        "revision": library.clean_revision(checkout),
        "ref": library.git(checkout, "symbolic-ref", "HEAD").decode().strip(),
        "origin": digest(library.git(checkout, "remote", "get-url", "origin").decode().strip()),
    }


def clone_staging(checkout, saved):
    name = saved.get("staging", "")
    if not re.fullmatch(r"\.autoformalizer-clone-[\w-]+", name):
        raise ValueError("Invalid retained clone directory")
    stage = checkout.parent / name
    if is_link(stage) or stage.resolve().parent != checkout.parent:
        raise ValueError("The retained clone directory has moved")
    return stage


def retain_clone(checkout, remote, branch, registry, checkpoint, request, reuse_state, saved, cleanup):
    if checkout.exists() or checkout.is_symlink():
        raise ValueError("The new checkout path is already in use: " + str(checkout))
    if saved is None:
        work = checkpoint.parent
        if not reuse_state:
            work.parent.mkdir(parents=True)
            cleanup.callback(remove_tree, work.parent)
        work.mkdir()
        if reuse_state:
            cleanup.callback(remove_tree, work)
    else:
        # Only the private transfer directory is disposable before a revision is pinned.
        incomplete = clone_staging(checkout, saved)
        if incomplete.is_dir():
            remove_tree(incomplete)
    # The completed clone can be renamed atomically on the destination volume.
    with TemporaryDirectory(prefix=".autoformalizer-clone-", dir=checkout.parent) as temporary:
        record = {"request": request, "staging": Path(temporary).name}
        atomic_json(checkpoint, record)
        stage = Path(temporary) / "checkout"
        clone_project(stage, remote, branch, cwd=registry.parent)
        record["checkout"] = import_checkout(stage)
        atomic_json(checkpoint, record)
        stage.rename(checkout)
        if saved is None:
            cleanup.callback(remove_tree, checkout)
    return record


def initialize(registry, title, *, project=None, directory=None, remote=None, branch=None,
               prepare_companion=portable.validate, report=lambda *_: None):
    registry = Path(registry).expanduser().resolve()
    if not local_config(registry):
        raise ValueError("Use a *.local.json dashboard configuration")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 100 or not title.isprintable():
        raise ValueError("Enter a workspace name of up to 100 characters")
    title = title.strip()
    if project is not None and (directory is not None or remote is not None):
        raise ValueError("Choose an existing checkout or create a new one")
    for value in (project, directory):
        if value is not None and (not isinstance(value, (str, Path)) or not str(value).strip()):
            raise ValueError("Enter a checkout path")
    if remote is not None:
        if not isinstance(remote, str) or not remote.strip() or len(remote) > 4096 or not remote.isprintable():
            raise ValueError("Enter a Git repository URL or local path")
        remote = remote.strip()
    if branch is not None:
        if remote is None or not isinstance(branch, str) or not branch.strip() or len(branch) > 240 or not branch.isprintable():
            raise ValueError("Enter a branch name for the Git import")
        branch = branch.strip()
        library.git(registry.parent, "check-ref-format", "refs/heads/" + branch)
    mount = prefix(title)
    slug = mount[1:]
    lock_dir = external_state(load_registry(registry).get("state_dir") or DEFAULT_STATE)
    lock_dir.mkdir(parents=True, exist_ok=True)
    with worker_lock(lock_dir / "workspace-registry.lock", wait=True), ExitStack() as cleanup:
        root = load_registry(registry)
        entries = registrations(registry, root)
        primary = entries[0]
        mounts = {entry.prefix for entry in entries}
        mounts.add(primary.prefix or prefix(primary.title, root.get("workspace_slug")))
        if title.casefold() in {entry.title.casefold() for entry in entries} or mount in mounts:
            raise ValueError("A workspace already uses this name or URL slug")
        primary_project = primary.project
        target = primary_project.parent if primary_project else registry.parent.parent
        checkout = Path(project or directory or target / slug).expanduser().resolve()
        if checkout in {entry.project for entry in entries}:
            raise ValueError("This Lean checkout already belongs to a workspace")
        primary_state = primary.state
        state_parent = primary_state.parent if primary_state.parent.name == "workspaces" else primary_state / "workspaces"
        state = external_state(state_parent / slug)
        database = state / "catalog.sqlite"
        if any(state == entry.state or database == entry.database for entry in entries if entry.settings is not None):
            raise ValueError("This workspace needs a separate state directory and catalog")
        child = registry.with_name(slug + ".local.json")
        work = state / "workspace-import"
        checkpoint = work / "pending.local.json"
        resuming = remote is not None and checkpoint.is_file()
        saved = read_config(checkpoint) if resuming else None
        request = digest([str(registry), title, str(checkout), remote, branch])
        if resuming:
            if saved.get("request") != request:
                raise ValueError("A retained import uses this name. Retry with the original repository, branch and checkout.")
            report("resuming")
        if saved and "checkout" in saved:
            if not checkout.exists():
                temporary = clone_staging(checkout, saved)
                stage = temporary / "checkout"
                if stage.is_dir() and import_checkout(stage) == saved["checkout"]:
                    stage.rename(checkout)
                    temporary.rmdir()
            if import_checkout(checkout) != saved["checkout"]:
                raise ValueError("The retained checkout's branch, revision or origin changed since import")
        if child == registry or (child.exists() and not resuming) or child.is_symlink():
            raise ValueError("Workspace configuration already exists: " + str(child))
        reuse_state = state.exists()
        if reuse_state and not resuming and (not state.is_dir() or any(
                path.name != "lean-worker.local.json" or not remote or not path.is_file() for path in state.iterdir())):
            raise ValueError("Workspace state directory is already in use: " + str(state))

        settings = {key: value for key, value in root.items() if key not in {
            "database", "library", "state_dir", "workspace_slug", "workspace_title", "workspaces"
        }}
        settings.update(workspace_title=title, workspace_slug=slug, state_dir=str(state), library={
            "name": slug.replace("-", "_"), "project": str(checkout), "articles": {slug: str(checkout)},
        })
        if not reuse_state and remote is None:
            state.mkdir(parents=True)
            cleanup.callback(remove_tree, state)
        if remote is not None and (not resuming or "checkout" not in saved):
            report("cloning")
            saved = retain_clone(checkout, remote, branch, registry, checkpoint, request, reuse_state, saved, cleanup)
        elif project is not None:
            check_project(checkout)
        elif not resuming:
            checkout.mkdir()
            cleanup.callback(remove_tree, checkout)
            config = app.configuration(registry if registry.is_file() else None, require_agents=False)
            seed_project(checkout, title, slug, config, primary_project)
        if remote is not None:
            primary_pin = primary_project / "lean-toolchain" if primary_project else None
            if (primary_pin and primary_pin.is_file()
                    and primary_pin.read_bytes().strip() != (checkout / "lean-toolchain").read_bytes().strip()):
                settings.pop("lake", None)

        if library.git(checkout, "ls-tree", "HEAD", "--", "autoformalizer.json"):
            report("checking_companion")
            prepare_companion(checkout)
            settings["library"]["repository_companion"] = True

        if reuse_state and not resuming:
            database.touch(exist_ok=False)
            cleanup.callback(database.unlink)
        with catalog.database(database):
            pass
        if remote is not None:
            if reuse_state and not resuming:
                for suffix in ("", "-wal", "-shm"):
                    cleanup.callback(Path(str(library_index.database(state)) + suffix).unlink, missing_ok=True)
            staged = work / "settings.local.json"
            atomic_json(staged, settings)
            attempt = Path(mkdtemp(prefix="attempt-", dir=work))
            try:
                library_index.prepare(app.configuration(staged, require_agents=False), build_default=True, report=report,
                                      work_dir=attempt, expected_revision=saved["checkout"]["revision"])
            except (subprocess.TimeoutExpired, RuntimeError, OSError) as error:
                cleanup.pop_all()
                detail = "Lake timed out" if isinstance(error, subprocess.TimeoutExpired) else str(error)
                raise ValueError(f"{detail}. Retry the same Git import to resume. Logs: {attempt}") from error
            except KeyboardInterrupt:
                cleanup.pop_all()
                raise
            cleanup.pop_all()
        report("registering")
        if child.exists():
            if not resuming or read_config(child) != settings:
                raise ValueError("Workspace configuration already exists: " + str(child))
        else:
            atomic_json(child, settings)
            if remote is None:
                cleanup.callback(child.unlink)
        root = read_config(registry) if registry.exists() else {}
        root.setdefault("workspaces", {})[title] = {"config": child.name, "slug": slug}
        atomic_json(registry, root)
        cleanup.pop_all()
        if remote is not None:
            try:
                checkpoint.unlink(missing_ok=True)
            except OSError:
                # Registration is committed. An obsolete checkpoint cannot authorize a duplicate.
                pass
    return {"title": title, "slug": slug, "project": str(checkout), "config": str(child),
            "state_dir": str(state), "database": str(database), "href": mount + "/snippets"}
