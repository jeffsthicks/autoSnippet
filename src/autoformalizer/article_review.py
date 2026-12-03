"""Check an article against a built Lean project and preserve the evidence."""

import hashlib
import json

from . import agents, verify
from .files import atomic_json, project_files
from .lake_project import archived_module_paths, configured_modules


def match_article(config, project, folder, article, build, build_path, feedback, agent, import_guidance="",
                  *, before_audit=None, local=None):
    folder.mkdir(parents=True, exist_ok=True)
    src = folder / "sources.json"
    sources = article["sources"]
    if src.exists():
        if json.loads(src.read_bytes()) != sources:
            raise ValueError("The frozen article changed before independent review")
    else:
        atomic_json(src, sources)
    prompt = agents.prompt("matcher", sources=src, project=project, build_report=build_path)
    prompt += (
        "\nInspect the application of existing theorems, establish how hypotheses are discharged, and check all affected definitions. Requested corrections:\n"
        + feedback
    )
    prompt += import_guidance
    response = agent(config, project, "matcher", folder / "matcher", prompt)
    try:
        report = verify.validate_matches(response, sources, omit_ambiguous_excerpts=True)
    except ValueError as error:
        # An invalid quotation is feedback on the assessment, not on the proof.
        prompt += (
            "\nThe previous assessment could not be validated: "
            + str(error)
            + ". Check the exact source text."
        )
        response = agent(config, project, "matcher", folder / "corrected-matcher", prompt)
        report = verify.validate_matches(response, sources, omit_ambiguous_excerpts=True)
    atomic_json(folder / "correspondence.json", report)
    if json.loads(src.read_bytes()) != sources or project_files(project) != build["files"]:
        raise ValueError("Candidate or article changed during independent review")
    matcher = {
        "model": config["matcher_model"],
        "reasoning_effort": config["reasoning_effort"],
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
    }
    if report["verdict"] != "match":
        return report, None
    if before_audit:
        before_audit()
    if local is None:
        local = configured_modules(config, project, build["files"]) or archived_module_paths(build["files"])
    mods = {m["module"] for m in report["matches"] if m["module"] in local}
    audit = verify.audit(config, project, folder, report["matches"], sources, rebuild=mods, check_origins=True)
    if not audit["passed"]:
        return {
            **report,
            "verdict": "revise",
            "summary": "Lean declaration or axiom audit failed",
            "audit": audit,
        }, None
    evidence = {
        "format": "autoformalizer.article.v1",
        "article": article,
        "correspondence": report,
        "verification": {"build": {k: v for k, v in build.items() if k != "files"}, "axioms": audit},
        "matcher": matcher,
    }
    return report, evidence
