"""Git operations on the editable workspace's registered project checkout."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit, urlunsplit

from . import library
from .files import GIT_COMMAND, digest


DIFF_LIMIT = 256 * 1024
DIFF_ARGS = ("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color",
             "--no-renames", "--ita-invisible-in-index", "--ignore-submodules=none", "--submodule=short")
IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge")


def project_root(spec):
    library.require_writable(spec)
    project = Path(spec["project"]).expanduser().resolve()
    root = library.git(project, "rev-parse", "--show-toplevel").decode().rstrip("\n")
    if Path(root).resolve() != project:
        raise ValueError("The configured project must be the root of its Git checkout")
    return project


def checkout(project):
    ref = library.git(project, "rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
    revision = library.git(project, "rev-parse", "--verify", "HEAD").decode().strip()
    return ref, revision, digest([str(project), ref, revision])


def changes(project):
    raw = library.git(project, "--no-optional-locks", "status", "--porcelain=v1", "-z",
                      "--untracked-files=all", "--no-renames", "--ignore-submodules=none")
    return {entry[3:].hex(): (entry[:2].decode(), entry[3:]) for entry in raw.split(b"\0") if entry}


def staged(project, revision):
    return library.git(project, *DIFF_ARGS, "--raw", "--no-abbrev", "-z", revision, "--")


def snapshot(checkout_key, staged_files):
    return hashlib.sha256(checkout_key.encode() + staged_files).hexdigest() if staged_files else None


def edit_problem(project, ref, files):
    if not ref.startswith("refs/heads/"):
        return "Check out a branch to commit or push."
    paths = library.git(project, "rev-parse", "--path-format=absolute",
                        *[arg for name in IN_PROGRESS for arg in ("--git-path", name)])
    if any(Path(os.fsdecode(path)).exists() for path in paths.splitlines()):
        return "Finish the Git operation in the checkout before staging or committing here."
    if any(code in ("DD", "AU", "UD", "UA", "DU", "AA", "UU") for code, _ in files.values()):
        return "Resolve the Git conflicts in the checkout first."
    return ""


def display_url(url):
    parsed = urlsplit(url)
    if parsed.scheme and parsed.netloc:
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    return url


def remotes(project, ref, checkout_key):
    if not ref.startswith("refs/heads/"):
        return {}
    return {
        name: (urls, digest([checkout_key, name, urls]))
        for name in library.git(project, "remote").decode().splitlines()
        if (urls := library.git(project, "remote", "get-url", "--push", "--all", "--", name).decode().splitlines())
    }


def command(project, args, *, data=None, output=None, timeout=30, urls=()):
    try:
        result = subprocess.run(
            [*GIT_COMMAND, "-C", str(project), *args], input=data, stdin=subprocess.DEVNULL if data is None else None,
            stdout=output if output is not None else subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("Git timed out. Refresh the status before retrying.") from error
    if result.returncode:
        detail = (result.stderr or result.stdout or b"Git command failed").decode(errors="replace").strip()
        for url in urls:
            detail = detail.replace(url, display_url(url))
        raise ValueError(detail[-4000:])


def status(spec, database):
    project = project_root(spec)
    ref, revision, checkout_key = checkout(project)
    files = changes(project)
    staged_files = staged(project, revision)
    preview = b""
    if staged_files:
        with tempfile.TemporaryFile() as output:
            command(project, (*DIFF_ARGS, "--patch", revision, "--"), output=output)
            output.seek(0)
            preview = output.read(DIFF_LIMIT + 1)
    raw_log = library.git(project, "log", "-z", "-8", "--format=%H%x00%s", revision)
    log = raw_log.decode(errors="replace").split("\0")
    destinations = remotes(project, ref, checkout_key)
    problem = edit_problem(project, ref, files)
    if checkout(project)[2] != checkout_key or staged(project, revision) != staged_files:
        raise ValueError("Git status changed while loading. Refresh to review the current changes.")
    return {
        "branch": ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None,
        "revision": revision, "project": str(project), "checkout": checkout_key, "edit_problem": problem,
        "published": library.recorded_library_revision(database, spec["name"]),
        "changes": [{"id": identity, "path": path.decode(errors="backslashreplace"), "status": code}
                    for identity, (code, path) in files.items()],
        "snapshot": snapshot(checkout_key, staged_files),
        "diff": preview[:DIFF_LIMIT].decode(errors="replace"), "diff_truncated": len(preview) > DIFF_LIMIT,
        "history": [{"revision": commit, "subject": subject} for commit, subject in zip(log[::2], log[1::2])],
        "remotes": [{"name": name, "urls": [display_url(url) for url in urls], "destination": key}
                    for name, (urls, key) in destinations.items()],
    }


def apply(spec, fields):
    action = fields.get("action")
    required = {"stage": {"paths"}, "unstage": {"paths"}, "commit": {"snapshot", "message"},
                "push": {"remote", "destination"}}
    if not isinstance(action, str) or action not in required or set(fields) != required[action] | {"action", "checkout"}:
        raise ValueError("Choose a Git action and supply its fields")
    project = project_root(spec)
    with library.workspace_lock(project):
        ref, revision, checkout_key = checkout(project)
        if fields["checkout"] != checkout_key:
            raise ValueError("The branch or commit changed. Refresh Git status.")
        if action == "push":
            name = fields["remote"]
            destinations = remotes(project, ref, checkout_key)
            if not isinstance(name, str) or name not in destinations or fields["destination"] != destinations[name][1]:
                raise ValueError("The push destination changed. Refresh Git status.")
            command(project, ("-c", f"remote.{name}.mirror=false", "push", "--no-follow-tags",
                              "--recurse-submodules=no", "--", name, f"{revision}:{ref}"),
                    timeout=60, urls=destinations[name][0])
            return {"revision": revision}
        files = changes(project)
        if problem := edit_problem(project, ref, files):
            raise ValueError(problem)
        if action == "commit":
            message = fields["message"]
            if not isinstance(message, str) or not message.strip() or len(message) > 4000 or "\0" in message:
                raise ValueError("Enter a commit message of up to 4000 characters")
            reviewed = snapshot(checkout_key, staged(project, revision))
            if not reviewed or fields["snapshot"] != reviewed:
                raise ValueError("The staged changes changed. Refresh and review the diff before committing.")
            command(project, ("commit", "-m", message.strip()))
            return {"revision": checkout(project)[1]}
        paths = fields["paths"]
        if (not isinstance(paths, list) or not paths
                or any(not isinstance(key, str) or key not in files for key in paths)):
            raise ValueError("Select files from the current Git status")
        data = b"\0".join(files[key][1] for key in paths) + b"\0"
        args = ("add", "-A") if action == "stage" else ("restore", "--staged", f"--source={revision}")
        command(project, ("--literal-pathspecs", *args, "--pathspec-from-file=-", "--pathspec-file-nul"), data=data)
        return {"revision": revision}
