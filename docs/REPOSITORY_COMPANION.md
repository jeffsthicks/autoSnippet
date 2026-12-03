# Repository companions

Give readers the published formalization library and the [Viewer installation instructions](../README.md#read-a-paper). For offline installation, you can also supply a Viewer wheel. The following example uses a wheel and a library distributed as a Git bundle.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index ./formalization_viewer-0.1.1-py3-none-any.whl
git clone ./paper.bundle paper
.venv/bin/formalization-viewer ./paper
```

For another checkout, pass its root directory:

```sh
.venv/bin/formalization-viewer /path/to/project
```

Open the printed localhost address. Snippet Explorer lists the papers and their
passages. Each published Lean link opens its source and the corresponding
Explorer entry. Readers need Git and Python 3.11+ on Linux, macOS, or Windows.
For an offline Windows installation, run
`.venv\Scripts\python -m pip install --no-index .\formalization_viewer-0.1.1-py3-none-any.whl`.
Reading works offline and requires no Lean installation, model credentials or
catalog from the author's machine. Run `lake build` in the project to check the
code independently. That step uses the project's pinned dependencies.

To include the checkout in a dashboard that already has multiple workspaces,
add an entry to its local dashboard configuration:

```json
{
  "workspaces": {
    "Example library": {"repository": "../example-library", "slug": "example"}
  }
}
```

Paths in this configuration are relative to the configuration file. The
dashboard opens the current Git commit when it starts. Restart after checking
out another revision. The companion view is read only.

Git imports and newly registered checkouts automatically include a committed companion.
In an existing editing workspace for the same project, set
`"repository_companion": true` inside the `library` object. The published
editions appear alongside local annotation and contribution work.

## Format

Commit an `autoformalizer.json` at the root of the project:

```json
{
  "format": "autoformalizer.repository.v1",
  "name": "example-paper",
  "title": "Example paper",
  "articles": [
    {"manifest": "notes/paper/manifest.json", "correspondence": "correspondence/paper.json"},
    {"manifest": "notes/background/manifest.json"}
  ]
}
```

Each article manifest uses the usual `id` and `sources` fields. Every source
has a stable `id`, a TeX `path`, and the `sha256` of that file's exact bytes.
Include the root passage and the files it includes. For a selection with a distinct
article ID, list its labeled passages in reading order. A manifest alone provides
a prose reader for an article with no checked Lean links.

The optional correspondence file uses format
`autoformalizer.repository-correspondence.v1` and contains:

| Field | Contents |
| --- | --- |
| `article` | The root ID from the article manifest. |
| `sources` | A map from every passage ID to its SHA-256. |
| `build_inputs` | A map of repository paths to SHA-256, covering the checked Lean sources, Lake files, and toolchain pin. |
| `modules` | A map from each cited Lean module to an object with `path`, `sha256`, and optional `package`. |
| `correspondence` | The checked report with `verdict`, `summary`, `matches`, `context_only`, `unmatched`, and optional `coverage_notes`. Each match has `source_id`, `module`, `declaration`, `explanation`, and optionally an exact `source_excerpt`. |
| `verification` | Published `build.passed` and `axioms.passed` results, with `axioms.axioms` and `axioms.declaration_modules` for each declaration. |
| `human_review` | Optional status, defaulting to `pending`. The other values are `approve` and `request_changes`. |

Use committed regular files and repository-relative paths. For cited upstream
modules, a pinned source snapshot and its license let readers inspect Lean
offline. Record the upstream URL and commit alongside those files. Include
only the source needed for the paper.

For a new edition, update the TeX manifest, check correspondence against the
new sources, and update the published report and hashes together. The dashboard
checks that the committed files match the report's hashes. It displays the
publisher's build, axiom, and human review results. Opening a companion does
not rerun those checks.


## Produce and validate a distribution

| Deliverable | Producer | Consumer |
| --- | --- | --- |
| Repository companion v1 | `export-companion --config CONFIG --annotation ID --output paper.bundle` | `git clone paper.bundle paper`, then `formalization-viewer paper` |
| Scoped release ZIP v1 | `export-release --config CONFIG --annotation ID --output paper.zip --check` | Unpack and build the included `lean/` package |
| Lake library | Commit Lake files and Lean sources, then tag the release | Require the package at that Git revision |
| Catalog artifact v1 | `export --database DB ID` | JSON consumers integrating catalog evidence |

Run `formalization-viewer paper --check` against the commit you
intend to share. It checks the same files and reports the same errors as the
reader. Run it again in a fresh clone when verifying a bundle. The offline
validator verifies the publisher's evidence and hashes. A new compilation or
model assessment is a separate operation.

For checked articles, `build_inputs` includes the root `lean-toolchain`, Lake
configuration, committed dependency manifest, and local Lean inputs. Cited
modules can live at the repository root or below a Lake source directory.
Upstream source snapshots can be recorded separately from the files supplied
to Lake. Each checked input and cited module requires a lowercase SHA-256 hash.
An article without correspondence only needs its passage manifest.

The ZIP format has a root `release.json` with format
`autoformalizer.release.v1`, the library name and commit, local module paths
(relative to `lean/`), cited modules, argument arrays for build commands,
correspondence member paths, and the optional bundle axiom audit. Each
`autoformalizer.release-correspondence.v1` record identifies the article,
its exact UTF-8 source members and hashes, the original library revision,
the correspondence, matcher metadata, verification, and human review status.
A ZIP can hold several versions of the same article. A companion displays one
edition per article ID. Use a new format identifier for incompatible changes.
Readers can ignore additional optional fields.
