import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from urllib.parse import quote

from formalization_viewer.git_source import GIT_COMMAND
from formalization_viewer.schema import digest

from .locking import worker_lock


def run_lock(directory, *, preview=False):
    return worker_lock(directory / "run.lock", preview=preview)


def read_atomic_json(path):
    """Read a snapshot, allowing an in-progress Windows file replacement to finish."""
    deadline = time.monotonic() + 1
    while True:
        try:
            return json.loads(path.read_bytes())
        except PermissionError:
            # The Windows CRT can report EACCES without preserving GetLastError.
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    # Windows readers can briefly deny replacement while inspecting the previous state.
    deadline = time.monotonic() + 1
    while True:
        try:
            temporary.replace(path)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


IGNORED = {".git", ".lake", ".venv", "__pycache__", ".codex", ".claude"}


def is_project_file(path):
    return (not IGNORED.intersection(os.path.normcase(part) for part in path.parts)
            and not os.path.normcase(path.name).startswith(".env") and not os.path.normcase(path.name).endswith(".local.json"))


def is_link(path):
    """Include directory junctions on Windows, also on Python 3.11."""
    if os.name != "nt":
        return path.is_symlink()
    try:
        return path.lstat().st_reparse_tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)
    except FileNotFoundError:
        return False


def link_directory(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target.resolve()), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def unlink_directory(link):
    if os.name == "nt" and link.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
        link.rmdir()
    else:
        link.unlink()


def remove_tree(target):
    """Remove an owned tree, including read-only Git objects on Windows."""
    def retry_readonly(remove, path, exc_info):
        error = exc_info[1]
        if getattr(error, "winerror", None) != 5 or not os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            raise error
        os.chmod(path, stat.S_IWRITE)
        remove(path)
    shutil.rmtree(target, onerror=retry_readonly)


def project_files(root):
    """Freeze source/configuration, not compiled caches or agent configuration."""
    result = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if os.path.normcase(d) not in IGNORED)
        for name in dirs + names:
            path = Path(directory) / name
            if is_link(path):
                raise ValueError(f"Project source symlink requires an ordinary copy: {path}")
        for name in sorted(names):
            path = Path(directory) / name
            # Git worktrees store their administrative pointer in a file.
            if not is_project_file(Path(name)):
                continue
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def copy_project(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination or source in destination.parents:
        raise ValueError("The run must be outside the input Lean project")
    files = project_files(source)
    if not ({"lakefile.toml", "lakefile.lean"} & files.keys()) or "lean-toolchain" not in files:
        raise ValueError("Use an ordinary Lake project with a pinned lean-toolchain")
    destination.mkdir(parents=True)
    for name in files:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, target)
    if project_files(source) != files or project_files(destination) != files:
        raise ValueError("Input project changed while copying")
    return files


def tex_source_id(text, fallback):
    for line in text.splitlines():
        if not line.startswith("%"):
            break
        if label := re.fullmatch(r'%label:\s*"([^"]+)"\s*', line):
            return label[1]
    labels = set(re.findall(r"\\label\s*\{([^{}]+)\}", text))
    return next(iter(labels)) if len(labels) == 1 else fallback


def read_sources(paths):
    statements = []
    for path in paths:
        path = Path(path).resolve()
        raw = path.read_bytes()
        if path.suffix == ".json":
            entries = json.loads(raw)["statements"]
        else:
            text = raw.decode("utf-8")
            identity = tex_source_id(text, path.stem) if path.suffix == ".tex" else path.stem
            entries = [{"id": identity, "text": text}]
        for entry in entries:
            if not isinstance(entry.get("id"), str) or not entry["id"].strip():
                raise ValueError("Every source statement needs a stable nonempty id")
            if not isinstance(entry.get("text"), str) or not entry["text"].strip():
                raise ValueError("Every source statement needs its original text")
            statements.append({"id": entry["id"], "text": entry["text"], "origin": str(path)})
    if not statements or len({x["id"] for x in statements}) != len(statements):
        raise ValueError("Source ids must be unique and the request must be nonempty")
    return statements


def read_request(sources=(), obligations=()):
    """Article sources and proof-only contracts share verification, not presentation."""
    statements = read_sources(sources) if sources else []
    for path in obligations:
        path = Path(path).resolve()
        envelope = json.loads(path.read_bytes())
        entries = envelope.get("obligations") if isinstance(envelope, dict) else None
        if not isinstance(entries, list) or not entries:
            raise ValueError("An obligation file needs a nonempty obligations array")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {"id", "kind", "statement", "bridge"}:
                raise ValueError("Unknown obligation fields")
            if entry.get("kind") not in ("black_box", "bridge"):
                raise ValueError("Obligation kind must be black_box or bridge")
            if any(not isinstance(entry.get(k), str) or not entry[k].strip() for k in ("id", "statement")):
                raise ValueError("Every obligation needs a stable id and exact statement")
            item = {"id": entry["id"], "kind": entry["kind"], "text": entry["statement"], "origin": str(path)}
            if entry["kind"] == "bridge":
                bridge = entry.get("bridge")
                if not isinstance(bridge, dict) or set(bridge) != {"local", "external"}:
                    raise ValueError("A bridge needs local and external endpoints")
                from .verify import lean_name
                for side, keys in (("local", {"module", "declaration"}),
                                   ("external", {"library", "revision", "module", "declaration"})):
                    endpoint = bridge[side]
                    if side == "external" and isinstance(endpoint, dict) and "files_sha256" in endpoint:
                        if not isinstance(endpoint["files_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", endpoint["files_sha256"]):
                            raise ValueError("Bridge files_sha256 must be a lowercase SHA-256 digest")
                        keys = keys | {"files_sha256"}
                    if (not isinstance(endpoint, dict) or set(endpoint) != keys
                            or any(not isinstance(endpoint[k], str) or not endpoint[k].strip() for k in keys)
                            or any(not lean_name(endpoint[k]) for k in ("module", "declaration"))):
                        raise ValueError("Invalid bridge endpoint: " + side)
                item["bridge"] = bridge
            elif "bridge" in entry:
                raise ValueError("Only bridge obligations have bridge endpoints")
            statements.append(item)
    if not statements or len({s["id"] for s in statements}) != len(statements):
        raise ValueError("Request ids must be unique and the request must be nonempty")
    return statements


def read_settings(path):
    """Resolve local configuration paths from the file that declares them."""
    path = Path(path).expanduser().absolute()
    value = read_atomic_json(path)
    if not isinstance(value, dict):
        raise ValueError("Workspace configuration must be a JSON object")

    def absolute(name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Configured paths must be nonempty strings")
        return os.path.abspath(path.parent / Path(name).expanduser())

    for key in ("database", "state_dir"):
        if value.get(key):
            value[key] = absolute(value[key])
    for key in ("codex", "lake"):
        if isinstance(value.get(key), str) and ("/" in value[key] or os.sep in value[key]):
            value[key] = absolute(value[key])
    command = value.get("mcp_command")
    if isinstance(command, list) and command and isinstance(command[0], str) and ("/" in command[0] or os.sep in command[0]):
        command[0] = absolute(command[0])
    refs = value.get("reference_libraries")
    if isinstance(refs, dict):
        value["reference_libraries"] = {key: absolute(item) for key, item in refs.items()}
    spec = value.get("library")
    if isinstance(spec, dict):
        if spec.get("project"):
            spec["project"] = absolute(spec["project"])
        articles = spec.get("articles")
        if isinstance(articles, dict):
            spec["articles"] = {key: absolute(item) for key, item in articles.items()}
        elif isinstance(articles, str):
            spec["articles"] = absolute(articles)
    return value


def sqlite_uri(path):
    path = Path(path).absolute()
    if os.name == "nt" and path.as_posix().startswith("//"):
        # SQLite needs the native UNC or extended path in the filename, with an empty URI authority.
        return "file://" + quote(path.as_posix(), safe="/:")
    return path.as_uri()


def external_state(path):
    path = Path(path).expanduser().resolve()
    if any((p / ".git").exists() for p in (path, *path.parents)):
        raise ValueError("Runtime state and the catalog must be outside Git repositories")
    return path
