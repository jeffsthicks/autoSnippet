"""Durable library contributions, verified on one shared Lake cache."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import tomllib
import uuid

from . import agents, catalog, library, library_imports, library_index, revisions, verify
from .article_review import match_article
from .files import is_link, link_directory, unlink_directory, atomic_json, external_state, project_files, read_atomic_json, run_lock, sqlite_uri
from .lake_project import archived_module_paths, configured_modules, layout
from .process import log_tail
from .reader_context import article as render_article
from .tex_preamble import presentation


def load(path):
    return read_atomic_json(path)


def directory(config, identity):
    if not re.fullmatch(r"[0-9a-f]{32}", identity):
        raise ValueError("Unknown contribution")
    path = external_state(config["state_dir"]) / "contributions" / identity
    if not (path / "request.json").is_file():
        raise ValueError("Unknown contribution")
    return path


def status(path, stage, **fields):
    previous = load(path / "status.json") if (path / "status.json").exists() else {}
    if stage not in ("error", "interrupted"):
        previous.pop("detail", None)
    state = {**previous, **fields, "id": path.name, "status": stage}
    atomic_json(path / "status.json", state)
    return state


def activity(path):
    state = load(path / "status.json")
    state.pop("feedback", None)
    article = load(path / "request.json")["article"]
    state["title"] = article.get("title") or article["id"]
    if article.get("repository"):
        state["repository"] = article["repository"]
    if state["status"] in ("matching", "blocked", "revise"):
        verdicts, by_key = {}, {}
        for report in (path / "assessments").glob("*.json"):
            assessment = load(report)
            if assessment["round"] == state["round"]:
                verdicts[assessment["article"]["id"]] = assessment["correspondence"]["verdict"]
                by_key[report.stem] = assessment["correspondence"]["verdict"]
        scope_file = path / "scope.json"
        if scope_file.is_file():
            scope = preview_scope(load(scope_file))
            deferred = (state["status"] in ("blocked", "revise") and scope
                        and by_key.get(scope[0]["key"]) in ("blocked", "revise"))
            state["reviews"] = [
                {**item, "verdict": by_key.get(item["key"], "deferred" if deferred else "pending")}
                for item in scope
            ]
        else:
            state["reviews"] = [
                {"article": name, "verdict": verdicts.get(name, "pending")}
                for name in state.get("affected", [])
            ]
    try:
        with run_lock(path, preview=True):
            return {**state, "running": False}
    except ValueError:
        return {**state, "running": True}


def docs(config):
    return library.current_annotations(config["database"], config["library"]["name"])


def request(
    config,
    *,
    manifest=None,
    selection=None,
    repository=None,
    annotation=None,
    declaration=None,
    module=None,
    source_id=None,
    match_index=None,
    feedback="",
    revision=None,
    targets=(),
    preview=False,
):
    from .library_updates import active_lake

    library.require_writable(config.get("library"))
    name, project, repositories = library.settings(config)
    if repository is not None and not manifest:
        raise ValueError("Choose an article repository when submitting a manifest")
    base = library.published_revision(config["database"], config["library"])
    if revision and revision != base and not annotation:
        raise ValueError(
            "The selected library revision has moved. Open its current version before requesting changes."
        )
    current = docs(config)
    if match_index is not None and (not annotation or type(match_index) is not int or match_index < 0):
        raise ValueError("Choose a correspondence in the displayed annotation")
    if annotation:
        if annotation not in current:
            raise ValueError("Select a current annotation for revision")
        doc = current[annotation]
        article = doc["article"]
        if source_id and source_id not in {s["id"] for s in article["sources"]}:
            raise ValueError("Unknown source in this annotation")
        if declaration and not any(
            m["declaration"] == declaration
            and m["module"] == module
            and (not source_id or m["source_id"] == source_id)
            for m in doc["correspondence"]["matches"]
        ):
            raise ValueError("Unknown correspondence")
        if not feedback.strip():
            latest = {
                (r["source_id"], r["module"], r["declaration"], r.get("match_index")): r
                for r in doc["pair_reviews"]
            }
            notes = [
                r["note"]
                for r in latest.values()
                if r["decision"] == "request_changes"
                and (not source_id or r["source_id"] == source_id)
                and (not declaration or r["declaration"] == declaration)
            ]
            if doc["human_review"] == "request_changes" and doc["human_reviews"]:
                notes.append(doc["human_reviews"][-1]["note"])
            feedback = "\n".join(notes)
        if match_index is not None:
            matches = doc["correspondence"]["matches"]
            if match_index >= len(matches) or (
                matches[match_index]["source_id"],
                matches[match_index]["module"],
                matches[match_index]["declaration"],
            ) != (source_id, module, declaration):
                raise ValueError("The selected passage does not match the declaration")
            if feedback.strip():
                feedback += "\nSelected correspondence: " + json.dumps(
                    matches[match_index], ensure_ascii=False
                )
        elif feedback.strip() and source_id:
            feedback += "\nSelected passage: " + source_id
            if declaration:
                feedback += "\nSelected declaration: " + module + " / " + declaration
    elif manifest:
        key, repo = library.select_repository(repositories, repository)
        article = library.read_article(repo, manifest, selection, repository_key=key)
        annotation = library.annotation_predecessor(((i, d["article"]) for i, d in current.items()), article, repositories)
    elif declaration and module and feedback.strip():
        node = library_index.browse(
            config["state_dir"],
            config["database"],
            config["library"],
            revision=base,
            module=module,
            declaration=declaration,
        )
        if node.get("external"):
            raise ValueError("Select a declaration owned by this library")
        article = {
            "id": "revision:" + declaration,
            "revision": base,
            "sources": [{"id": declaration, "kind": "black_box", "text": feedback}],
        }
    else:
        raise ValueError("Choose an article or a declaration and describe the revision")
    if not manifest and not feedback.strip():
        raise ValueError("Describe the requested change")
    req = {
        "library": name,
        "base": base,
        "article": article,
        "previous": annotation,
        "module": module,
        "declaration": declaration,
        "source_id": source_id,
        "feedback": feedback,
        "targets": list(targets),
        "contract": bool(not annotation and not manifest),
    }
    files = project_files(project)
    plan = scope_plan(active_lake(config, project), project, req, current, files)
    scope = revisions.affected(plan, files, files)
    req["preview"] = [current[i]["article"]["id"] for i in scope if i in current]
    if preview:
        reached = revisions.affected_files(plan, files, files)
        modules = sorted(p for p in (files if reached is None else reached) if p.endswith(".lean"))
        passages = [
            {
                "annotation": i,
                "article": current[i]["article"]["id"],
                "sources": list(
                    dict.fromkeys(m["source_id"] for m in current[i]["correspondence"]["matches"])
                ),
            }
            for i in scope
            if i in current
        ]
        return {
            "revision": base,
            "article": article["id"],
            "affected_articles": req["preview"],
            "modules": modules,
            "passages": passages,
        }
    path = external_state(config["state_dir"]) / "contributions" / uuid.uuid4().hex
    req["import_priority"] = library_imports.preference(config)
    path.mkdir(parents=True)
    atomic_json(path / "request.json", req)
    atomic_json(path / "config.local.json", config)
    return status(
        path, "queued", article=article["id"], base=base, round=0, feedback=feedback, affected=req["preview"]
    )


def scope_plan(config, project, req, current, files):
    owned = configured_modules(config, project, files)
    paths = archived_module_paths(files) if owned is None else {name: (path,) for name, path in owned.items()}
    records = {}
    for key, doc in current.items():
        modules = {m["module"] for m in doc["correspondence"]["matches"]}
        records[key] = {"modules": {f: m for m in modules for f in paths.get(m, [])}}
    primary = req["previous"] or "requested"
    records.setdefault(primary, {"modules": {}})
    if req["module"]:
        records[primary]["modules"].update({f: req["module"] for f in paths.get(req["module"], [])})
    importers = revisions.importers(config, project, files, modules=owned) if owned is not None else None
    return {"primary": primary, "records": records, "importers": importers}


def added_libraries(project, draft, baseline, files):
    """Recognize an addition of default-layout libraries and their sources."""
    lakefile = "lakefile.toml"
    if lakefile not in baseline or lakefile not in files or baseline[lakefile] == files[lakefile]:
        return {}
    if any(
        files.get(path) != checksum
        for path, checksum in baseline.items()
        if path != lakefile and (not path.endswith(".lean") or Path(path).name == "lakefile.lean" or path not in files)
    ):
        return {}
    try:
        before, after = (tomllib.loads((root / lakefile).read_text(encoding="utf-8")) for root in (project, draft))
    except (OSError, ValueError):
        return {}
    old_libs, new_libs = (spec.pop("lean_lib", []) for spec in (before, after))
    old_targets, new_targets = (spec.pop("defaultTargets", None) for spec in (before, after))
    if before != after or not isinstance(old_libs, list) or not isinstance(new_libs, list):
        return {}
    if old_libs != new_libs[:len(old_libs)]:
        return {}
    names = []
    for lib in new_libs[len(old_libs):]:
        if not isinstance(lib, dict) or set(lib) != {"name"}:
            return {}
        name = lib["name"]
        if not isinstance(name, str) or not re.fullmatch("[A-Za-z][A-Za-z0-9_]*", name):
            return {}
        names.append(name)
    if (not names or len(set(names)) != len(names)
            or any(not isinstance(lib, dict) or lib.get("name") in names for lib in old_libs)):
        return {}
    if old_targets != new_targets:
        if not isinstance(old_targets, list) or not isinstance(new_targets, list):
            return {}
        if old_targets != new_targets[:len(old_targets)]:
            return {}
        suffix = new_targets[len(old_targets):]
        if any(name not in names or name in old_targets for name in suffix) or len(set(suffix)) != len(suffix):
            return {}
    root = Path(before.get("srcDir", "."))
    if root.is_absolute() or ".." in root.parts:
        return {}
    modules = {}
    for file in files.keys() - baseline.keys():
        path = Path(file)
        if path.suffix != ".lean" or not path.is_relative_to(root):
            return {}
        parts = path.relative_to(root).with_suffix("").parts
        if parts[0] not in names or not all(verify.lean_name(part) and "." not in part for part in parts):
            return {}
        modules[".".join(parts)] = file
    if any(name not in modules for name in names):
        return {}
    return modules


def library_addition_preserves_imports(config, project, draft, baseline, files, current):
    """Check that registering new libraries cannot change existing module resolution."""
    modules = added_libraries(project, draft, baseline, files)
    if not modules:
        return False
    existing = configured_modules(config, project, baseline)
    if existing is None or modules.keys() & existing.keys() or any(
        match["module"] in modules
        for doc in current.values()
        for match in doc["correspondence"]["matches"]
    ):
        return False
    graph = revisions.importers(config, draft, files)
    return graph is not None and all(
        not any(caller in baseline for caller in graph.get(path, ())) for path in modules.values()
    )


def changed_inputs(files, expected):
    changed = [f for f in files.keys() | expected.keys() if files.get(f) != expected.get(f)]
    if any(
        not (f.endswith(".lean") or f in ("lakefile.toml", "lake-manifest.json", "lean-toolchain"))
        or f.startswith("Source/")
        for f in changed
    ):
        raise ValueError(
            "Candidate changes must be Lean code or Lake build inputs. Original article files are immutable."
        )
    return changed


def previous_review_guidance(path, rounddir, key, article, files, published, base, baseline, project):
    """Give the reviewer evidence from the last review of this exact article edition."""
    assessment = path / "assessments" / (key + ".json")
    prior = load(assessment) if assessment.is_file() else None
    if prior and prior["article"] == article:
        number = prior["round"]
        receipt = path / f"round-{number:04d}" / "build.json"
        before = load(receipt).get("files") if receipt.is_file() else None
        context = {"previous_round": number, "assessment": prior["correspondence"]}
    elif published and published["article"] == article:
        revision = published["library"]["revision"]
        context = {"published_revision": revision, "assessment": published["correspondence"]}
        before = baseline
        if revision != base:
            # Separate committed changes from draft edits, including reversions in the draft.
            context["draft_base"] = base
            try:
                names = library.git(project, "diff", "--name-only", "--no-renames", "-z", revision, base, "--")
                context["files_changed_before_draft"] = sorted(name for name in names.decode().split("\0") if name)
            except ValueError:
                # Imported annotations may refer to unavailable Git objects.
                context["files_changed_before_draft"] = None
    else:
        return ""
    context["draft_file_changes"] = None if before is None else {
        "added": sorted(files.keys() - before.keys()),
        "removed": sorted(before.keys() - files.keys()),
        "modified": sorted(name for name in before.keys() & files.keys() if before[name] != files[name]),
    }
    snapshot = rounddir / key / "previous-review.json"
    atomic_json(snapshot, context)
    return (
        f"\nRead the previous independent assessment and file changes at {snapshot}. "
        "Focus on its open findings and inspect how edits affect earlier mappings and their dependencies. "
        "A null change list means the comparison is unavailable. Check the current evidence wherever "
        "impact is uncertain. Return your own complete correspondence for the current candidate."
    )


def commit_candidate(project, expected):
    files = project_files(project)
    changed = changed_inputs(files, expected)
    if changed:
        # A resumed candidate can already have committed some or all removals.
        deleted = set(library.git(project, "ls-files", "--deleted", "-z").decode().split("\0"))
        to_stage = [path for path in changed if path in files or path in deleted]
        if to_stage:
            library.git(project, "-c", "core.autocrlf=false", "--literal-pathspecs", "add", "-A", "--", *to_stage)
    if library.git(project, "diff", "--cached", "--name-only"):
        library.git(
            project,
            "-c",
            "user.name=Autoformalizer",
            "-c",
            "user.email=autoformalizer@localhost",
            "commit",
            "-m",
            "Update the checked mathematical library",
        )
    return library.clean_revision(project)


def finish(config, path, project, req, journal):
    base, candidate = req["base"], journal["revision"]
    repositories = library.article_repositories(config["library"])

    def destinations(db, result):
        return library.archive_targets(db, repositories, {
            *result["annotations"],
            *result.get("superseded", ()),
            *(i["previous"] for i in journal["documents"] if i["previous"]),
        })

    def export(result):
        with catalog.database(config["database"]) as export_db:
            for identity, repo in destinations(export_db, result).items():
                library.archive_catalog_entry(export_db, repo, identity)
        return status(path, "published", feedback="", needs_author=False,
                      revision=result["revision"], annotations=result["annotations"])

    with catalog.database(config["database"]) as db:
        library.ensure_schema(db)
        db.execute("CREATE TABLE IF NOT EXISTS publications(id TEXT PRIMARY KEY, result TEXT NOT NULL)")
        prior = db.execute("SELECT result FROM publications WHERE id=?", (path.name,)).fetchone()
        if prior:
            db.commit()
            return export(json.loads(prior[0]))
        head = library.clean_revision(project)
        if (
            head not in (base, candidate)
            or library.published_revision(config["database"], config["library"]) != base
        ):
            raise ValueError("The published baseline advanced. Recheck this contribution.")
        draft = Path(journal.get("draft", path / "checkout"))
        library.check_committed_files(draft, candidate, checked_files(path, journal))
        ids = []
        superseded = set()
        reserved = {item["previous"] for item in journal["documents"]}
        for item in journal["documents"]:
            identity, replaced = library.insert_successor(db, item["document"], path, item["previous"], reserved=reserved)
            ids.append(identity)
            superseded.update(replaced)
        result = {"revision": candidate, "annotations": ids, "superseded": sorted(superseded)}
        destinations(db, result)
        if head != candidate:
            # Only a fast-forward of the exact checked baseline is allowed.
            library.git(project, "merge", "--ff-only", "--no-edit", candidate)
        db.execute("INSERT OR REPLACE INTO library_heads VALUES(?,?)", (req["library"], candidate))
        db.execute("INSERT INTO publications VALUES(?,?)", (path.name, json.dumps(result)))
    return export(result)


def recorded_publication(database, identity):
    path = Path(database).resolve()
    if not path.is_file():
        return False
    with closing(sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)) as db:
        return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='publications'").fetchone()
                    and db.execute("SELECT 1 FROM publications WHERE id=?", (identity,)).fetchone())


def run(config, identity, agent=agents.run_agent, *, clarification="", publication_only=False):
    library.require_writable(config.get("library"))
    path = directory(config, identity)
    with run_lock(path):
        live_spec = config.get("library")
        config = load(path / "config.local.json")
        saved = config["library"]
        library.require_writable(saved)
        if (live_spec and live_spec["name"] == saved["name"]
                and Path(live_spec["project"]).expanduser().resolve() == Path(saved["project"]).expanduser().resolve()):
            config["library"] = {**saved, "articles": live_spec["articles"]}
        name, project, _ = library.settings(config)
        try:
            with library.workspace_lock(project, wait=True):
                from .library_updates import active_lake

                config = active_lake(config, project)
                req = load(path / "request.json")
                if clarification.strip():
                    if load(path / "status.json")["status"] not in (
                        "blocked",
                        "revise",
                        "error",
                        "interrupted",
                    ):
                        raise ValueError("Clarification applies to an open revision")
                    req["clarifications"] = [*req.get("clarifications", []), clarification.strip()]
                    atomic_json(path / "request.json", req)
                published = library.published_revision(config["database"], config["library"])
                if (not publication_only and req["base"] != published and (path / "checkout").exists()
                        and not recorded_publication(config["database"], identity)):
                    for filename in ("publication.json", "checked.json"):
                        saved = path / filename
                        if saved.exists():
                            saved.rename(path / (req["base"] + "-" + filename))
                if (path / "publication.json").exists():
                    result = finish(config, path, project, req, load(path / "publication.json"))
                elif publication_only:
                    raise ValueError("No indexed contribution is awaiting publication")
                elif (path / "checked.json").exists() and library.clean_revision(project) == req["base"]:
                    result = publish_checked(config, path, project, req, load(path / "checked.json"))
                else:
                    result = work(config, path, project, req, agent, clarified=bool(clarification.strip()))
                if result["status"] == "published":
                    draft = path / "checkout"
                    if draft.is_dir() and library.clean_revision(draft) == result["revision"]:
                        cache = draft / ".lake"
                        if is_link(cache) and cache.resolve() == (project / ".lake").resolve():
                            unlink_directory(cache)
                            library.git(project, "worktree", "remove", str(draft))
                return result
        except (Exception, KeyboardInterrupt) as error:
            status(
                path, "interrupted" if isinstance(error, KeyboardInterrupt) else "error", detail=str(error)
            )
            raise


def prepare_draft(path, project, base, previous_base):
    """Create or rebase the contribution checkout while retaining its draft."""
    draft = path / "checkout"
    if draft.exists() and previous_base != base:
        # Preserve unfinished work and replay its edits on the advanced base.
        old = load(path / "baseline.json")
        commit_candidate(draft, old)
        try:
            library.git(
                draft,
                "-c",
                "user.name=Autoformalizer",
                "-c",
                "user.email=autoformalizer@localhost",
                "-c",
                "core.autocrlf=false",
                "rebase",
                "--onto",
                base,
                previous_base,
            )
        except ValueError as error:
            gitdir = Path(library.git(draft, "rev-parse", "--absolute-git-dir").decode().strip())
            if (gitdir / "rebase-merge").exists() or (gitdir / "rebase-apply").exists():
                library.git(draft, "-c", "core.autocrlf=false", "rebase", "--abort")
            raise ValueError(
                "The candidate conflicts with the advanced library. Its original draft is retained. "
                + str(error)
            ) from error
    if not draft.exists():
        library.git(project, "-c", "core.autocrlf=false", "worktree", "add", "--detach", str(draft), base)
    cache = project / ".lake"
    cache.mkdir(exist_ok=True)
    if not (draft / ".lake").exists():
        link_directory(draft / ".lake", cache)
    if (draft / ".lake").resolve() != cache.resolve():
        raise ValueError("Unexpected cache in the candidate checkout")
    return draft


def work(config, path, project, req, agent, *, clarified=False):
    base = library.clean_revision(project)
    with catalog.database(config["database"]) as db:
        library.ensure_schema(db)
        db.execute("INSERT OR IGNORE INTO library_heads VALUES(?,?)", (req["library"], base))
    if library.published_revision(config["database"], config["library"]) != base:
        raise ValueError(
            "The library checkout and published head differ. Recover the pending publication first."
        )
    draft = prepare_draft(path, project, base, req["base"])
    current = docs(config)
    if not req["contract"] and not req["previous"]:
        req["previous"] = library.annotation_predecessor(
            ((i, d["article"]) for i, d in current.items()), req["article"],
            library.article_repositories(config["library"]))
    while req["previous"] and req["previous"] not in current:
        old = library.annotations(config["database"], identity=req["previous"])
        successor = next((h["successor"] for h in old["history"] if h["previous"] == req["previous"]), None)
        if not successor:
            raise ValueError("The requested annotation is unavailable")
        next_doc = library.annotations(config["database"], identity=successor)
        if old["article"] != next_doc["article"]:
            raise ValueError(
                "The article edition changed. Select the passage in its latest edition to revise it."
            )
        req["previous"] = successor
    baseline = project_files(project)
    atomic_json(path / "baseline.json", baseline)
    req["base"] = base
    atomic_json(path / "request.json", req)
    plan = scope_plan(config, project, req, current, baseline)
    primary = plan["primary"]
    if not (path / "scope.json").exists():
        atomic_json(path / "scope.json", [{"article": req["article"], "previous": req["previous"]}])
    previous = load(path / "status.json")
    feedback = previous.get("feedback") or req["feedback"]
    clarification = "\n".join(req.get("clarifications", []))
    if clarification:
        feedback += "\nContributor clarification:\n" + clarification
    edit = bool(previous.get("needs_author")) or req["contract"]
    import_priority = req.get("import_priority", [])
    if previous["status"] == "error" and library.git(draft, "rev-parse", "HEAD").decode().strip() != base:
        edit = False
    recovering = previous["status"] in ("interrupted", "error")
    if not clarified and (recovering or edit and previous["status"] in ("blocked", "revise")):
        prior = path / f"round-{previous['round']:04d}"
        partial_path = path / "partial.json"
        if (prior / "build.json").is_file():
            prior_build = load(prior / "build.json")
            files = project_files(draft)
            if prior_build.get("passed") and prior_build.get("files") == files:
                saved = load(partial_path) if partial_path.is_file() else {}
                reviewed = saved.get("round") == previous["round"] and saved.get("article") == req["article"]
                verdict = saved.get("correspondence", {}).get("verdict") if reviewed else None
                if recovering and verdict in ("revise", "blocked"):
                    feedback = req["article"]["id"] + "\n" + json.dumps(saved["correspondence"], ensure_ascii=False)
                    if clarification:
                        feedback += "\nContributor clarification:\n" + clarification
                    if verdict == "blocked":
                        return status(path, "blocked", feedback=feedback, needs_author=True)
                    edit = True
                elif recovering:
                    edit = False
                elif (verdict == "match" and len(previous.get("affected", ())) > 1
                      and all(files.get(f) == checksum for f, checksum in baseline.items() if f != "lakefile.toml")
                      and library_addition_preserves_imports(config, project, draft, baseline, files, current)):
                    edit = False
    while True:
        nth = load(path / "status.json")["round"] + 1
        rounddir = path / f"round-{nth:04d}"
        rounddir.mkdir()
        status(path, "formalizing" if edit else "building", round=nth, base=base)
        reuse_catalog = rounddir / "reuse-catalog.json"
        library_imports.write_reuse_catalog(config, reuse_catalog, baseline)
        if edit:
            scopefile = path / "author-sources.json"
            atomic_json(scopefile, req["article"]["sources"])
            prompt = agents.prompt("author", sources=scopefile, feedback=feedback)
            if req["feedback"] and req["feedback"] != feedback:
                prompt += "\nOriginal revision request:\n" + req["feedback"]
            prompt += (
                "\nSearch and reuse the shared library. Work only on library Lean sources and Lake build inputs. Downstream source editions and feedback are in "
                + str(path / "scope.json")
            )
            prompt += library_imports.reuse_guidance(config, draft, import_priority, reuse_catalog)
            agent(config, draft, "author", rounddir / "author", prompt)
        candidate_files = project_files(draft)
        modules = set(req["targets"])
        changed = changed_inputs(candidate_files, baseline)
        owned = None
        try:
            if changed:
                # An uncited caller may live outside Lake's default targets.
                _, owned, _ = layout(config, draft, candidate_files, scratch=rounddir)
                modules.update(owned)
            built = verify.build(config, draft, rounddir, modules=modules)
        except ValueError as error:
            (rounddir / "build.log").write_text(str(error), encoding="utf-8", newline="")
            built = {"passed": False, "detail": str(error), "files": candidate_files}
            atomic_json(rounddir / "build.json", built)
        outcomes = []
        failures = []
        blocked = False
        if not built["passed"]:
            diagnostic = log_tail(rounddir / "build.log", 6000)
            failures.append(diagnostic)
            atomic_json(
                path / "partial.json",
                {
                    "article": req["article"],
                    "build": False,
                    "round": nth,
                    "correspondence": {
                        "verdict": "revise",
                        "summary": diagnostic,
                        "matches": [],
                        "unmatched": [],
                    },
                },
            )
        else:
            if built["files"] == baseline:
                keys = [primary]
            else:
                files_for_impact = built["files"]
                if library_addition_preserves_imports(config, project, draft, baseline, files_for_impact, current):
                    files_for_impact = {**files_for_impact, "lakefile.toml": baseline["lakefile.toml"]}
                keys = revisions.affected(plan, baseline, files_for_impact, config=config, project=draft)
            scope = [(i, req["article"] if i == primary else current[i]["article"]) for i in keys]
            atomic_json(path / "scope.json", [{"previous": i, "article": art} for i, art in scope])
            status(path, "matching", affected=[art["id"] for _, art in scope])
            import_guidance = library_imports.reuse_guidance(config, draft, import_priority, reuse_catalog)
            for i, article in scope:
                feedback_for_article = (
                    req["feedback"]
                    if i == primary
                    else "Recheck all affected downstream claims and their hypotheses."
                )
                if clarification:
                    feedback_for_article += "\nContributor clarification:\n" + clarification
                feedback_for_article += previous_review_guidance(
                    path, rounddir, i, article, built["files"], current.get(i), base, baseline, project
                )
                report, doc = match_article(
                    config,
                    draft,
                    rounddir / i,
                    article,
                    built,
                    rounddir / "build.json",
                    feedback_for_article,
                    agent,
                    import_guidance,
                    local=owned,
                )
                progress = {
                    "article": article,
                    "correspondence": report,
                    "build": built["passed"],
                    "round": nth,
                }
                atomic_json(path / "assessments" / (i + ".json"), progress)
                if not doc:
                    blocked |= report["verdict"] == "blocked"
                    failures.append(article["id"] + "\n" + json.dumps(report, ensure_ascii=False))
                else:
                    outcomes.append((i, doc))
                if i == primary:
                    atomic_json(path / "partial.json", progress)
                    if not doc:
                        # Downstream assessments are required on a publishable candidate.
                        break
        if failures:
            feedback = "\n".join(failures)
            status(path, "blocked" if blocked else "revise", feedback=feedback, needs_author=True)
            if blocked or (config.get("max_rounds") and nth >= config["max_rounds"]):
                return load(path / "status.json")
            edit = True
            continue
        library.pinned_dependencies(draft)
        if project_files(draft) != built["files"]:
            raise ValueError("Shared library changed after verification")
        revision = commit_candidate(draft, baseline)
        library.check_committed_files(draft, revision, built["files"])
        docs_to_publish = []
        for i, doc in outcomes:
            doc["library"] = {"name": req["library"], "revision": revision}
            if i == primary and req["contract"]:
                atomic_json(path / "contract-evidence.json", doc)
                continue
            prior = req["previous"] if i == primary else i
            if prior:
                doc["revision_of"] = prior
            pinned = library.external_evidence(
                {**config["library"], "project": draft, "lake": config["lake"]},
                revision,
                doc["correspondence"]["matches"],
                built["files"],
                local=owned,
            )
            if pinned:
                doc["dependency_sources"] = pinned
            docs_to_publish.append({"previous": prior, "document": doc})
        journal = {"revision": revision, "documents": docs_to_publish, "files": built["files"]}
        atomic_json(path / "checked.json", journal)
        return publish_checked(config, path, project, req, journal)


def publish_checked(config, path, project, req, journal):
    draft = path / "checkout"
    if library.clean_revision(draft) != journal["revision"]:
        raise ValueError("Candidate changed after its correspondence checks")
    files = checked_files(path, journal)
    library.check_committed_files(draft, journal["revision"], files)
    status(path, "indexing", needs_author=False)
    with tempfile.TemporaryDirectory(dir=path) as scratch:
        library_index.index_checkout(config, draft, req["library"], journal["revision"], Path(scratch))
    atomic_json(path / "publication.json", journal)
    return finish(config, path, project, req, journal)


def checked_files(path, journal):
    if "files" in journal:
        return journal["files"]
    # Contributions made before the journal carried the input hashes retained the round build.
    round_number = load(path / "status.json")["round"]
    return load(path / f"round-{round_number:04d}" / "build.json")["files"]


def recover_publication(config):
    """Resume an indexed publication or complete its exports from the catalog receipt."""
    spec = config["library"]
    result = None
    for journal in (Path(config["state_dir"]) / "contributions").glob("*/publication.json"):
        state = activity(journal.parent)
        if state["running"] or state["status"] == "published":
            continue
        req = load(journal.parent / "request.json")
        if req["library"] != spec["name"]:
            continue
        published = library.published_revision(config["database"], spec)
        checkout = library.git(spec["project"], "rev-parse", "HEAD").decode().strip()
        if (recorded_publication(config["database"], journal.parent.name)
                or published == req["base"] and checkout in (published, load(journal)["revision"])):
            result = run(config, journal.parent.name, publication_only=True)
    return result


def preview_scope(scope):
    return [{"key": item["previous"] or "requested", "article": item["article"]["id"],
             "repository": item["article"].get("repository")} for item in scope]


def partial(path, source_article=None):
    req = load(path / "request.json")
    record = load(path / "partial.json") if (path / "partial.json").exists() else {}
    scope = (
        load(path / "scope.json")
        if (path / "scope.json").is_file()
        else [{"article": req["article"], "previous": req["previous"]}]
    )
    entries = preview_scope(scope)
    selected = entries[0]["key"]
    if source_article:
        candidates = [index for index, entry in enumerate(entries) if entry["key"] == source_article]
        if not candidates:
            candidates = [index for index, entry in enumerate(entries) if entry["article"] == source_article]
        if len(candidates) != 1:
            raise ValueError("Unknown affected article")
        index = candidates[0]
        entry = scope[index]
        selected = entries[index]["key"]
        assessment = path / "assessments" / (selected + ".json")
        record = load(assessment) if assessment.is_file() else {"article": entry["article"]}
    article = record.get("article", req["article"])
    report = record.get(
        "correspondence",
        {
            "verdict": "pending",
            "summary": "Awaiting independent correspondence review.",
            "matches": [],
            "unmatched": [],
        },
    )
    state = load(path / "status.json")
    state.pop("feedback", None)
    return {
        "article": article,
        "rows": render_article(article["sources"], keep_containers=True),
        "presentation": presentation(article["sources"]),
        "scope": [s["article"]["id"] for s in scope],
        "scope_entries": entries,
        "selected": selected,
        "correspondence": report,
        "assessment_round": record.get("round"),
        "build_passed": record.get("build"),
        "status": state,
    }
