# py-fv

A tool-agnostic scheme that links Python code to formal verification (Lean 4, TLA+, Dafny, SMT).

A verified model produces the first Python version. Every later Python edit is extracted to a shared IR,
lowered to the chosen tool, and checked against the same reviewed spec.

- [Design document](docs/DESIGN.md)

Status: design draft. No implementation yet.
