For records of kind `black_box`, the source text is a proof contract. Its
statement supplies the hypotheses and conclusions. It requires a Lean proof,
and reusable results belong in ordinary library modules. An axiom, a sorry,
or an assumption of the requested existence leaves the contract open. Keep
the obligation ID in the correspondence. A proof-only record always requires
a mathematical disposition and cannot be classified as context_only.
