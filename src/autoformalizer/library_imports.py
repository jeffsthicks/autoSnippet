"""Local collections, Lake dependencies, and declaration reuse preferences."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .locking import worker_lock
from .files import atomic_json, external_state, sqlite_uri
from .lake_project import archived_module_paths, configured_modules


COLLECTIONS = (
    ("local:snippets", "Snippets", "snippet"),
    ("local:black-boxes", "Black boxes", "black_box"),
)


def local_collections_enabled(config):
    return (config.get("library") or {}).get("local_collections") is not False


def preference_file(config):
    return external_state(config["state_dir"]) / "library-import-priorities.local.json"


def saved_preferences(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def preference(config):
    return saved_preferences(preference_file(config)).get(config["library"]["name"], [])


def save_preference(config, available, order):
    ids = {row["id"] for row in available}
    if (not isinstance(order, list) or any(not isinstance(key, str) for key in order)
            or len(order) != len(ids) or set(order) != ids):
        raise ValueError("Reorder each listed library once. Refresh if the available libraries changed.")
    path = preference_file(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with worker_lock(path.with_suffix(".lock"), wait=True):
        preferences = saved_preferences(path)
        preferences[config["library"]["name"]] = order
        atomic_json(path, preferences)


def source_key(url):
    return url.rstrip("/").removesuffix(".git") if url else None


def inventory(config, manifest, order, *, upstream=False):
    from .library import git

    packages = {entry["name"]: entry for entry in manifest.get("packages", [])}
    references = {}
    reference_only = []
    for key, path in config.get("reference_libraries", {}).items():
        root = Path(path)
        try:
            url = (git(root, "remote", "get-url", "origin").decode().strip()
                   if (root / ".git").exists() else None)
        except ValueError:
            url = None
        source = source_key(url)
        matches = [name for name, package in packages.items()
                   if key == name or (source and source == source_key(package.get("url")))]
        if len(matches) == 1 and matches[0] not in references:
            references[matches[0]] = key
            continue
        toolchain = root / "lean-toolchain"
        row = {"id": "reference:" + key, "name": key, "status": "reference", "updatable": bool(url),
               "toolchain": toolchain.read_text(encoding="utf-8").strip() if toolchain.is_file() else None}
        if upstream and url:
            row["upstream"] = {"url": url}
        reference_only.append(row)

    collections = COLLECTIONS if local_collections_enabled(config) else ()
    ranked = [{"id": key, "name": name, "status": "local", "kind": kind}
              for key, name, kind in collections] + reference_only
    inherited = []
    for name, package in packages.items():
        key = references.get(name)
        row = {"id": "reference:" + key if key else "lake:" + name, "name": name,
               "status": "transitive" if package.get("inherited") else "direct",
               "revision": package.get("rev"), "updatable": package.get("type") == "git" and bool(package.get("url"))}
        if upstream and row["updatable"]:
            row["upstream"] = {"url": package["url"], "name": name, "subDir": package.get("subDir")}
        (inherited if row["status"] == "transitive" and not key else ranked).append(row)
    positions = {key: i for i, key in enumerate(order)}
    ranked.sort(key=lambda row: (positions.get(row["id"], len(positions)), row["name"].casefold() != "mathlib",
                                 row["status"] != "local", row["status"] == "reference",
                                 "" if row["status"] == "local" else row["name"].casefold()))
    inherited.sort(key=lambda row: row["name"].casefold())
    return {"libraries": ranked, "transitive": inherited}


def published_inputs(config):
    from .library import blob, git, published_revision

    spec = config["library"]
    revision = published_revision(config["database"], spec)
    project = spec["project"]
    manifest = "lake-manifest.json"
    value = (json.loads(blob(project, revision, manifest))
             if git(project, "ls-tree", revision, "--", manifest) else {})
    return revision, value


def published(config):
    revision, manifest = published_inputs(config)
    return {"revision": revision, **inventory(config, manifest, preference(config))}


def write_reuse_catalog(config, destination, files):
    """Freeze provenance leads for local declarations from active catalog records."""
    path = Path(config["database"]).resolve()
    entries = []
    if local_collections_enabled(config) and path.is_file():
        project = config["library"].get("project")
        local = configured_modules(config, project, files) if project else None
        if local is None:
            local = archived_module_paths(files)
        with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_links'").fetchone():
                entries = [dict(row) for row in db.execute(
                    """SELECT DISTINCT l.module, l.declaration, a.revision,
                              coalesce(json_extract(s.value, '$.kind'), 'snippet') AS kind
                       FROM annotation_links l JOIN article_annotations a ON a.id=l.annotation
                       JOIN json_each(a.document, '$.article.sources') s ON json_extract(s.value, '$.id')=l.source_id
                       WHERE a.library=? AND coalesce(json_extract(s.value, '$.kind'), 'snippet') IN ('snippet', 'black_box')
                         AND NOT EXISTS (SELECT 1 FROM annotation_successors x WHERE x.previous=a.id)
                       ORDER BY l.module, l.declaration, kind, a.revision""",
                    (config["library"]["name"],),
                ) if row["module"] in local]
    atomic_json(destination, entries)


def reuse_guidance(config, project, order, reuse_catalog):
    manifest = project / "lake-manifest.json"
    value = json.loads(manifest.read_bytes()) if manifest.is_file() else {}
    rows = inventory(config, value, order)["libraries"]
    sources = [row["name"] for row in rows if row["status"] != "reference"]
    guidance = (
        "\nWhen selecting between equally suitable declarations, prefer the earlier source in this order: "
        + json.dumps(sources) + ". "
    )
    if local_collections_enabled(config):
        guidance += (
            "Snippets (kind `snippet`) are shared Lean declarations linked to article passages. "
            "Black boxes (kind `black_box`) are shared Lean declarations with explicit checked proof-only contracts. "
            "Consult " + str(reuse_catalog) + " for recorded local provenance by module and declaration. "
            "Each record comes from its stated revision. Confirm that the candidate and its mathematical "
            "meaning still apply in this checkout. If both collections apply, use the higher-ranked one. "
        )
    return guidance + (
        "Check the definitions, types, and hypotheses for this use. "
        "Keep required declarations and existing correspondences unless the requested change calls for replacing them. "
        "Use the pinned Lake dependencies for ordinary reuse. A registered reference checkout "
        "requires a compatible Lake dependency before it can supply imports.\n"
    )
