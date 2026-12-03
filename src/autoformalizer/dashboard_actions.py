"""Dashboard actions over retained evidence and shared-library workflows."""

import sqlite3
import subprocess
import threading

from formalization_viewer import articles as reader_articles
from formalization_viewer.articles import matched_passage

from . import app, catalog, contributions, library, library_imports, library_index, library_updates
from .files import read_settings
from .lean_preview import declaration_preview


def article_presentation(document, library_spec, *, retained=None):
    paper = document["article"]
    preamble_path = (library_spec or {}).get("article_preambles", {}).get(paper["id"])
    preamble = None
    missing_preamble = False
    if retained is not None:
        missing_preamble = retained["missing_preamble"]
        preamble = retained["preamble"]
    elif preamble_path and library_spec["name"] == document["library"]["name"]:
        try:
            preamble = library.blob(library_spec["project"], document["library"]["revision"], preamble_path).decode()
        except (OSError, ValueError):
            missing_preamble = True
    rows, formatting = reader_articles.article_presentation(library.article_checkout(library_spec, paper),
                                                            document, preamble=preamble)
    if missing_preamble:
        formatting["warnings"].append("The configured preamble is unavailable at this library revision.")
    return rows, formatting


class DashboardActions:
    def __init__(self, dashboard, library_spec, config_path):
        self.dashboard = dashboard
        self.state = dashboard.state
        self.database = dashboard.database
        self.spec = library_spec
        self.config_path = config_path
        self.reader = None

    def action_config(self, *, require_agents=True):
        config = app.configuration(self.config_path, require_agents=require_agents)
        config.update(state_dir=str(self.state), database=str(self.database), library=self.spec)
        return config

    def library_config(self):
        settings = read_settings(self.config_path) if self.config_path else {}
        return {"state_dir": self.state, "database": self.database, "library": self.spec,
                "reference_libraries": settings.get("reference_libraries", {})}

    def browse_library(self, query, *, explorer=False):
        fields = ("revision", "search", "module", "namespace", "declaration", "offset")
        args = {key: query[key][0] for key in fields if key in query}
        result = (self.reader.browse(args) if self.reader else
                  library_index.browse(self.state, self.database, self.spec, explorer=explorer, **args))
        if explorer and "node" in result:
            result["node"].pop("source", None)  # The full module is available on its library page.
        return result

    def index_status(self):
        return self.dashboard.index_job(("library", self.spec["name"]))

    def start_index(self, fields):
        if fields:
            raise ValueError("The index uses the configured library")
        config = self.action_config(require_agents=False)
        return self.dashboard.start_index_job(("library", self.spec["name"]), {}, lambda: library_index.prepare(config))

    def imports(self):
        return library_imports.published(self.library_config())

    def save_import_order(self, fields):
        if set(fields) != {"order"}:
            raise ValueError("Submit the library order")
        config = self.library_config()
        current = library_imports.published(config)
        library_imports.save_preference(config, current["libraries"], fields["order"])
        return library_imports.published(config)

    def updates(self):
        return {"updates": library_updates.history(self.library_config())}

    def update(self, identity):
        return library_updates.view(library_updates.directory(self.library_config(), identity))

    def start_update(self, fields):
        if set(fields) - {"action", "library", "ref", "id", "selection", "notes"}:
            raise ValueError("Unknown update field")
        action = fields.get("action")
        if not isinstance(action, str) or action not in library_updates.TRANSITIONS:
            raise ValueError("Choose a library update action")
        selection, notes = library_updates.validate_options(fields.get("selection", []), fields.get("notes", ""))
        config = self.action_config(require_agents=action in ("discover", "prepare"))
        identity = fields.get("id")
        if action == "check" and identity is None:
            state = library_updates.request(config, fields.get("library"), fields.get("ref") or "HEAD")
            identity = state["id"]
        else:
            state = library_updates.view(library_updates.directory(config, identity), full=False)
            if state["running"]:
                raise ValueError("This update already has an active action")
            if state["status"] not in library_updates.TRANSITIONS[action] | {action + "_running"}:
                raise ValueError("This action is unavailable at the current update stage")

        def work():
            try:
                library_updates.run(config, identity, action, selection=selection, notes=notes)
            except (ValueError, OSError, RuntimeError, KeyError, sqlite3.Error, subprocess.SubprocessError):
                pass  # The update retains its diagnostic for the dashboard.

        threading.Thread(target=work, daemon=True).start()
        return state

    def comments(self, fields, *, save=False):
        if not self.spec:
            raise ValueError("Choose a configured library")
        args = {key: fields.get(key) for key in ("revision", "module", "declaration")}
        if any(not isinstance(value, str) or not value.strip() for value in args.values()):
            raise ValueError("Choose a declaration, module and library revision")
        page = library_index.browse(self.state, self.database, self.spec, **args)
        node = page["node"]
        if (page["revision"], node["module"], node["name"]) != tuple(args.values()) or (
            page.get("external") and not (node["line"] or node["signature"] or node["citations"])
        ):
            raise ValueError("Unknown statement at this revision")
        target = (page["library"], page["revision"], node["module"], node["name"])
        if save:
            library.add_statement_comment(self.database, target, fields.get("author", ""),
                                          fields.get("body"), fields.get("request_id"))
        return {"comments": library.statement_comments(self.database, target),
                "can_revise": page["revision"] == page["current"] and not page.get("external") and not page.get("archived")}

    def contributions(self):
        files = (self.state / "contributions").glob("*/status.json")
        updated = sorted(((file.stat().st_mtime, file) for file in files), reverse=True)
        return [{**contributions.activity(file.parent), "updated_at": timestamp} for timestamp, file in updated]

    def contribution(self, identity, *, partial=False, source=None):
        directory = contributions.directory({"state_dir": self.state}, identity)
        if not partial:
            return contributions.activity(directory)
        result = contributions.partial(directory, source)
        result["presentation"]["bibliography"] = library.article_bibliography(self.spec, result["article"])
        return result

    def submit_contribution(self, fields, identity):
        if not self.spec:
            raise ValueError("Choose a configured library")
        config = self.action_config(require_agents=bool(identity) or fields.get("preview") is not True)
        clarification = ""
        if identity:
            job = self.contribution(identity)
            if job["running"]:
                raise ValueError("This contribution is already running")
            if job["status"] == "published":
                raise ValueError("This contribution is already published")
            clarification = fields.get("clarification", "")
            if not isinstance(clarification, str):
                raise ValueError("Enter the clarification as text")
            result = {"id": identity}
        else:
            allowed = {"annotation", "manifest", "selection", "repository", "module", "declaration", "source_id",
                       "feedback", "revision", "preview", "match_index"}
            if set(fields) - allowed:
                raise ValueError("Unknown contribution field")
            if any(not isinstance(v, str) for k, v in fields.items() if k not in ("preview", "match_index")) or (
                type(fields.get("preview", False)) is not bool
            ):
                raise ValueError("Invalid contribution request")
            result = contributions.request(config, **fields)
            identity = result.get("id")
        if identity:
            def work():
                try:
                    contributions.run(config, identity, clarification=clarification)
                except (ValueError, OSError, RuntimeError):
                    pass  # The durable contribution retains the failure for Activity.

            threading.Thread(target=work, daemon=True).start()
        return result

    def annotation(self, document, action, query, *, preview_state=None):
        if self.reader:
            params = {key: values[0] for key, values in query.items()}
            return self.reader.annotation(document["id"], action, params, preview_state=preview_state)
        retained = library.retained_annotation(self.database, document["id"])
        if action == "/source":
            module, declaration = query.get("module", [""])[0], query.get("declaration", [""])[0]
            result = library.declaration_source(self.spec, document, module, declaration,
                                                state=self.state, database=self.database)
            if retained is not None and self.spec and not self.spec.get("portable"):
                revision = library.published_revision(self.database, self.spec)
                if current := library_index.current_declaration(self.state, self.spec, revision, module, declaration):
                    result["current_declaration"] = current
            return result
        if action in ("/presentation", "/passage"):
            rows, formatting = article_presentation(document, self.spec, retained=retained)
            if action == "/passage":
                index = int(query.get("match_index", ["-1"])[0])
                return {**matched_passage(document, rows, index), "macros": formatting["macros"]}
            return {**formatting, "rows": rows,
                    "figures": library.article_figures(self.spec, document["article"], preview_state=preview_state),
                    "snippet_targets": library.snippet_targets(self.database, document, rows, self.spec)}
        if retained is not None and "download" not in query:
            return {**document, "read_only": True, "retained": True}
        return document

    def review_annotation(self, identity, action, fields):
        if library.retained_annotation(self.database, identity) is not None:
            raise ValueError("This annotation is retained at its original checked revision")
        if action == "suggest":
            document = library.annotations(self.database, identity=identity)
            return library_index.suggestions(self.action_config(), document, fields.get("source_id"), fields.get("selection"))
        if any(not isinstance(fields.get(k), str) for k in ("decision", "reviewer", "note")):
            raise ValueError("Enter a decision, reviewer and note")
        library.annotations(self.database, identity=identity)
        destination = None
        if self.spec and self.spec.get("articles"):
            with catalog.database(self.database, mode="ro") as db:
                destination = library.archive_targets(db, library.article_repositories(self.spec), [identity])[identity]
        decision, reviewer, note = (fields[key] for key in ("decision", "reviewer", "note"))
        if action == "pair-review":
            catalog.record_pair_review(self.database, identity, fields["source_id"], fields["module"], fields["declaration"],
                                       decision, reviewer, note, match_index=fields.get("match_index"))
        else:
            catalog.record_human_review(self.database, identity, decision, reviewer, note)
        if destination:
            with catalog.database(self.database) as db:
                library.archive_catalog_entry(db, destination, identity)
        return {"human_review": decision}

    def run(self, identity, action, query):
        dashboard = self.dashboard
        if action == "changes":
            return dashboard.changes(identity)
        if action == "explorer":
            return dashboard.explorer_node(identity, query.get("name", [""])[0])
        if action == "previews":
            return dashboard.previews(identity, query.get("file", [""])[0], query.get("declaration", []))
        if action == "code":
            result = dashboard.code(identity, query.get("file", [""])[0])
            if "declaration" in query:
                result["preview"] = declaration_preview(result["text"], query["declaration"][0], result["truncated"])
            return result
        if action == "declarations":
            return dashboard.declarations(identity)
        if action == "log":
            return dashboard.log(identity, query.get("round", [""])[0], query.get("kind", [""])[0])
        if action == "artifact":
            state = dashboard.run_state(identity)
            result = dashboard.artifact(state.get("artifact"), project=True, run_id=identity)
            if not result:
                raise FileNotFoundError("No stored artifact")
            return result
        result = dashboard.detail(identity)
        if self.spec and result.get("artifact"):
            result["library_revision"] = library.revision_for_artifact(self.database, self.spec["name"], result["artifact"])
            result["library_explorer"] = bool(result["library_revision"])
        return result

    def review_run(self, identity, action, fields):
        dashboard = self.dashboard
        if action == "search-passage":
            return dashboard.search_passage(identity, fields)
        artifact = fields.get("artifact")
        if action == "prepare-explorer":
            if not isinstance(artifact, str):
                raise ValueError("Artifact is required")
            return dashboard.start_explorer(identity, artifact)
        if any(not isinstance(fields.get(k), str) for k in ("artifact", "decision", "reviewer", "note")):
            raise ValueError("Artifact, decision, reviewer and note are required")
        if not artifact or dashboard.run_state(identity).get("artifact") != artifact:
            raise ValueError("The stored artifact has changed or is unavailable; refresh before reviewing")
        if not self.database.is_file() or not dashboard.artifact(artifact):
            raise ValueError("Stored artifact is unavailable in this catalog")
        decision, reviewer, note = (fields[key] for key in ("decision", "reviewer", "note"))
        if action == "component-review":
            info = dashboard.explorer_node(identity, fields["declaration"])
            node = info.get("node")
            if info["artifact"] != artifact or not node or not node.get("module") or node["module"] != fields.get("module"):
                raise ValueError("Select an indexed declaration in this artifact")
            catalog.record_component_review(self.database, artifact, node["module"], node["name"], decision, reviewer)
            return {"artifact": artifact, "component_decision": decision}
        if action == "pair-review":
            keys = ("source_id", "module", "declaration")
            if any(not isinstance(fields.get(key), str) or not fields[key] for key in keys):
                raise ValueError("Select a matched source and declaration")
            catalog.record_pair_review(self.database, artifact, *(fields[key] for key in keys), decision, reviewer, note)
            return {"artifact": artifact, "pair_decision": decision}
        catalog.record_human_review(self.database, artifact, decision, reviewer, note)
        return {"artifact": artifact, "human_review": decision}
