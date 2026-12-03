import json
import os
from pathlib import Path
import sys
import sysconfig

from .files import atomic_json, is_link
from .process import execute_lean_worker, lean_worker_policy
from .verify import lake_environment


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


TEXT = {"type": "string"}
MATCH_SCHEMA = object_schema({
    "verdict": {"type": "string", "enum": ["match", "revise", "blocked"]},
    "summary": TEXT,
    "matches": {"type": "array", "items": object_schema({
        "source_id": TEXT, "source_excerpt": TEXT, "module": TEXT,
        "declaration": TEXT, "explanation": TEXT})},
    "context_only": {"type": "array", "items": object_schema({"source_id": TEXT, "reason": TEXT})},
    "unmatched": {"type": "array", "items": object_schema({"source_id": TEXT, "reason": TEXT})},
})

DISCOVERY_SCHEMA = object_schema({
    "summary": TEXT,
    "coverage": {"type": "array", "items": object_schema({
        "artifact": TEXT, "source_id": TEXT,
        "status": {"type": "string", "enum": ["candidates", "no_match", "no_local_definition"]},
        "reason": TEXT})},
    "candidates": {"type": "array", "items": object_schema({
        "id": TEXT, "artifact": TEXT, "source_id": TEXT,
        "local_module": TEXT, "local_declaration": TEXT,
        "external_module": TEXT, "external_declaration": TEXT,
        "relationship": {"type": "string", "enum": ["equivalence", "embedding", "restriction", "related"]},
        "statement": TEXT, "reason": TEXT, "obstacles": TEXT})},
})


def role_model(config, role):
    return config["matcher_model" if role == "discovery" else role + "_model"]


def lean_mcp_launch(command, project):
    args = [*command[1:], "--lean-project-path", str(project)]
    if os.name == "nt" and Path(command[0]) == Path(sysconfig.get_path("scripts")) / "lean-lsp-mcp.exe":
        import win32api
        # Launch the installed server inside the job even in a Store-backed venv.
        return win32api.GetModuleFileName(None), ["-m", "autoformalizer.windows_lean_mcp", *args], {
            "__PYVENV_LAUNCHER__": sys.executable,
        }
    return command[0], args, {}


def agent_command(config, project, role, output, schema=None, *, worker_policy=None):
    command = config["mcp_command"]
    if worker_policy and "mcp_python" in worker_policy:
        command = [worker_policy["mcp_python"], "-B", "-m", "autoformalizer.serial_lean_mcp", *command[1:]]
    mcp, mcp_args, mcp_env = lean_mcp_launch(command, project)
    command = [config["codex"], "exec", "--ignore-user-config", "--skip-git-repo-check",
               "--ephemeral", "--json", "--color", "never", "-C", str(project if role == "author" else output.parent),
               "--sandbox", "workspace-write" if role == "author" else "read-only",
               "-m", role_model(config, role), "-o", str(output)]
    settings = {
        "approval_policy": "never",
        "model_reasoning_effort": config["reasoning_effort"],
        "mcp_servers.lean.command": mcp,
        "mcp_servers.lean.args": mcp_args,
        "mcp_servers.lean.required": True,
        "mcp_servers.lean.default_tools_approval_mode": "approve",
        "mcp_servers.lean.startup_timeout_sec": 120,
        "mcp_servers.lean.tool_timeout_sec": 600,
    }
    if role == "author" and config.get("library") and is_link(project / ".lake"):
        shared_cache = (Path(config["library"]["project"]) / ".lake").resolve()
        if (project / ".lake").resolve() == shared_cache:
            command.extend(["--add-dir", str(shared_cache)])
    for key, value in mcp_env.items():
        settings["mcp_servers.lean.env." + key] = value
    if mcp_env:
        settings["mcp_servers.lean.env_vars"] = ["AUTOFORMALIZER_WINDOWS_ENROLLMENT"]
    if worker_policy and ("lean_threads" in worker_policy or worker_policy.get("adaptive_build_threads")):
        threads = str(worker_policy.get("lean_threads", 1))
        settings["mcp_servers.lean.env.LEAN_NUM_THREADS"] = threads
        settings["shell_environment_policy.set.LEAN_NUM_THREADS"] = threads
    if config.get("windows_sandbox") is not None:
        settings["windows.sandbox"] = config["windows_sandbox"]
    if config.get("prefer_mxc") is not None:
        settings["features.prefer_mxc"] = config["prefer_mxc"]
    if role != "author":
        settings["mcp_servers.lean.enabled_tools"] = config.get("read_only_lean_tools", [
            "lean_file_outline", "lean_diagnostic_messages", "lean_goal", "lean_term_goal",
            "lean_hover_info", "lean_local_search", "lean_declaration_file", "lean_loogle",
            "lean_leansearch", "lean_state_search", "lean_verify",
        ])
    for key, value in settings.items():
        command.extend(["-c", key + "=" + json.dumps(value, ensure_ascii=False)])
    if schema:
        command.extend(["--output-schema", str(schema)])
    command.append("-")
    return command


def run_agent(config, project, role, directory, prompt):
    directory.mkdir(parents=True)
    worker_policy = lean_worker_policy(config)
    if worker_policy is not None:
        prompt += ("\nOn this host, wait for each Lean tool call to finish before running Lake or Lean "
                   "in the shell. Run one Lake or Lean shell command at a time.\n")
    (directory / "prompt.md").write_text(prompt, encoding="utf-8", newline="")
    schema = directory / "schema.json" if role in ("matcher", "discovery") else None
    if schema:
        atomic_json(schema, DISCOVERY_SCHEMA if role == "discovery" else MATCH_SCHEMA)
    output = directory / ("response.json" if schema else "response.md")
    command = agent_command(config, project, role, output, schema, worker_policy=worker_policy)
    atomic_json(directory / "invocation.json", {"command": command, "role": role, "model": role_model(config, role)})
    environment = lake_environment(config)
    code = execute_lean_worker(
        worker_policy, command, state_dir=config.get("state_dir"), cwd=project,
        log=directory / "events.jsonl", stderr=directory / "stderr.log",
        timeout=config["agent_timeout_seconds"], stdin=prompt, env=environment,
    )
    if code != 0 or not output.is_file():
        raise RuntimeError(f"{role} exited with code {code}; see {directory / 'stderr.log'}")
    # Recoverable transport notifications do not override a completed turn.
    terminal = None
    with (directory / "events.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                event = json.loads(line)
                if event.get("type") in ("turn.completed", "turn.failed"):
                    terminal = event["type"]
    if terminal != "turn.completed":
        raise RuntimeError(f"{role} did not complete successfully; retained events: {directory}")
    text = output.read_text(encoding="utf-8")
    return json.loads(text) if schema else text


def prompt(role, **values):
    directory = Path(__file__).parent / "prompts"
    template = (directory / (role + ".md")).read_text(encoding="utf-8")
    if role in ("author", "matcher"):
        records = json.loads(Path(values["sources"]).read_bytes())
        kinds = {record.get("kind") for record in records}
        for kind in ("black_box", "bridge"):
            if kind in kinds:
                template += "\n" + (directory / (kind + ".md")).read_text(encoding="utf-8")
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", str(value))
    return template
