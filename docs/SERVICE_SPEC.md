# Autoformalizer service specification

The service produces two things a mathematician can use independently. The **Lean library** is an ordinary Lake project that another project can import. An **annotated article** preserves the author's mathematics in reading order and connects each claim to the precise version of the library that justifies it. Many articles can cite the same theorem. A library definition or theorem can exist before any article cites it.

## What the dashboard shows

**Articles** and **Library** are the two primary destinations. **Activity** is a secondary view for following a contribution, reading a failure, or resuming interrupted work. Every published passage and declaration has a shareable, versioned link that opens directly from a fresh browser session.

### Articles

The index lists articles by title, with their sections, formalization coverage and human review status. Opening an article shows the mathematics in paper order. The reader expands included snippets and equations in place, renders the article's notation, and makes the exact labeled source available beside the rendered text.

Clicking an underlined claim or formula opens its Lean statement beside the passage. When several declarations justify it, the reader can inspect each one. The panel shows the mathematical type of each central object, the hypotheses and conclusion, the matcher's explanation, and links to definitions, proof, and full module. For an application of a general theorem, the explanation identifies the specialization and how the hypotheses are met. When the evidence supports only a link to a whole snippet, the reader labels it at that scope.

A reviewer can approve a passage–declaration correspondence, request a specific correction, or review the whole article annotation. The article identifies matched claims, exposition, and outstanding claims. A partially formalized section remains readable with its gaps visible. Selecting new text can suggest declarations for inspection. A suggestion becomes a published correspondence through the matching and verification workflow.

### Library

The library opens at its current published revision. A reader can browse by module or namespace and search by declaration name, including results with zero article citations. Each result identifies its kind, mathematical statement, defining module and package. Opening a symbol in the statement leads to its definition at the displayed revision. The reader can inspect implicit arguments, structure fields, proof source, and the axioms used.

A declaration page answers two distinct questions. **Used by Lean declarations** shows compiler-resolved dependencies and callers. **Cited in articles** shows the passages mapped to this declaration, grouped by article and pinned revision. Selecting a citation opens the article at the relevant passage. From an older declaration page, the reader can inspect the current library version or see that the declaration was renamed or removed when that history is known.

## What gets versioned

| Record | What identifies it and what it contains |
| --- | --- |
| Library revision | A Git commit with the Lean sources, toolchain and Lake dependency pins. A declaration is located by package, defining module and fully qualified name at that revision. |
| Article edition | The source repository and commit, article or section ID, ordered source files, stable passage labels, exact text and hashes. The service reads the external mathematical inputs. Corrections to the written mathematics arrive as a new source edition. |
| Article annotation | A portable record tying one article edition to one library revision. It contains the passage–declaration pairs, exact excerpts where available, explanations, context-only decisions and verification evidence. The catalog indexes each pair in both directions. The exported record travels with the article. |
| Evidence and reviews | Build targets and results, declaration origins and transitive axiom reports, the independent matcher's judgment, and explicit human decisions with reviewer, scope, version and note. The catalog retains prior decisions and successor links. |

The library owns the Lean code added through formalization. Articles refer to it by revision and declaration. The active library has one reusable Lake build cache and one shared declaration index. Adding an article that reuses existing mathematics adds annotation records and reverse links. A change to Lean code refreshes affected modules in the shared build and index. Historical pages resolve their pinned Git sources and retained evidence after the active cache advances. Runtime logs, locks and generated caches live outside the software repository.

One library can serve several named manuscript repositories. A manuscript selection
and its passage labels belong to its repository. A library revision can produce
successors in several repositories, with each portable annotation archived in the
checkout holding its pinned source edition. A release groups annotations from
one manuscript repository at one Lean commit and includes the cited local Lean
modules and their imports with scoped Lake targets.

## Adding mathematics

1. A contributor selects a committed article or section. The service freezes the exact passages and identifies the library revision against which work begins.
2. The agent searches the library for existing definitions and theorems. If they suffice, it proposes article links against that commit. Otherwise Astra adds the missing mathematics to the library, choosing the proof strategy, helper lemmas and organization using Lean LSP MCP and Lake.
3. The prover writes the intended exported statement early and compares its inputs and conclusions with the source. For a family this includes the parameter spaces and any agreement prescribed on a subset. Clear public signatures help readers compare both sides. When existing declarations suffice, the reviewer explains how they imply the claim and may suggest a clearer corollary. A missing mathematical implication warrants revision.
4. Lake builds the candidate. A fresh agent compares the finished Lean with the original mathematics, accounts for each passage and requests revisions if the correspondence or statement is inadequate. An ambiguity that requires a mathematical decision goes back to the contributor with the exact passage and question. Lean checks the defining modules and audits the transitive axioms of the matched declarations. The current allowed axioms are `propext`, `Classical.choice` and `Quot.sound`. A proof depending on `sorryAx` or an extra axiom fails the audit.
5. An article or section qualifies for publication as fully matched when the build and audits pass, the independent matcher accounts for every substantive claim, and each context-only passage has a recorded reason. Publication records the annotation and, when Lean changed, the checked library revision. The display reports the build, axiom audit, model correspondence and human decision separately. A new correspondence starts **unreviewed**. A citation to a trusted dependency still requires its own correspondence judgment.

## Revising mathematics

A revision can start from a passage, a correspondence, or a library declaration. The contributor identifies the problem against the displayed version. A request such as “this proof link points to the wrong theorem” can produce a new annotation against the same library commit.

When Lean changes, the service shows which modules and annotated passages may be affected. It follows transitive Lean dependencies, including uncited helpers, and reverse article links. It recomputes the scope from the actual edit and widens it when dependency information is incomplete. The agent repairs affected callers and Lake rebuilds them. A fresh matcher checks the requested article first. Once its correspondence and axiom checks pass, the service reviews each affected downstream article on the same candidate. Returning reviewers receive the previous independent assessment for that article edition and the files changed since its review. Each reviewer checks the current Lean against the exact source and returns a complete assessment.

The library revision and its affected successor annotations become current together after their checks pass. A failed or interrupted revision keeps its diagnostics and leaves the last published versions available. A retry can resume safely. If another contribution advances the library in the meantime, the candidate must be checked against the new baseline before publication. An older link always opens the version originally cited. Unaffected articles can keep citing that commit. A changed correspondence starts unreviewed and links back to the earlier version and its decisions.

## Acceptance examples

| A reviewer does this | The service passes when |
| --- | --- |
| Opens a section of a paper and clicks a formula linked to two declarations | The formula appears at its place in the expanded article. Each link opens the corresponding pinned Lean statement and its own explanation. |
| Opens the library directly and searches for an uncited helper | The helper is discoverable, its definition and callers are inspectable, and its article citation list is empty. |
| Adds a second article using an existing theorem | Both passages point to one declaration at one library commit. Its citation list reaches both articles. Each correspondence has its own review. |
| Submits a proof that compiles with a stronger hypothesis than the paper permits | The build result remains visible. The matcher identifies the extra assumption, the passage stays open, and the contributor receives a revision request. |
| Revises a definition used by two papers through an intermediate lemma | The preview includes both papers. A failing build or semantic check is visible. A successful revision publishes coherent successors, and both old article links still resolve. |
| Reopens an article after a theorem is renamed and the build cache is cleared | The old passage still opens the original declaration and evidence. The current article links to the checked successor once that annotation is published. |

## Running the service

The configured dashboard serves the reader at `/articles`, the shared index at `/library`, and contributions and retained runs at `/activity`. Each annotation identifies its source edition and library commit. The service keeps prior admissions and later rematches accessible. Historical admissions predating compiler indexing expose their retained module and axiom evidence. [CLI and storage](../README.md#contributing-to-the-library)

The workspace menu selects the library that receives edits. Each workspace has
its own editable Git checkout, catalog, and runtime state. Lake dependencies
provide cross-workspace reuse at committed revisions. The historical workspace
can serve retained evidence in read-only mode.
