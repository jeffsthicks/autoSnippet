# Autoformalizer

Keep this a thin agent-led application. Astra owns proof strategy, decomposition,
helper lemmas and tool use in an ordinary Lean project. A separate fresh agent
checks the finished artifact against the original human mathematics. Do not add
a mandatory planning graph, node scheduler, per-node allowances or custom Lean LSP.

Use Lean LSP MCP and Lake. Keep compilation/axiom evidence distinct from model
correspondence judgments and human approval. Preserve source labels and exact
source text. Store runtime state outside this software repository and machine
paths in ignored `*.local.json` files. Never rewrite external mathematical inputs.

Write introductory and background notes as standalone exposition. Omit
references to the downstream article or project the notes were prepared for.

Run `python3 -B -m unittest discover -s tests -v`. Integration tests can use
`AUTOFORMALIZER_TEST_LAKE` to select an installed Lake executable. Document actual
live-agent validation separately from fixtures. Scope benchmark claims to the
source and project exercised by the run.
