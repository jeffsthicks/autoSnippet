# Autoformalizer

Astra formalizes human mathematics in an ordinary Lean project. A separate agent
then inspects the result and maps it back to the source statements. Successful
Lean checks and matching evidence are stored together in a small SQLite catalog.

The [service specification](docs/SERVICE_SPEC.md) describes the finished article
and library views, contribution workflows, and acceptance criteria.

The formalizer chooses its own proof strategy, helpers, organization and tool
calls. It reports its work in prose. The independent matcher returns a structured
report mapping the original statements to Lean declarations.

## Read a paper

To compare an article with its Lean proofs, install the standalone Viewer with Python 3.11+ and Git. In a Python virtual environment, run:

```sh
python -m pip install "git+https://github.com/jeffsthicks/formalization-viewer.git@5cc2cfb7a0142ac7ed0075d6b4ba9832516074f2"
formalization-viewer /path/to/paper
```

Pass the root of a formalization library checkout. If the author supplied a Git bundle, clone it first with `git clone ./paper.bundle paper` and pass `paper`. If the author also supplied a Lean index, add `--index /path/to/paper.lean-index.zip`.

Open the printed localhost address. The Viewer works offline with Git and the
published checkout. Readers can inspect the original snippets and Lean proofs,
the build and axiom evidence, and the recorded correspondence and human review.
[Companion format and bundle instructions](docs/REPOSITORY_COMPANION.md)

## Viewer component

Autoformalizer embeds the separately installed Viewer package. The `viewer`
Git submodule pins its source for development and packaging. Initialize it
with `git submodule update --init viewer` before building or installing from
source. With a local Viewer checkout, set `submodule.viewer.url` to that checkout
and initialize with `git -c protocol.file.allow=always submodule update --init viewer`.

## Build the Lean

Install the toolchain named in the project's `lean-toolchain` using Elan.
From a library or companion checkout, run `lake build`. For a release ZIP,
unpack it, enter `lean/`, and follow the targets in `README.txt`. The first
build needs access to the pinned Git dependencies. An importing Lean project
can require the library at its release commit through Lake.

## Contribute

For formalization and fresh correspondence judgments, follow the authoring
and installation instructions below. Editable library, manuscript, reference,
catalog, and state paths in a local configuration are relative to that file.
A Git import opens published companion articles alongside the editable library.

## Authoring a proof

1. Copy a Lean project and freeze the original human statements outside the
   software repository. The input project remains unchanged.
2. Give Astra the statements and [Lean LSP MCP](https://github.com/oOo0oOo/lean-lsp-mcp).
   It reads, searches, writes Lean, tests tactics and organizes its own work.
3. Run `lake build`. Start a fresh matching agent against the actual code and
   original prose, without the author's conversation or project-level agent
   instructions. Its file access is read-only and its tools are for inspection.
4. If the matcher requests changes, send that feedback to Astra. If it identifies
   a mathematical ambiguity, retain the work and report the question.
5. Check every matched declaration's defining module and axioms using Lean itself.
   Reject missing declarations, incorrect module attributions, `sorryAx`, and
   axioms outside `propext`, `Classical.choice`, and `Quot.sound`. Recheck that the
   reviewed files and human text have not changed.
6. Store the exact source, Lean files, correspondence report and verification
   evidence. Model review is recorded as model review; human approval stays
   `pending` until a person explicitly records it.

Lake manages dependencies within the Lean project.

## Install

For authoring, use Python 3.11+, Git, an authenticated Codex CLI, and a working Lean/Lake installation. Clone AutoSnippet together with its pinned Viewer:

```sh
git clone --recurse-submodules https://github.com/jeffsthicks/autoSnippet.git
cd autoSnippet
```

Install the pinned Lean tools and the application in a virtual environment.

**Linux or macOS**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lean.lock
.venv/bin/python -m pip install -e ./viewer -e .
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lean.lock -e ./viewer -e .
```

The Windows launcher looks for native executables in the virtual environment
and on `PATH`. If your Codex installation exposes only a shell shim on `PATH`,
set `codex` in `config.local.json` to the path of its native `codex.exe`.
Fresh agent sessions use the Windows sandbox implementation selected in your
Codex `config.toml`. The author can edit the copied project and the matcher
runs read-only.

The implementation uses [Codex non-interactive sessions](https://learn.chatgpt.com/docs/non-interactive-mode)
and a [local MCP server](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).
It reuses your existing Codex authentication; credentials are never copied into
this project or its run artifacts. Lean LSP MCP is pinned to version 0.33.0.

Copy `config.example.json` to ignored `config.local.json` when you need absolute
tool paths or a different state directory. `mcp_command` is a command array, so
an existing installation or `uvx` can be used. For example,
`["uvx", "--from", "lean-lsp-mcp==0.33.0", "lean-lsp-mcp"]`.

### Windows worker limits

The default is **16 GiB of committed memory** shared by all processes in the
worker's Windows Job Object. To choose a different budget during installation,
copy the template once and edit `commit_limit_mib` in the resulting file.
For example, `8192` sets an 8 GiB budget.

```powershell
$workerDirectory = Join-Path $env:USERPROFILE '.config\autoformalizer'
$workerPolicy = Join-Path $workerDirectory 'worker.local.json'
New-Item -ItemType Directory -Force -Path $workerDirectory | Out-Null
if (!(Test-Path -LiteralPath $workerPolicy)) {
    Copy-Item -LiteralPath .\src\autoformalizer\windows-worker.example.json -Destination $workerPolicy
}
notepad $workerPolicy
```

Before each agent session, Lake build, or axiom check, the worker takes a
per-user lock and reads this file. Concurrent runs wait their turn, including
runs with different state directories. The dashboard runs independently.
For an Elan-managed project, the worker asks Elan for the pinned Lake executable
and makes its toolchain available to the agent and its child processes.
The installed Lean MCP server waits for the worker to confirm that Lake is in
the memory-limited job before letting Lake start its language server. It handles
one tool call at a time. Custom MCP
servers manage their own tool scheduling inside the same worker budget.

The Windows limit covers committed memory backed by RAM or the paging file.
Windows Job Objects have no separate swap quota. A confirmed job memory-limit
notification stops the operation and records a diagnostic in its log. Saved
drafts remain available for `resume`. Native child processes inherit the job
at creation. Windows can activate Store aliases outside the job. The worker
checks for those descendants while it runs and stops if it cannot enroll one.
Before enrollment their allocations are outside the job's hard limit. Use the
native executable for custom worker tools. [Windows Job Object memory limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information)

### Build threads on Windows and Linux

Set `"lean_threads": 2` in the Windows worker policy or the Linux workspace's
`lean-worker.local.json` to request two Lean threads. The setting applies to
managed Lake commands, agent shells and Lean MCP. For adaptive builds, use
`"lean_threads": 1, "adaptive_build_threads": true` in the same policy.
Existing policies keep their current behavior.

Adaptive mode starts each unfamiliar Lake build with one thread. A successful
compilation records the peak memory for that command, project contents and
memory cap. A later matching build may use two threads when the measurements
leave 20% headroom. Cache-only successes do not establish a compiler peak.
A confirmed two-thread memory failure triggers one serial retry, preserving the
first log as `*.parallel-oom`. The `*.workers.json` file beside the build log
records each choice, elapsed time and measured peak.

### Resume a Git workspace import

After a dashboard interruption, check the workspace list. If the import stopped
during compilation or indexing, submit the same name, repository, branch and
checkout path again. Autoformalizer checks the retained Git revision and
origin, revalidates the companion, and reuses Lake's completed build products.
Registration follows successful indexing. Attempt logs are in
`workspace-import/attempt-*` under the new workspace's state directory.

To compare import behavior across Windows and Linux, run the same pinned
companion on each host. Use a clean local checkout and a new output directory
outside Git. The benchmark creates its own checkout and registry, runs an import
and warm rebuild, and saves the catalog digest, build timings and memory receipts.

```sh
python tests/benchmark_import.py --source /path/to/companion --branch main --revision COMMIT --lake /path/to/lake --output /path/to/results --seed-dependencies
```

`--seed-dependencies` copies the checkout's existing dependency cache before
compiling the paper's modules. Omit it to include dependency setup in the run.
Use `--declaration NAME` to check a specific Explorer link.

New runs default to GPT-6.2-Astra for both the author and independent matcher,
with `xhigh` reasoning. Each run freezes its configuration when created;
resuming an existing run preserves its recorded models.

## Annotating an article against the shared library

The Lean library and the article collection each have their own Git history.
`annotate` checks whether the library already proves the selected mathematics.
Configure `library` in the ignored `config.local.json` with a stable `name`,
the `project` path to the Lake checkout, and the `articles` path or map of named
manuscript checkouts. Each path must point to a Git repository root. Prepare and commit the
library's build inputs, including its Lake manifest, before the first annotation.

A committed collection supplies the article root, passage labels, paths
and SHA-256 hashes.

```sh
.venv/bin/autoformalizer annotate --config config.local.json \
  --manifest collections/formalized-selections.json \
  --selection sec:example --module Proofs
```

For another article, use a repository-relative manifest with this shape.

```json
{"id": "article-id", "sources": [{"id": "lemma-label", "path": "tags/lemma.tex"}]}
```

A passage may include its expected `sha256`. A collection is a list of such
records. Select one by its unique id, root label, or retained artifact id. The
worker reads exact bytes from the article commit and holds the shared library
lock while building, matching and auditing. Repeat `--module` to specify Lake
targets, or omit it for the default build. The matcher can use declarations
from several modules. The library keeps its ordinary `.lake` cache across
articles. Logs and review evidence go to the external state directory.

Publication requires a successful build, an independent match covering every
passage, and Lean checks of each declaration's defining module and axioms. A `revise` or `blocked` report
stays in the printed evidence directory for follow-up. The published JSON
contains the exact labeled passages, both Git revisions, the declaration
names, correspondence explanations, build and axiom evidence, and a separate
human review history. Exporting the JSON gives the article repository an
annotation it can version alongside the text.

```sh
.venv/bin/autoformalizer annotations --database ~/.local/state/autoformalizer/catalog.sqlite
.venv/bin/autoformalizer annotations --database ~/.local/state/autoformalizer/catalog.sqlite \
  --declaration Proofs.exampleLemma
.venv/bin/autoformalizer annotations --database ~/.local/state/autoformalizer/catalog.sqlite \
  --id ANNOTATION_ID > article-annotation.json
```

Open **Articles** on the dashboard to read the paper. Click an underlined
passage or equation to inspect its Lean source at the checked commit. The panel
keeps your place in the paper. If several declarations match an equation, use
the declaration selector to switch between them. **Open in Explorer** opens
the definition board at the article's cited library revision. **Open in library**
shows the entry and its proof. **Article tools** provides the exact source,
review history, and revision forms. The optional
`library.article_preambles` setting maps an article id to a library-relative
TeX preamble for the reader. The dashboard reads it from the annotation's
pinned library revision. A human decision belongs to the specific annotation
version.

For citations, commit `references.bib` beside the article manifest or use the
shared `code/preambles/references.bib`. The reader loads it from the pinned
article revision. The reader lists all cited works, including citations in nested
snippets, under **References** at the end. An inline citation jumps to its entry.
Missing entries show the citation key.

## Maintaining and releasing a paper

Give each library one writable checkout. Research packages can require
your reusable helper package at a pinned Git commit, alongside upstream
Lake dependencies. Keep the helper exposition, snippets, and checked
proof-only contracts with that package. A project config names its writable
Lean checkout in `library.project` and its manuscript checkouts in
`library.articles`.

The dashboard reads the workspace registry from the config passed to `serve`.
Each entry points to a library config with a separate state directory and
catalog. All workspaces share the port
passed to `serve`. The workspace menu opens the library at a path such as
`/helpers/snippets`, so tabs and bookmarks keep their own workspace. Set
the URL slugs explicitly to keep bookmarks stable when renaming a workspace.
By default, the slug is derived from the workspace name. The primary
workspace is also available at the original unprefixed URLs. Replace old
per-workspace `port` settings with `slug` settings to choose paths.

Create and register a workspace with the CLI or choose **New workspace** from
the workspace menu in a dashboard started with `serve --config config.local.json`.

```sh
.venv/bin/autoformalizer init-workspace "Example library"
.venv/bin/autoformalizer init-workspace "Another project" --project /path/to/lean-checkout
```

A fresh workspace gets a minimal Lake library, a successful initial build, and
a local initial commit. Use `--directory` to choose a new checkout location or
`--project` to register an existing Git checkout with committed Lake inputs.
The default checkout location is beside the main workspace's checkout, or one
directory above the dashboard config directory when there is no main checkout.
The initializer records the workspace in the main config and gives it a separate
`*.local.json`, state directory, and catalog. The dashboard opens workspaces
created there immediately. Restart an already-running dashboard to load a
workspace added through the CLI.

In **New workspace**, choose **Import from Git** to clone a repository by URL
or local path. Leave the branch blank to use the repository’s default branch.
The selected branch needs a committed `lean-toolchain` and Lake configuration.
Commit the Lake manifest so the build can use the repository’s dependency pins.
Import runs the default Lake build, which fetches missing pinned Git dependencies,
then builds and indexes the Lean library modules for Explorer. After both steps
succeed, the dashboard opens the editable workspace with its own local catalog
and an `origin` remote. A failure reports the diagnostic and rolls back the
new checkout and workspace registration.

```json
{
  "workspace_title": "Example library",
  "workspace_slug": "example",
  "workspaces": {
    "Helpers": {"config": "helpers.local.json", "slug": "helpers"},
    "Another library": {"config": "another.local.json", "slug": "another"}
  }
}
```

Choose **Git** from an editable workspace’s menu to see its branch and recent
commits. Select files to stage or unstage, review the staged diff, and enter a
commit message. The dashboard uses the checkout’s Git identity and hooks.
**Push branch** sends the displayed commit to the same branch name on the
selected configured Git remote. Add a remote with `git remote add origin <url>`
in the project checkout if the workspace only has local history.

Git commits made here are ordinary checkpoints. A recorded checked library
revision keeps its status and appears on the Git page. Use the checked revision
in the workspace checkout before resuming article annotation or contribution
publication. To transfer portable annotations as well, include the manuscript
repositories’ `refs/autoformalizer/*` refspec separately.

An active workspace catalog can hold earlier checked editions with their
original annotation IDs, reviews, source records, and matched Lean modules.
These editions open at the checked revision. When the current library index
locates the declaration, the article reader and Explorer link to that version
as well. A newly checked edition can continue the same article history.

Set `library.read_only` in a historical workspace config to browse a
historical catalog separately. While a historical workspace is served, another
workspace can list selected articles from it using
`library.retained_articles.workspace` and `library.retained_articles.articles`.
Local package development can use a
relative Git URL to a sibling helper checkout with a pinned commit. A
release for collaborators uses the helper package's published Git URL.
If a package and manuscript share a Git repository, an article worktree
can keep the manuscript branch separate from the checked Lean branch.

Within each workspace, one Lean checkout, build cache, and catalog can serve
several manuscript repositories. Register stable names in its local config.

```json
{
  "library": {
    "name": "autoformalizer-library",
    "project": "../autoformalizer-library",
    "articles": {
      "first-paper": "../first-paper",
      "second-paper": "../second-paper"
    }
  }
}
```

Choose `--repository second-paper` with `annotate` or `contribute`, or use the
repository selector under **Articles → Add an article**. A manifest path is
relative to the selected checkout. A one-repository configuration can still use
a single path and omit the selector. Register an existing checkout under its
old name or keep its directory basename when moving to a named registration,
so existing annotations can resolve their owner.

The Library checks the built files against the exact bytes in Git. **Import from Git**
configures the new checkout to preserve those bytes on Windows and Unix. For a manual
clone, use `git clone --config core.autocrlf=false <url>` before registering it.

Commit a new manuscript edition in the article repository and run `annotate`
with its manifest to match the updated passages. Use `contribute` if the new
edition needs additional Lean mathematics. Use `revise-library` to edit an
existing declaration and reassess the affected papers against their pinned
editions. Each correspondence is archived in its owning manuscript checkout.
A shared Lean change can update annotations in several checkouts. Publication
checks that each owning checkout contains its pinned source commit before
advancing the library. Older releases continue to cite their original commits.

```sh
.venv/bin/autoformalizer export-release --config config.local.json \
  --repository second-paper --annotation ANNOTATION_ID \
  --output /tmp/paper-release.zip --check
```

The ZIP contains the exact paper snippets, public correspondence and review
status, and the cited local Lean modules with their transitive local imports.
It includes a Lake configuration with just the selected local library targets,
the pinned dependencies and toolchain, and build instructions. Repeat
`--annotation` to include several editions or papers owned by the same manuscript
repository and citing the same Lean commit. `--repository` checks the intended
owner before writing the ZIP. Pass `--asset` for additional committed inputs
that Lean reads outside its import graph. With `--check`, Lake builds the
staged slice and Lean checks the declaration origins and axioms again. The
public correspondence carries the original build and audit results separately
from this optional release check.

For collaboration, export a reader-ready Git bundle. Give each article one
edition per bundle. The exporter builds the delivered package in a fresh
directory and checks declaration origins and axioms before creating the bundle.

```sh
.venv/bin/autoformalizer export-companion --config config.local.json \
  --annotation ANNOTATION_ID --title "Paper title" --output /tmp/paper.bundle
```

The two export commands include committed contents of in-tree path dependencies.
Each Git dependency needs a network URL and a full commit. Vendor shared local
packages or publish them at fetchable URLs before cutting the release.

For collaboration, share the bundle or a checkout with a repository companion manifest.
The dashboard opens the manuscript and correspondence from its Git commit and
renders them in the same reader and Snippet Explorer. See the
[repository companion guide](docs/REPOSITORY_COMPANION.md).
Autoformalizer archives its working annotations in local Git refs.

To tag snippets by project without editing their TeX, commit a membership
manifest in the snippet repository. The same labeled path can appear in
several projects.

```json
{
  "projects": {
    "first-project": [{"id": "lem:example", "path": "tags/lemma.tex"}],
    "second-project": [{"id": "lem:example", "path": "tags/lemma.tex"}]
  }
}
```

```sh
.venv/bin/autoformalizer snippet-projects --repository ../snippets \
  --manifest collections/projects.json --project first-project
.venv/bin/autoformalizer snippet-projects --repository ../snippets \
  --manifest collections/projects.json --snippet tags/lemma.tex
```

Use `--revision` to inspect an earlier set of project memberships.

## Contributing to the library

Open **Articles** to select a committed article, inspect its inline matches,
or request a correction to a passage. **Library** searches the compiled
declarations, including helpers with zero citations. A declaration page shows
its statement, implicit arguments, proof source, axioms, callers and article
citations. **Activity** shows work in progress and accepts clarifications for
interrupted or blocked contributions.

Open **Library → Imports & priority** to see the built-in **Snippets** and
**Black boxes** collections, the packages pinned by the published Lake manifest,
and the configured reference checkouts. Both collections live in the shared Lean
project. Snippets contain declarations with recorded article links. Black boxes
contain declarations with checked proof-only contracts. Transitive Lake packages
are listed under their own heading. A reference checkout needs a compatible Lake
dependency before its modules can be imported.

Set `"local_collections": false` in a workspace's local `library` configuration
to omit Snippets and Black boxes from import priorities and reuse suggestions.

Use **Move up** or **Move down** and **Save priority** to set the order for new
contributions and annotations. By default, Mathlib comes first when pinned,
followed by Snippets and Black boxes. Existing saved priorities retain their
order when the two collections first appear. The order breaks ties between
equally suitable declarations.

### Reviewing upstream library updates

Open **Library → Imports & priority → Library updates** and choose a Git-backed
dependency or reference checkout. **Check upstream** resolves a branch, tag,
or commit against the configured repository. The report shows the exact
candidate, its Lean toolchain, and the Lake pins it would change.

**Discover overlaps** compares the candidate with cataloged snippet and
black-box correspondences and returns unproved suggestions. The report shows
which proposed modules failed availability checks and where discovery flagged
an overlap without supplying a concrete proposal. Use **Recover saved review**
to revalidate a retained response without another model run. Select the
suggestions to investigate, then **Prepare update**. Preparation builds the existing
sources in an isolated worktree on the new pins first. Astra can make
compiler compatibility repairs and attempt the selected reuse. Direct reuse
is preferred when callers can be migrated. Compatibility wrappers document
their replacement and removal condition, and transport between representations
needs a checked Lean proof.

The service builds the candidate. A fresh reviewer uses Lean MCP lexical search
and source inspection to check each current shared annotation and integrated
black-box contract. Lake checks the reported declarations and axioms.
If the worker stops during review, **Resume preparation** reuses the verified
build and completed reviews for the same candidate and source editions.
Archived standalone evidence retains its original pins.
**Publish checked update** advances the library and creates successor
correspondences together. Publication requires the same baseline and current
annotation set that preparation checked. The previous revisions, human
decisions and saved import priorities retain their recorded scope.

**Explorer** (`/explorer`) searches the whole published library. Choose a
declaration to open a board, then follow a symbol, structure field, dependency
or caller to open a connected card. Article citations link back to their exact
correspondences. You can also open the board from a library entry. Cards on a
board share one pinned revision. Older admissions that retained only source
show that evidence and link to the current declaration when available.
The **Article statement** pane follows the selected card. Choose a linked passage
to see the author's wording and formulas, or open it in the article. A passage
matched against a different library revision shows that revision explicitly.
**Statement comments** is available in Explorer, the library entry, and the
article's Lean panel. All three share a thread for the exact declaration and
library revision. To act on a comment on a current library declaration, choose
**Use comment in a revision** to preview the affected articles or start the revision.
Explorer uses the same incremental index as Library. Publication refreshes it
before advancing the library head. To build or refresh it manually, use
**Refresh library index** on the Explorer search page or run `index-library`.

The same operations are available from the CLI.

```sh
.venv/bin/autoformalizer index-library --config config.local.json
.venv/bin/autoformalizer contribute --config config.local.json \
  --manifest collections/formalized-selections.json --selection sec:example
.venv/bin/autoformalizer revise-library --config config.local.json \
  --annotation ANNOTATION_ID --feedback "Make the hypotheses explicit in the statement" --dry-run
.venv/bin/autoformalizer continue-contribution --config config.local.json CONTRIBUTION_ID
```

Omit `--dry-run` to start the revision. Supply `--module` and `--declaration`
to revise an uncited library declaration. A contribution first tries to reuse
the existing library. When mathematics is missing, Astra works in a temporary
Git worktree with the canonical checkout's Lake cache. Changes rebuild the
library, including local modules outside the default targets. Lean's import
graph identifies potentially affected articles through intermediate modules.
Each affected article receives an independent correspondence check and axiom
audit. The service publishes the candidate and successor annotations together.
A publication checks that the committed Git blobs match the files used by Lake
and the reviewer. On dashboard startup, recovery can finish an interrupted cache
promotion or complete portable exports from a committed catalog receipt.
A retry after a competing publication rechecks against the updated library.

The shared index lives in `state_dir/library-index.sqlite`. Successive revisions
reuse records when a module's source, compiler and Lake build trace agree. The
standalone Viewer can read a ZIP export of the current revision offline.

```sh
.venv/bin/autoformalizer index-library --config config.local.json --output library.lean-index.zip
formalization-viewer /path/to/library --index library.lean-index.zip
```

The export runs the normal Lake-based index refresh and includes one SQLite
database for the exact library commit. Distribute the ZIP alongside that
checkout. The Viewer uses it for declaration search, proof links, dependencies,
and callers.

The catalog stores article editions,
correspondences, reviews, and the published head. Contribution directories hold
the frozen request, diagnostics, individual assessments and recovery journal.
Published annotations travel with the article repository under
`refs/autoformalizer/annotations/ANNOTATION_ID`. Retrieve a portable copy with
`git show refs/autoformalizer/annotations/ID:annotations/by-id/ID.json`, or use
**Export annotated article** in the reader. When transferring repositories,
include the `refs/autoformalizer/*` refspec to carry the historical snapshots.

Run `migrate-library --config config.local.json` on an installation with prior
admissions. It preserves their exact Lean sources, article passages, checks,
and review histories and can be run again. Use `--repository` to select the
historical manuscript checkout when several are registered. Historical pages identify which
evidence the original run retained. The older `run` and `revise` commands
remain available for isolated artifact workflows.

## Run

Run the bundled arithmetic example from PowerShell with this command.

```powershell
.\.venv\Scripts\autoformalizer.exe run --project examples/arithmetic/project --source examples/arithmetic/statements.json
```

To start the dashboard, open a second PowerShell window in the repository directory.

```powershell
.\.venv\Scripts\autoformalizer.exe serve --config config.local.json --port 3401
```

Open **http://127.0.0.1:3401**. The workspace menu offers **New workspace**
when the server uses a local config. Choose **Import from Git** to open a
committed Lean project, then **Library → Imports & priority** to see its libraries.

```sh
.venv/bin/autoformalizer run \
  --config config.local.json \
  --project examples/arithmetic/project \
  --source examples/arithmetic/statements.json
```

Use a Lake project with its own `lean-toolchain`. Each run receives
a source copy, excluding root Git metadata, credentials, and agent configuration.
Relative path dependencies inside that project travel with the copy. If a local
dependency uses an absolute path or points outside the project, the run reports
the dependency before starting an author. To make it portable, move the
dependency inside the project and use a relative path, or pin it through Git.
Existing `.lake/build` artifacts and clean dependency checkouts at their pinned
Git revisions are also copied into the new run's private workspace when available.
Lake checks its normal compiler, source, options and dependency traces before
reusing artifacts, and rebuilds changed modules. Copies never share writable
hard links; configuration caches are regenerated in the new location. Unsupported
or unavailable caches fall back to normal Lake/Mathlib preparation, with the
reason recorded in the run's `cache.local.json`. Cache reuse does not inherit
mathematical review or human approval. No mathematical repository is edited or
automatically committed by this tool.

`--source` reads UTF-8 Markdown or TeX with its original line endings. A native snippet uses the stable
`%label:"..."` in its leading comment header. Other TeX files use their sole
`\label{...}` if present or the filename stem. Repeat the flag
for several files. For explicit labels or several statements in one file, use:

```json
{
  "statements": [
    {"id": "lem:example", "text": "The exact human-written statement and context."}
  ]
}
```

Include the definitions and context needed to interpret the statements. The
matcher preserves these ids and can map one statement to several declarations.
For new reviews it also supplies an exact source excerpt for each mapping when
it can identify a specific passage. The application checks that a nonempty
excerpt occurs exactly once in the original source; this checks the anchor,
not the mathematical correctness of the model's correspondence judgment.
Older reports and mappings without a suitable excerpt remain source-level.
If the reviewer quotes a passage that occurs more than once, the run keeps the
source-level mapping and the original quotation in the raw reviewer response.

An entire snippet containing only exposition or section inclusions can be
explicitly classified by the fresh matcher in `context_only`, with its source id
and a reason. Every record must still be accounted for. Mathematical assertions
need declaration matches; black-box and bridge contracts cannot be classified
as context. When the fresh matcher classifies every record as exposition, the run
finishes with status `context_only` and retains the report and reasons. The dashboard
shows that an axiom audit and human proof review do not apply to that run.

Run state defaults to `~/.local/state/autoformalizer`, including `catalog.sqlite`.
The command prints the run directory and stage transitions. To inspect or resume:

```sh
.venv/bin/autoformalizer status /path/to/run
.venv/bin/autoformalizer resume /path/to/run
```

`status` checks the worker lock and reports the age of the latest agent output.
For a cataloged proof it also reads the latest human decision, or reports
`unavailable` if the catalog cannot be read. Ctrl-C, Ctrl-Break on Windows,
or SIGTERM on Unix stops the active subprocess tree and retains work.
When a managed command exits, the runner also stops its remaining helpers.
Resume starts from those files and feedback. Matching always gets a fresh
independent session.

### Worker memory limits on Linux

For a workstation with a systemd user manager, put `lean-worker.local.json` in
the configured state directory. Set the RAM budget in MiB and use the absolute
path to the environment that has Autoformalizer and the pinned Lean MCP tools
installed.

```json
{
  "memory_mib": 16384,
  "mcp_python": "/path/to/autoformalizer/.venv/bin/python"
}
```

Autoformalizer starts agent sessions, Lake builds, axiom checks, and Lean index
extraction one at a time in the user's shared worker slice. The slice has a RAM
cap and a 512 MiB swap cap. The dashboard stays outside the slice, and Lean MCP
handles one tool call at a time. An out-of-memory kill stops the current
operation with a diagnostic in its log. Resume the existing run or contribution
from its retained files. Changes to the policy apply to the next worker,
including workers for runs created before the policy existed.

Protected workers also bound Lake's cached diagnostic replay. When a generated
trace exceeds 1 MiB and uses a recognized Lake format, Autoformalizer archives
the complete trace under `lake-trace-archives` in the state directory and clears
its cached diagnostic array. The trace's build inputs, outputs, and timestamp
stay available to Lake. This applies to standard project and dependency build
caches before protected work and after successful commands.

After admission, the run removes generated `.lake/build` output from its
project and from pinned Git dependency checkouts. It keeps the Lean sources,
dependency checkouts and pins, and all verification and review records.
Unfinished runs keep their caches for resume. Set `"keep_completed_cache": true`
in the config when starting a run that should retain its build output. Explorer
preparation rebuilds missing output and removes it again after indexing, unless
the run is configured to keep it. For a cold Mathlib project, `lake exe cache get`
can fetch precompiled dependencies before rebuilding.

For older completed runs, preview and then remove eligible build output with:

```sh
.venv/bin/autoformalizer prune-cache --dry-run /path/to/run /path/to/another-run
.venv/bin/autoformalizer prune-cache /path/to/run /path/to/another-run
```

Explicit pruning applies even to completed runs configured to keep their caches.
It skips unfinished runs and refuses runs whose worker lock is held. Run it
after any manual Lean or Lake work in those directories has stopped.

By default there is no overall agent timeout, build timeout, or round ceiling.
`agent_timeout_seconds`, `build_timeout_seconds`, and `max_rounds` are explicit
operator controls; `0` disables each limit. An explicit round ceiling is lifetime
for that run and is not reset by resume. Lean MCP retains its own ordinary tool
timeouts. Provider/tool failures are reported with retained logs and can be
resumed; this application does not rewrite itself in response to an error.

## Revising an artifact and its downstream uses

Start with the artifact ID from the dashboard and the integrated Lake project
containing its callers. Preview the scope for that checkout:

```sh
.venv/bin/autoformalizer revise ARTIFACT_ID --config config.local.json \
  --project /path/to/integrated-project --dry-run
```

Remove `--dry-run` to run the revision. The author receives open whole-artifact
and source/declaration change requests. Use `--feedback "…"` to add a correction
or `--feedback-file /path/to/correspondence.json` to use a saved matcher report.
A dashboard **Request changes** supplies feedback for the next CLI revision.

The preview starts from the predecessor's matched local modules, reads Lean
import headers, and follows direct and transitive callers, including through
helpers with no catalog record. Records sharing a matched module can appear in
the preview. After the author edits an existing matched module, its actual file
changes determine the review scope. An edit elsewhere can bring additional
records into scope. If the toolchain cannot read import headers, or a build
configuration or other non-Lean input changes, the workflow checks all catalog
records represented by local modules in the checkout when the revision starts.
Use a combined checkout for work spanning sections. Projects outside that
checkout are outside the search. The preview lists missing or differing matched
files for each candidate. Each predecessor selected for admission must have its
admitted local modules in the starting checkout.

The author repairs definitions, theorem statements and proofs together in one
private copy. Lake builds the default targets and affected matched modules.
Each affected artifact gets a fresh matcher against its original source records
and an axiom audit on the same project. A failed downstream check returns
feedback to the author or blocks the revision for source clarification.

All successors enter the catalog in one transaction. Each has its own dashboard
run, a link to its predecessor and a pending human review. Earlier evidence and
reviews stay on their original versions. The main revision run links the downstream
results and lists the edited files. Use its `project/` as the integrated baseline
for later formalizations. The input checkout stays available at its original version.
Use the ordinary `status` and `resume` commands with the main revision run.

## Proof-only results and definition bridges

A **black box** is a proved library result without an attached article snippet
or prose proof. Its exact theorem contract is retained separately from article
text. It goes through the same Astra author, fresh independent matcher, Lake
build and transitive declaration axiom audit. Missing proofs, `sorry`, assumed
conclusions and extra axioms are not acceptable black boxes. Human approval
remains separate and initially pending.

Create a JSON request, for example:

```json
{
  "obligations": [
    {
      "id": "blackbox:naturalIdentity",
      "kind": "black_box",
      "statement": "For every natural number n, n = n."
    }
  ]
}
```

```sh
.venv/bin/autoformalizer run --config config.local.json \
  --project /path/to/lean-project --obligation /path/to/obligations.json
```

`--obligation` and `--source` are repeatable and may be combined. Their ids must
be unique across the request. Proof-only contracts are labeled separately in
the dashboard and exports; they are not expanded into the article. The results
remain ordinary Lean modules, reusable through the resulting project and Lake.

A **verified bridge** is a Lean proof relating the actual definitions in our
library and another Lean library. For predicates this may be an iff; for
different representations it may be conversions with round-trip proofs or an
equivalence. Specializations belong in the theorem's hypotheses and type. For
example, our manifold definition can be compared with another library's
manifolds specialized to the real field, smooth regularity, a fixed finite
dimension, no boundary, and the required separation/countability conditions.
The bridge must preserve the topology and smooth structure and establish the
requested agreement of smooth maps. A one-way embedding supports only its
proved direction; it is not an unrestricted equivalence. Proved bridges can
then transport external results to our preferred definitions.

This mechanism is library-independent, including Mathlib and other Lean
libraries. Register any reference library by adding a `reference_libraries`
mapping in the ignored machine-local configuration, for example
`"other-geometry": "/path/to/other-geometry"`. Multiple registrations are allowed;
Tau Ceti is one possible reference, not a special integration.
Registration is read-only and does not install or import it into our projects.
To compare every currently cataloged source/version, including its review status:

```sh
.venv/bin/autoformalizer discover-bridges --config config.local.json \
  --library other-geometry --project /path/to/current-lean-project
```

This runs a read-only agent with the retained source text, artifact definitions,
and external library. It records exact source hashes, revision and toolchain in
external runtime state under `discoveries/`. The report accounts for every
catalog source/version and distinguishes proposed equivalences, embeddings,
restrictions, related concepts and scoped negative searches. Module presence
and coverage are checked mechanically; declaration correspondence is only a
model suggestion at this stage. Newly added catalog artifacts need a new scan.
You can run the command from a background service.

`candidates.json` is explicitly **unproved**, outside the artifact catalog and
human review. Convert a concrete candidate to a proof request with:

```sh
.venv/bin/autoformalizer bridge-request /path/to/discovery CANDIDATE_ID \
  > /path/to/bridge-obligation.json
.venv/bin/autoformalizer run --config config.local.json \
  --project /path/to/compatible-lean-project --obligation /path/to/bridge-obligation.json
```

A bridge contract has `kind: "bridge"`, an exact `statement`, and two endpoints.
Both name a `module` and a `declaration`. The external endpoint also names the
registered `library` and its `revision`. Generated requests include
`files_sha256`, a digest of the captured Lean sources and Lake configuration.
The run checks both values, so an edit can invalidate a request even when the
Git commit stays the same. Older Git requests with only a commit require the
captured sources to match that commit. For a non-Git project the revision is
already the source digest. Local definitions remain the
public API. The author must prove the stated conversion, inverse and operation
laws against the actual endpoints, pin dependencies through Lake, and retain
the requested toolchain. Incompatible revisions are obstacles, not permission
to silently upgrade or replace definitions. A fresh matcher checks the bridge
contract; compilation, transitive axioms and human review retain their usual
separate meanings. The independent Lean audit also imports both endpoint modules
and checks that the named definitions actually exist in the compiled environment.
These endpoint checks supplement the proof and model review; they do not establish
equivalence on their own. Reference changes invalidate the frozen request. Related
concepts without a concrete transport contract cannot be exported as bridges.

Before bridging to another library, align the Lean toolchain and exact Mathlib
revision in an isolated copy, then build the existing library unchanged. A
version difference is initially a compatibility check, not a mathematical
obstacle. Bridge creation, resume and admission check that the toolchain and
manifest's exact Mathlib Git revision agree with the reference. Discovery can
still inspect libraries with different baselines. These checks establish pin
agreement; the subsequent build establishes compilation. Make only the
compatibility repairs the compiler actually requires,
and retain the original approved definitions and source text for comparison.
Recheck the affected declarations and axioms on the shared baseline before
starting the new bridge proofs. Old artifacts and their approvals continue to
describe their original pinned versions; an upgrade does not rewrite them.

## Dashboard

```sh
.venv/bin/autoformalizer serve --config config.local.json --port 3401
```

**Snippets** shows how each saved paper is assembled from tagged sources.
The expandable tree follows TeX inputs and includes in reading order.
Search by title or source label, then choose a snippet to open the full
paper at that passage.

Saved, self-contained editions appear as read-only local entries. Register
an edition in `article-editions/<slug>.local.json` under the
dashboard state directory. The registration specifies `article` (the root
source ID), `title`, `matched` (the number of matched passages), `file` (the HTML
path relative to the state directory), and `sha256` (the HTML digest). The
dashboard serves the checked HTML in an isolated page and shows human review
as pending. For editions generated with the Article & Lean reader and its
embedded correspondence, set `explorer.workspace` to the dashboard workspace
name and `explorer.revision` to the exact Lean commit. The served edition
then links matched declarations to that revision in Explorer. The saved HTML
stays usable offline.

The **Article & Lean** view expands `\input{...}` and `\include{...}` from
retained source records into one scrolling article. It resolves original source
IDs and their colon-to-underscore TeX names, with an optional `.tex` suffix;
it never opens paths named by TeX. Missing, ambiguous, and recursive inputs are
shown explicitly. Unreferenced sources follow the article. Each passage keeps
its source label and an **Exact original source** view of the unchanged text.

MathJax 3.2.2 is bundled locally for inline and display mathematics, including
`equation`, `align`, `gather`, `multline` (and their starred forms), and `displaymath`
environments. The dashboard bundles presentation definitions from the snippets'
`code/preambles/mathpreamble.tex`, including `\li` → `i`, `\CC`, `\into`, and
`\grad`. This is a bundled compatibility set, not a live read of external preambles;
the font-dependent `\gentime` / `\ClockLogo` command is unsupported.
Frozen document preambles can add ordinary `\newcommand` definitions (including
numbered arguments) and `\DeclareMathOperator` definitions. These take precedence
within that article, with a fresh MathJax parser on each article render so
definitions cannot leak between runs. Unsupported definitions produce a notice.
Document setup is excluded from the reading columns and retained in the collapsed
**Document setup & exact source** panel. Full documents retain their body and
frozen snippet inclusions. Original sources and proof artifacts are unchanged.
A small presentation layer recognizes section and paragraph headings, emphasis,
citations, and source references. Nested snippets retain their parent grouping
and navigation; equations and continuation passages use compact headings.
Extracted equations stay between their introducing text and continuation, with
their own exact-source controls and original correspondence associations.
References to equations in frozen surrounding context open that equation in the
notation guide without adding a proof target.
Article headings follow the source's section and subsection order, including
appendix lettering. Definitions, theorems, lemmas, figures, and other numbered
items share a `section.subsection.item` sequence in article views. The
subsection is `0` before the first subsection. Snippet Explorer displays SVG
previews with HTML captions and links to numbered figures and subfigures. The
run reader shows figure captions alongside its exact-source controls.
Formula errors are also counted in that notice. Unsupported commands remain
visible, and exact retained source text is unchanged.

An optional run-local `reader-context.local.json` supplies reading aids without
changing the proof request. It identifies the exact sources with `sources_sha256`
(the canonical JSON digest), and contains `documents` with `name`, `role`, `text`,
and `sha256`. Each document must match its hash in the run's `initial_project`
snapshot; a later working-copy edit is never substituted. Roles are
`math_preamble` (article-scoped definitions), `notation` (collapsed exact context),
and `bibliography` (readable citations and a reference list). Optional `notes`
are explicitly labeled reader summaries. Invalid context is rejected with a
notice. No paths from the manifest or TeX are followed, and these reading aids
do not add proof targets, correspondence judgments, or human approval.

The correspondence margin shows matched declarations or the reviewer's explicit
context-only classification. Hover or focus a
source's Lean links to highlight the associated declaration, or click to inspect
it. Each declaration card shows the model's explanation alongside its Lean
statement. Inspect the statement and the definitions it uses to check a claim;
an unlinked passage may be covered by a broader declaration, and the presence
or absence of a link does not itself establish coverage. New matcher reports
are asked to map each substantive conclusion separately, including multiple
passages to the same declaration. Matcher-provided exact passage excerpts can also receive inline links when
they do not split TeX tokens; older source-level reports never acquire inferred
word mappings. **Review & context** retains the model explanation and any exact
passage excerpt. A conservative textual recognizer removes comments and hides
theorem proofs for display; definitions keep their bodies. Namespace and enclosing
variables remain available as context, and **Exact full module** preserves all
original syntax. Unsupported or ambiguous declaration syntax explicitly falls
back to full-source inspection. Excerpts are display aids, not Lean parsing or
new mathematical validation; working copies may differ from retained reviews.
In compact Lean excerpts, underlined names can be clicked to explore matching
declarations in the same stored project (or the current working copy for an
active run). Multiple text matches are presented as choices, and the full file
is available from the explorer. This is a conservative text lookup, not Lean
name resolution: shadowing, generated declarations, dependencies outside the
stored project, and unsupported syntax may require inspecting the full source.

In a retained run's **Article & Lean** or **Run review** tab, highlight part of a snippet and
click **Find Lean for selection**. The search sends the highlighted text, its
retained source snippet, and a shortlist of Lean declarations to the run's
configured Codex executable. Each suggestion displays the Lean statement and
the model's explanation. It can find declarations beyond the snippet's
existing links, even without a prepared Explorer index. An available index
adds compiler-resolved declarations to the search. Suggestions are for
inspection and remain separate from recorded correspondence and reviews.
The search defaults to GPT-6.2 Sol with low reasoning effort. Set
`search_model` in the run configuration to choose another model.

The **Run review** tab opens one retained snippet and matched Lean declaration.
In a library installation, **Explore in library** opens the shared Explorer.
The source window follows the selected card when a passage annotation is available.
It labels secondary model annotations and retains the selected statement’s passage
when a dependency has no annotation in that source. The full source remains
accessible through **View in article** and **Exact snippet and correspondence**.
Click a symbol in a type or definition to open its declaration on the
scrollable **Definition board**. Each declaration has one card, connected to each parent from which you open it. Open
another term from the same card to compare branches, or open **Components** to
inspect constructors, structure fields and implicit instances. Drag headings
to arrange the cards, or focus a heading and move it with the arrow keys.
Click a bound variable to inspect its type. **Back to statement** returns to
the root with the branches still open. Choosing a different snippet–statement
pair starts a new board. This archived run board omits theorem proof bodies and marks the edge of its
index. It indexes up to two consecutive levels of external library dependencies
and up to 1,200 declarations (always including all matched roots).

Standalone run installations also expose **Prepare explorer index** to rebuild
the original artifact board with the run's configured Lake. The button reports
progress and errors. Library installations use **Explorer** for navigation and
keep these original artifact indices as historical evidence.

You can also prepare an index from the command line:

```sh
autoformalizer prepare-explorer /path/to/run
```

When an example uses its own formula for a general construction, its card
can include a **Specializes** link. Open **Lean-checked equality** to inspect
the parameters and hypotheses. To supply a link, place a trusted
`explorer-specializations.lean` in the run directory with first line
`-- artifact: <artifact ID>` and a theorem in the `ExplorerSpecializations`
namespace. Its conclusion must equate applications of the specific and general
imported declarations. Preparing the index compiles this supplemental proof,
checks its axioms, and indexes both endpoints. The artifact retains its original
Lean source and review history.

The command checks the project files against the admitted build and publishes
the index atomically in the external run directory. Pair review also works
with the frozen source preview before indexing. The checkbox on a matched card records approval of that exact snippet and declaration.
Unchecking it reopens the correspondence. A component without a matched snippet
has a separate checkbox for review of the declaration within the artifact.
The library default follows the compiler-resolved module in the pinned Lake
package. Mathlib starts checked and Tau Ceti starts provisionally approved
with a mixed checkbox. A manual decision overrides either default. Library
defaults do not create human review records. **Review history and change requests**
retains named decisions and notes. **Next unreviewed pair** includes provisional
pairs. Whole-artifact approval has its own control.

Existing artifacts can have optional finer presentation annotations in their
external run directory's `fine-correspondence.json`. The envelope is
`{"artifact":"<exact catalog artifact ID>","report":{"matches":[...]},"provenance":{...}}`.
Each match contains `source_id`, `module`, `declaration`, `source_excerpt`, and
`explanation`. Every excerpt must occur exactly once in that artifact's retained
source, and every source/module/declaration tuple must already occur in its
original correspondence and have retained axiom evidence. These checks validate
anchors and identities, not the annotation's mathematical judgment. The dashboard
labels this as a secondary model annotation, outside the original human approval.
Uncovered original mappings remain visible. Invalid, stale, linked, or oversized
annotation files produce a warning and fall back to the original mappings.
Annotations affect the article display only. Artifact downloads include the
original correspondence and the human decisions recorded in the catalog.

Open **http://127.0.0.1:3401**. The local dashboard lists runs, shows original
statements beside the independent model's declaration mappings, displays Lean
source, and lets you inspect round-by-round verification evidence and logs.
It checks for changes five seconds after each refresh completes and checks the
actual worker lock, so a retained stage does not imply a worker is still running.
Unchanged runs use a small change response instead of downloading the full
article and evidence again. Status, log and human-review updates preserve the
article's open panels and typeset mathematics unless its content changes.
Lean previews load as their cards approach the viewport or when you follow a
correspondence link. Declarations share requests by module; exact full modules
load when expanded. Static assets use browser cache validation, while run data
continues to use uncached HTTP responses.

Completed runs display the exact Lean files saved in the catalog. The artifact
download includes the sources, project, matching report, verification evidence,
provenance, and recorded human decisions. Active runs display their working copy.
New artifacts retain the source path Lean resolved for each matched module,
including modules under a custom Lake `srcDir`. The dashboard uses that path
when linking a declaration to a saved file.
Human review is read from the catalog, separately from compiler and model checks.

The dashboard binds only to loopback and needs no frontend packages or build step.
For a stored artifact, use the human review form below the article to approve
it or request changes. Submitting the form saves your decision, name, and note
in the catalog. The dashboard uses only `state_dir` and `database` from the
configuration and can display results on a machine without the model or Lean
tools. Start or resume formalizations with the CLI.
Lean previews are bounded to 512 KiB and logs show their last 64 KiB. Full evidence
remains in the run directory. Closing the page does not stop the dashboard;
Ctrl-C in the server terminal does.

## Generating SVGs from TikZ snippets

Write new figures and diagrams as TikZ in the snippets checkout. With Tectonic
and Poppler's `pdftocairo` on `PATH`, run the renderer after editing a snippet.

```sh
autoformalizer render-figures --root ../snippets tags/fig_example.tex
```

`tags/fig_example.tex` produces `tags/figures/example.svg`, and
`tags/dig_example.tex` produces `tags/diagrams/example.svg`. Commit the SVG
alongside its TeX. Snippet Explorer displays it from the pinned article revision
with captions rendered from the TeX as HTML. Exact source is available through
Article tools. Regenerate previews with baked-in captions to display them in the
reader. Omit the file arguments to scan both types of snippets.

For a local preview of an already published edition, place the generated SVG in
the workspace state directory at
`figure-previews/<article commit>/<exact TeX SHA-256>.svg`. The reader uses it
when the pinned edition has no committed preview.
Snippets may contain `tikzpicture`, `tikzcd`, or inline `\tikz`, including
pictures inside `figure` and `subfigure` environments.

Add `--preamble path/to/figure-macros.tex` for extra packages, styles, or macros.
Repeat the flag to load several preamble fragments in order. Paths are relative
to the snippets checkout. The build uses temporary copies of the snippet and
those fragments, and Tectonic can fetch its TeX packages on the first build.

The SVG records a fingerprint of the TeX, preamble fragments, and renderer
template. Unchanged SVGs are reused even with the rendering tools absent.
Existing SVGs without a fingerprint are kept. Use `--force` with a specific
snippet to rebuild one, including after switching TeX toolchains. A failed
build leaves the previous SVG available.

## Database and human review

The SQLite catalog stores each artifact's exact source text, project files
(UTF-8 or base64), content hashes, compiler and axiom evidence, and provenance.
The complete matcher report is stored once as JSON in `artifacts.correspondence`.
Each new artifact starts with `human_review = 'pending'`. The `human_reviews`
table records reviewers' decisions. Admission to an external mathematical
repository is a separate decision.

The read-only `matches` view uses SQLite's JSON and window functions to expose
one row per artifact, source, module, and declaration. When several passages
from one source map to the same declaration in a module, the view
returns the first explanation. The JSON report and the artifact export retain
every passage and explanation. This example finds artifacts that reference a
particular declaration.

```sql
SELECT artifact_id, source_id, module, explanation
FROM matches
WHERE declaration = 'Formalization.nat_add_zero';
```

Version 1 catalogs remain readable. The next successful write upgrades a
catalog to version 2 in the same transaction by replacing its `matches` table
with the view. The upgrade checks that the stored reports reproduce every
legacy row. If a row differs, the write rolls back and reports the affected
mapping. Read-only operations such as `export` leave the schema in place.

When another run verifies the same artifact, the catalog retains both runs under
the same artifact ID. `export` uses the latest evidence by default. Pass
`--run-id` to select a run listed in `verification_runs`. Human decisions stay
with the artifact.

```sh
.venv/bin/autoformalizer export --database /path/to/catalog.sqlite ARTIFACT_ID
.venv/bin/autoformalizer review --database /path/to/catalog.sqlite ARTIFACT_ID \
  --decision approve --reviewer "Reviewer name" --note "What was checked"
```

Export opens an existing catalog read-only and reports a missing database path.
The export is a self-contained `autoformalizer.artifact.v1` JSON document for
use in other tools. Use a dedicated Autoformalizer catalog for admissions and reviews.

## Tests and limits

```sh
python3 -B -m unittest discover -s tests -v
AUTOFORMALIZER_TEST_LAKE=/path/to/lake \
  python3 -B -m unittest discover -s tests -v
```

The second command includes real Lean compilation and axiom checks. Tests cover
incomplete correspondence, extra axioms, `sorry`, changed evidence, source
preservation, independent matching, revision feedback, and database admission.
Set `AUTOFORMALIZER_TEST_MCP` as well to check the pinned local language server
on a valid Lean file and a file with a type error. In PowerShell, run the suite
with both tools enabled.

```powershell
$env:AUTOFORMALIZER_TEST_LAKE = (Get-Command lake.exe).Source
$env:AUTOFORMALIZER_TEST_MCP = (Resolve-Path .venv/Scripts/lean-lsp-mcp.exe).Path
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

The CI matrix runs this suite on Windows, Linux, and macOS with the example's
pinned Lean toolchain. Agent responses in these tests come from fixtures.
Tests that create Windows symbolic links require permission to create them.
Directory-junction and ordinary file-copy checks also run on standard accounts.
Set `AUTOFORMALIZER_TEST_ROOT` to an existing writable directory outside Git if
your default temporary directory is restricted or belongs to a repository.
GitHub Actions runs the full suite with Python 3.11, Node, and Lean 4.37.0-rc1
on pushes and pull requests. These tests use fixture agent responses.

Use a trusted Lean toolchain and project configuration. Lean metaprograms and
project build scripts can execute code.

## Licensing

Autoformalizer is copyright Jeff Hicks and distributed under Apache-2.0.
Formalization libraries are distributed separately with their own licenses and
attribution. [License](LICENSE) · [Notices](NOTICE)
