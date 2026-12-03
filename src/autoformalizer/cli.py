import argparse
import json
from pathlib import Path
import signal
import sqlite3
import sys

from . import app, catalog


def main():
    parser = argparse.ArgumentParser(description="Astra formalizes; an independent agent matches; checked evidence enters the catalog.")
    commands = parser.add_subparsers(dest="command", required=True)
    annotate = commands.add_parser("annotate", help="Check article passages against the committed shared library")
    annotate.add_argument("--config", type=Path, required=True)
    annotate.add_argument("--manifest", required=True, help="Manifest path in the configured article repository")
    annotate.add_argument("--repository", help="Name of the configured article repository")
    annotate.add_argument("--selection", help="Article id or exact selection id within a collection")
    annotate.add_argument("--module", action="append", default=[], help="Initial Lake module to build, repeatable")
    for name, description in (("index-library","Refresh the shared declaration and caller index"),
                              ("migrate-library","Archive and import prior catalog evidence"),
                              ("contribute","Reuse or author proofs in the canonical library"),
                              ("revise-library","Revise a correspondence or a library declaration and its dependents"),
                              ("continue-contribution","Resume a durable library contribution")):
        cmd = commands.add_parser(name, help=description)
        cmd.add_argument("--config", type=Path, required=True)
        if name == "index-library":
            cmd.add_argument("--output", type=Path, help="Export this revision's Explorer index as a new ZIP")
        if name in ("contribute", "migrate-library"):
            cmd.add_argument("--repository", help="Name of the configured article repository")
        if name=="continue-contribution":
            cmd.add_argument("identity")
            cmd.add_argument("--clarification", default="", help="Answer the mathematical question from the last review")
        if name=="contribute":
            cmd.add_argument("--manifest",required=True)
            cmd.add_argument("--selection")
            cmd.add_argument("--module",action="append",default=[])
        if name=="revise-library":
            cmd.add_argument("--annotation")
            cmd.add_argument("--declaration")
            cmd.add_argument("--module")
            cmd.add_argument("--source-id")
            cmd.add_argument("--match-index",type=int,help="Zero-based correspondence index in the exported annotation")
            cmd.add_argument("--feedback", default="")
            cmd.add_argument("--dry-run",action="store_true")
    annotations = commands.add_parser("annotations", help="List, export, or find published library annotations")
    annotations.add_argument("--database", type=Path, required=True)
    query = annotations.add_mutually_exclusive_group()
    query.add_argument("--id", help="Export a portable annotated article")
    query.add_argument("--declaration", help="List passages using a Lean declaration")
    validate = commands.add_parser("validate-companion", help="Check committed companion files and evidence")
    validate.add_argument("--repo", type=Path, required=True)
    for name, help_text in (("export-release", "Package a checked paper and its Lean import closure"),
                            ("export-companion", "Build a reader-ready Git bundle from checked annotations")):
        release = commands.add_parser(name, help=help_text)
        release.add_argument("--config", type=Path, required=True)
        release.add_argument("--annotation", action="append", required=True, help="Checked annotation id, repeatable")
        release.add_argument("--repository", help="Require the annotations to belong to this article repository")
        release.add_argument("--output", type=Path, required=True, help="New output file")
        release.add_argument("--asset", action="append", default=[], help="Additional committed Lean build input, repeatable")
        if name == "export-release":
            release.add_argument("--check", action="store_true", help="Build and audit the delivered Lean slice")
        else:
            release.add_argument("--title", help="Dashboard title (defaults to library name)")
    projects = commands.add_parser("snippet-projects", help="Find versioned relationships between snippets and projects")
    projects.add_argument("--repository", type=Path, required=True)
    projects.add_argument("--manifest", required=True, help="Project membership manifest path in the snippet repository")
    projects.add_argument("--revision", default="HEAD")
    projects.add_argument("--project", help="Filter by project name")
    projects.add_argument("--snippet", help="Filter by repository-relative snippet path")
    run = commands.add_parser("run", help="Formalize original statements in an isolated copy of a Lake project")
    run.add_argument("--project", type=Path, required=True)
    run.add_argument("--source", type=Path, action="append", default=[], help="Markdown/TeX text or JSON statements with stable ids; repeatable")
    run.add_argument("--obligation", type=Path, action="append", default=[], help="JSON proof-only black_box or bridge contracts; repeatable")
    run.add_argument("--config", type=Path, help="Ignored machine-local JSON settings")
    revise = commands.add_parser("revise", help="Revise an admitted artifact and its downstream uses in a Lake project")
    revise.add_argument("artifact", help="Catalog artifact ID to revise")
    revise.add_argument("--project", type=Path, required=True, help="Integrated Lake project containing the downstream modules")
    revise.add_argument("--config", type=Path)
    feedback = revise.add_mutually_exclusive_group()
    feedback.add_argument("--feedback", help="Requested correction, in addition to open catalog change requests")
    feedback.add_argument("--feedback-file", type=Path, help="Read feedback from a text file or saved matcher report")
    revise.add_argument("--dry-run", action="store_true", help="List the initial review scope without creating a run")
    discover = commands.add_parser("discover-bridges", help="Compare catalog sources to a registered library; suggestions only")
    discover.add_argument("--config", type=Path)
    discover.add_argument("--library", required=True)
    discover.add_argument("--project", type=Path, required=True, help="Existing local Lean project for read-only LSP inspection")
    candidate = commands.add_parser("bridge-request", help="Print a proof obligation for an unproved discovery candidate")
    candidate.add_argument("discovery", type=Path)
    candidate.add_argument("candidate")
    for name in ("resume", "status", "prepare-explorer"):
        commands.add_parser(name).add_argument("run", type=Path)
    prune = commands.add_parser("prune-cache", help="Remove generated Lake build output for completed runs")
    prune.add_argument("runs", type=Path, nargs="+")
    prune.add_argument("--dry-run", action="store_true", help="List build directories eligible for removal")
    serve = commands.add_parser("serve", help="View runs and record human reviews in a local dashboard")
    workspace = serve.add_mutually_exclusive_group()
    workspace.add_argument("--config", type=Path, help="Use the state directory and catalog from this local configuration")
    workspace.add_argument("--repo", type=Path, help="Open a Git checkout with a committed autoformalizer.json")
    serve.add_argument("--port", type=int, default=3401)
    initialize = commands.add_parser("init-workspace", help="Create and register a local dashboard workspace")
    initialize.add_argument("title")
    initialize.add_argument("--config", type=Path, default=Path("config.local.json"), help="Main dashboard config")
    checkout = initialize.add_mutually_exclusive_group()
    checkout.add_argument("--project", type=Path, help="Register an existing Git checkout with a committed Lake project")
    checkout.add_argument("--directory", type=Path, help="Create a Lake project at this new checkout path")
    figures = commands.add_parser("render-figures", help="Render new or changed TikZ snippets to persistent SVGs")
    figures.add_argument("--root", type=Path, default=Path.cwd(), help="Snippets checkout (default: current directory)")
    figures.add_argument("--preamble", type=Path, action="append", default=[], help="TeX preamble fragment relative to root, repeatable")
    figures.add_argument("--tectonic", default="tectonic", help="Tectonic executable")
    figures.add_argument("--pdftocairo", default="pdftocairo", help="Poppler pdftocairo executable")
    figures.add_argument("--force", action="store_true", help="Rebuild selected TikZ snippets even when an SVG is already saved")
    figures.add_argument("sources", type=Path, nargs="*", help="Native TeX paths relative to root (default: scan tags)")
    export = commands.add_parser("export", help="Export a self-contained artifact for database integration or review")
    export.add_argument("--database", type=Path, required=True)
    export.add_argument("--run-id", help="Select one verification run (default: latest)")
    export.add_argument("artifact")
    review = commands.add_parser("review", help="Record a separate explicit human correspondence decision")
    review.add_argument("--database", type=Path, required=True)
    review.add_argument("artifact")
    review.add_argument("--decision", choices=("approve", "request_changes"), required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--note", required=True)
    args = parser.parse_args()
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    def interrupted(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, interrupted)
    try:
        if args.command == "serve":
            from .dashboard import serve
            serve(args.config, args.port, repository=args.repo)
            return
        elif args.command == "validate-companion":
            from .portable import validate
            result = validate(args.repo)
        elif args.command == "init-workspace":
            from .workspaces import initialize
            result = initialize(args.config, args.title, project=args.project, directory=args.directory)
        elif args.command == "render-figures":
            from .figures import render
            result = render(args.root, args.sources, args.preamble, tectonic=args.tectonic,
                            pdftocairo=args.pdftocairo, force=args.force)
        elif args.command in ("index-library","migrate-library","contribute","revise-library","continue-contribution"):
            from . import contributions, library_index, migration
            config=app.configuration(args.config,require_agents=args.command in ("contribute","revise-library","continue-contribution") and not getattr(args,"dry_run",False))
            if args.command=="index-library":
                result=library_index.prepare(config)
                if args.output:
                    result["archive"] = library_index.export_index(
                        config["state_dir"], result["library"], result["revision"], args.output
                    )
            elif args.command=="migrate-library":
                result=migration.migrate(config, repository=args.repository)
            elif args.command=="continue-contribution":
                result=contributions.run(config,args.identity,clarification=args.clarification)
            else:
                if args.command=="contribute":
                    result=contributions.request(config,manifest=args.manifest,selection=args.selection,targets=args.module,
                                                 repository=args.repository)
                else:
                    result=contributions.request(config,annotation=args.annotation,declaration=args.declaration,module=args.module,
                                                 source_id=args.source_id,match_index=args.match_index,feedback=args.feedback,preview=args.dry_run)
                if result.get("id"):
                    print(json.dumps(result),flush=True)
                    result=contributions.run(config,result["id"])
        elif args.command == "run":
            result = app.continue_run(app.create_run(app.configuration(args.config), args.project, args.source, args.obligation))
        elif args.command == "annotate":
            from . import library
            result = library.annotate(app.configuration(args.config), args.manifest, args.selection, args.module,
                                      repository=args.repository)
        elif args.command == "annotations":
            from . import library
            result = library.annotations(args.database, identity=args.id, declaration=args.declaration)
        elif args.command in ("export-release", "export-companion"):
            from .releases import export
            result = export(app.configuration(args.config, require_agents=False), args.annotation, args.output,
                            assets=args.asset, check=getattr(args, "check", False), repository=args.repository,
                            companion=args.command == "export-companion", title=getattr(args, "title", None))
        elif args.command == "snippet-projects":
            from .library import snippet_projects
            result = snippet_projects(args.repository, args.manifest, revision=args.revision,
                                      project=args.project, snippet=args.snippet)
        elif args.command == "revise":
            feedback = args.feedback_file.read_text(encoding="utf-8") if args.feedback_file else args.feedback or ""
            result = app.create_revision(app.configuration(args.config, require_agents=not args.dry_run), args.project, args.artifact,
                                         feedback, preview=args.dry_run)
            if not args.dry_run:
                result = app.continue_run(result)
        elif args.command == "discover-bridges":
            from .bridges import discover
            result = discover(app.configuration(args.config), args.library, args.project)
        elif args.command == "bridge-request":
            from .bridges import candidate_obligation
            result = candidate_obligation(args.discovery, args.candidate)
        elif args.command == "prepare-explorer":
            from .explorer import prepare
            result = prepare(args.run)
        elif args.command == "resume":
            result = app.continue_run(args.run)
        elif args.command == "status":
            result = app.status(args.run)
        elif args.command == "prune-cache":
            result = []
            for directory in args.runs:
                try:
                    report = app.prune_run_cache(directory, dry_run=args.dry_run)
                except (OSError, ValueError) as error:
                    report = {"status": "error", "reason": str(error)}
                result.append({"run": str(directory), **report})
        elif args.command == "export":
            result = catalog.export(args.database, args.artifact, run_id=args.run_id)
        else:
            catalog.record_human_review(args.database, args.artifact, args.decision, args.reviewer, args.note)
            result = {"artifact": args.artifact, "human_review": args.decision}
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if args.command in ("contribute","continue-contribution","revise-library") and result.get("status","published")!="published":
            sys.exit(2)
        if args.command == "annotate" and result["status"] != "published":
            sys.exit(2)
        if (args.command in ("run", "resume") or args.command == "revise" and not args.dry_run) and result["status"] not in app.COMPLETED:
            sys.exit(2)
        if args.command == "prune-cache" and any(r["status"] == "error" or r.get("skipped") for r in result):
            sys.exit(1)
        if args.command == "render-figures" and any(r["status"] == "error" for r in result):
            sys.exit(1)
    except KeyboardInterrupt:
        if args.command == "annotate":
            print("Annotation interrupted. Evidence is in the printed directory. Rerun annotate to start a fresh check.", file=sys.stderr)
        elif args.command == "render-figures":
            print("Figure rendering interrupted. Rerun render-figures to finish the batch.", file=sys.stderr)
        else:
            print("Interrupted; project and evidence retained. Use resume with the printed run directory.", file=sys.stderr)
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print("autoformalizer: " + str(error), file=sys.stderr)
        sys.exit(1)
