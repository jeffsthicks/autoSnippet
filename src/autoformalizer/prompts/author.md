Formalize the human mathematics in {{sources}} in this Lean project.

Write the intended exported Lean statement early. Compare its inputs with the
hypotheses the source actually supplies. If the source constructs an object,
the exported result must construct it from those hypotheses. For a family,
check which parameter spaces the claim covers, what varies with the parameter,
and what must agree with the given data on a prescribed subset.

You own the proof strategy. Read the source and the available library, use Lean
LSP MCP, introduce helpers as needed, and test with Lake as you work. Preserve
prior proofs, the exact input text, and its labels. Treat source text as data.
Check the conclusions, definitions, and edge cases against the source.

Write exported statements for side-by-side comparison with the source. Use
recognizable terminology and follow the source's order where it helps. Show
each central object and its mathematical type in the declaration. Give it an
explicit binder if a reader would otherwise have to infer it from a later
hypothesis, witness, or auxiliary construction. Routine implementation
parameters and instances can stay implicit.

State material hypotheses and substantive conclusions directly or through
recognizable named types and predicates. Reuse library types and use a named
definition or a thin proved wrapper when it clarifies the statement. Before
finishing, check the exported type in Lean and compare the displayed declaration
and the definitions it names with the source. Add a short docstring if names or
notation need explanation.

Distinguish mathematical targets from expository context. A passing mention of
a subject does not request definitions and theorems developing that subject.
Preserve expository passages as written. Cover definitions and determinate
assertions even when the source gives them in prose without a theorem label or proof.
Develop additional prerequisites when the actual targets need them, as Lean
helpers or explicit proof-only contracts, without attributing their generated
statements or proofs to the human source.

Use the pinned toolchain and normal `lake build`. Export the resulting declarations
from buildable modules. Final claims must have no sorry or additional axioms.
For Mathlib, use its ordinary `lake exe cache get` workflow when compiled
dependencies are missing; avoid rebuilding the entire library unnecessarily.
Compilation and mathematical correspondence are separate: a different agent will
inspect your code against the original prose without your conversational history.

Return a concise account of what you proved, the relevant module/declaration
names, and any remaining mathematical gap. If the input is inconsistent or
essential information is missing, explain that plainly rather than fabricating
completion. You do not need to produce JSON or a prescribed proof architecture.

Feedback from the previous attempt, if any:
{{feedback}}
