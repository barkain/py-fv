# py-fv: linking Python code to formal verification

Status: draft v0.2
Scope: design only. No implementation yet.

## 1. Problem

A team writes production code in Python. For a few critical algorithms, it wants a machine-checked guarantee: the code satisfies a formal rule for every allowed input or every reachable state.

Two facts make this hard:

1. Python has no formal semantics that a prover can consume.
2. Code evolves. A proof about last month's code says nothing about today's code.

The design needs a **link**: a checked connection between the Python that ships and the model that the prover sees. The link must be re-established on every change.

## 2. Goals and non-goals

Goals:

- **G1. Correct by construction at the start.** A verified model produces the first Python version.
- **G2. Continuous re-verification.** Every later Python edit is extracted and checked against the same reviewed spec.
- **G3. Tool-agnostic.** Each case chooses the best tool: Lean 4, TLA+/TLC, Dafny, SMT (z3), or a future tool. The process and the link do not depend on that choice.
- **G4. Explicit trust.** Every result states what it relies on: tool, bounds, assumptions, extern contracts.
- **G5. Fail closed.** If the code leaves the supported subset, the check fails. It never passes silently.

Non-goals:

- Verifying arbitrary Python. Only a small, typed subset is in scope.
- Replacing tests. Tests still cover code outside the verified closure, and they validate the link (section 8).
- A formal proof of the extractor itself. The extractor is trusted. Section 8 gives the evidence for that trust.

## 3. Principles

1. **Python semantics are the reference.** Python is what runs. Every translation preserves Python's meaning on the subset, even when the target tool's native operator differs.
2. **Specs are tool-native.** A Lean spec is a Lean theorem. A TLA+ spec is a TLA+ invariant. The framework never translates specs. It translates only implementations.
3. **One hub, many spokes.** All translation goes through one intermediate representation (IR). N backends need 2N translators, not N².
4. **Small IR, grown on demand.** A construct enters the IR only when a real case needs it.
5. **Results have one shape for every tool.** CI policy does not depend on the backend.

## 4. Architecture

```
                 Python source  ⇄  IR          print / extract  (shared, one implementation)
                                    │
                                   IR           semantics = Python semantics on the subset
          ┌──────────────┬──────────┴───┬──────────────┐
        Lean 4         Dafny          TLA+          SMT (z3)
     lower / lift   lower / lift   lower / lift     lower only
          │              │              │              │
       spec.lean     spec.dfy       spec.tla      spec.smt2 / py
```

Components:

| Component | Responsibility |
| --- | --- |
| `extract` | Python AST → IR. Rejects unsupported constructs with file and line. |
| `print` | IR → idiomatic Python. Used in step 1. |
| IR | Typed, dialect-based representation with Python semantics and a source map. |
| Backend | Plugin per tool: `lower`, `check`, and optionally `lift`, `evaluate`, `map_back`. |
| Case registry | Declares each verified operation: entry point, dialect, backend, spec, domain, externs. |
| Runner | Resolves affected cases, runs backends, applies the base-version rule, and emits the report. |
| Assumption ledger | Per case: externs, environment assumptions, backend bounds, toolchain versions. |

## 5. The IR

### 5.1 Dialects

A single universal IR is a trap. TLA+ is untyped set theory, Lean is dependent type theory, and SMT is first-order logic. The IR is therefore split into **dialects**. A backend declares which dialects it supports.

| Dialect | Content | Typical backends |
| --- | --- | --- |
| `arith` | Pure functions. Types: `int` (ℤ), `bool`, `Fraction` (ℚ), tuples, frozen records, finite sequences. Control: `if`, `return`, recursion, `for` over `range` and `while`, both with `invariant(...)` calls (section 5.5). Calls to other `arith` functions and to declared externs. | Lean 4, Dafny, SMT |
| `transition` | State variables, guarded atomic steps, branches and loops as program counters, resource operations (acquire, release, wait) with declared semantics, process instances for interleaving. | TLA+, also Lean/Dafny by encoding |

New dialects are possible later, for example `collections` for maps and sets. A dialect is added only with at least one backend and one real case.

### 5.2 Semantics

Each IR operator has one definition, taken from CPython. Backends must lower to an expression with the same meaning. Known gaps:

| Python construct | Python meaning | Common native meaning in tools | Rule for `lower` |
| --- | --- | --- | --- |
| `a // b` | floor division | Euclidean (Lean `Int` `/`, Dafny, SMT `div`) | emit floor division explicitly; differs when `b < 0` |
| `a % b` | sign follows `b` | Euclidean (non-negative) | emit Python modulo explicitly |
| `a - b` on `int` | ℤ subtraction | Lean `Nat` truncates at 0 | always lower `int` to `Int`, never `Nat`; express non-negativity in the domain |
| `x and y`, `x or y` | short-circuit, returns an operand | boolean connective | allowed only on `bool` operands in the subset |
| `bool` | subtype of `int` (`True + 1 == 2`) | distinct type | arithmetic on `bool` is rejected by `extract` |
| `Decimal` | rounds to context precision (default 28 digits) | exact ℚ | not in the subset (decision D2); use `Fraction`, integer minor units, or an extern with a contract |
| `float` | IEEE 754 binary64 | ℝ or IEEE, depending on the tool | not in the subset |
| `round(x)` | round half to even | varies | extern with contract, or rejected |
| `a < b < c` | chained, `b` evaluated once | n/a | desugared in `extract` |

The table is part of the reviewed IR specification. Each backend has a test suite for every row.

### 5.3 Source map

Every IR node keeps its Python origin (file, line, column) and its model origin after `lower`. Counterexamples and failing steps are reported in Python terms.

### 5.4 Versioning

The IR has a version. A backend declares the IR versions it accepts. A change in IR semantics is a breaking change and needs a spec owner's review.

### 5.5 Annotations in Python

Annotations are ordinary Python. `ast` parses them, and type checkers and linters see them. The helpers come from a small runtime package, `pyfv`.

```python
from pyfv import extern, invariant

@extern(contract="specs/Limits.lean#credit_limit_nonneg")
def credit_limit(account_id: int) -> int: ...

def triangle(n: int) -> int:          # domain: n >= 0
    acc = 0
    for i in range(n):
        invariant(acc == i * (i - 1) // 2)
        acc += i
    return acc
```

- **`invariant(expr)`** is the first statement of a loop body. Several calls are allowed. `extract` reads it as a loop-head invariant: it must hold before each iteration and at exit. For `for i in range(...)`, the exit obligation uses `i` equal to the stop value, or the start value if the range is empty. For `while`, it is the usual obligation at the loop head.
- At run time, `invariant` does nothing by default. A debug mode can turn it into an `assert`. That mode checks loop entries only, not the exit obligation.
- **`@extern(contract=...)`** marks a function outside the subset. `extract` does not read its body. The contract is a reference to a statement in the backend language. It is assumed, and it is listed in the assumption ledger.
- `invariant` and `extern` are the only annotation forms. `extract` rejects an `invariant` call in any other position.

## 6. Backend contract

```python
type Result = Proved | Refuted | Open | Untranslatable

class Backend(Protocol):
    name: str
    dialects: frozenset[Dialect]
    toolchain: str                      # pinned version, e.g. lean-toolchain contents

    def lower(self, ir: IRModule, binding: Binding) -> Artifact: ...
    def check(self, model: Artifact, spec: SpecRef) -> Result: ...
    def lift(self, impl: Artifact) -> IRModule | None: ...           # step 1, optional
    def evaluate(self, model: Artifact, inputs: Sequence[Value]) -> Sequence[Value] | None: ...
    def map_back(self, cex: RawCex, model: Artifact) -> PyCex: ...
```

| Operation | Required | Notes |
| --- | --- | --- |
| `lower` | yes | Produces a generated module that defines the bound symbol with the bound signature. |
| `check` | yes | Runs the prover or model checker against the hand-written spec. |
| `map_back` | yes | Turns a counterexample into Python values and Python lines. |
| `evaluate` | strongly advised | Runs the lowered model on concrete inputs. Required for differential testing (section 8.2). |
| `lift` | optional | Needed only if step 1 starts in this tool. |

### 6.1 Result

| Variant | Meaning | Default CI policy |
| --- | --- | --- |
| `Proved(bounds=None)` | Unbounded proof | pass |
| `Proved(bounds=…)` | No violation within the stated bounds (TLC state space, SMT unrolling depth) | pass, reported as **bounded** |
| `Refuted(cex)` | Concrete input or trace that breaks the rule | fail |
| `Open(reason)` | Timeout, incomplete proof, unknown from the solver | fail, unless the case has a reviewed waiver |
| `Untranslatable(construct, location)` | Code left the subset | fail |

A bounded pass is never shown as an unbounded proof.

### 6.2 Spec binding

The spec refers to the implementation through a **binding**: a stable symbol name and signature. The registry defines the binding. `lower` emits a generated module that defines it, and the hand-written spec imports it.

Example for Lean:

```
specs/Billing.lean            -- hand-written, reviewed
  import Generated.Billing    -- produced by lower()
  theorem charge_correct : ∀ price paid : Int, 0 ≤ price → 0 ≤ paid → …(Billing.impl price paid)…
```

If the Python function is renamed or its signature changes, the binding no longer resolves, and the case fails as `Untranslatable`. A spec can never become silently unconnected.

## 7. Case registration

One entry per verified operation, for example in `verify.toml`:

```toml
[case.upgrade_charge]
dialect   = "arith"
backend   = "lean4"
entry     = "app.billing:additional_charge"
binding   = { symbol = "Billing.impl", signature = "(price: int, paid: int) -> int" }
spec      = "specs/Billing.lean#charge_correct"
domain    = "price >= 0 and paid >= 0"
reference = "specs/Billing.lean#reference_impl"   # step 1 origin, used as test oracle
externs   = []
owners    = ["@billing-spec-owners"]
```

Rules:

- The **dependency closure** is computed from the import graph and the call graph of `entry`. It is not maintained by hand. Every function in the closure must be in the subset or be a declared extern.
- **Externs** are functions outside the subset, with a contract in the backend language. Their contracts are assumed, not proven. Each one is listed in the assumption ledger.
- Changing the backend of a case is allowed. It needs a new spec in the new tool and a review of that spec.

## 8. Validating the link

The extractor and each `lower` are trusted. No proof covers them. Three mechanisms give evidence instead.

### 8.1 Round-trip laws

Checked in CI for every case:

- `extract(print(ir)) ≡ ir` (up to α-renaming)
- `lift(lower(ir)) ≡ ir` for backends with `lift`

These laws test both translators on real cases from the first day.

### 8.2 Differential testing

For every case with `evaluate`:

1. Hypothesis generates inputs in `domain`, with shrinking and boundary bias (0, ±1, equal arguments, sign changes).
2. The runner calls the real Python function and `evaluate(lower(extract(python)))` on the same inputs.
3. Any difference is a **link defect**, not a spec defect, and fails CI.

If a `reference` exists, the runner also compares its outputs with Python. A difference here is information, not a failure: the spec may allow several correct outputs.

Unit tests that repeat single inputs add no coverage to a proven calculation. Their real job in this design is to exercise the link.

### 8.3 Semantic-gap suite

Each backend runs a fixed test suite for every row of the table in section 5.2. A new backend is accepted only when the full suite passes.

## 9. Lifecycle

### 9.1 Step 1: construct

1. Write the rule in plain language, with one example that breaks it.
2. Choose the dialect and the backend (section 11).
3. Write the spec and a reference implementation in the tool. Verify them.
4. `lift` the implementation to IR, then `print` it to Python.
5. Check the round-trip laws. Register the case.
6. Review the spec and the generated Python separately.

For tools without an executable implementation language, such as TLA+, `lift` produces at most a skeleton. For these cases, step 1 can be a manual port, and step 2 starts on the first commit.

### 9.2 Step 2: evolve

On every pull request:

1. The runner finds cases whose dependency closure the change touches.
2. `extract` the head Python to IR. Untranslatable constructs fail immediately.
3. `lower` the IR with the case's backend, then `check` against the spec.
4. Run the round-trip laws and the differential tests.
5. Report one result per case, in Python terms.

### 9.3 Base-version rule

A pull request can change the code and the spec together. To stop a weakened spec from hiding a code defect:

- **Existing case:** check head code against the **base** spec, IR version and backend. Also check head code against the **head** spec if the spec changed.
- **Spec change:** the head spec needs approval from the case owners (CODEOWNERS).
- **New case:** the spec, binding and generated Python are reviewed together.

### 9.4 Caching

A check result is cached by the hash of (IR after `extract`, spec, backend toolchain, IR version). A purely cosmetic Python edit gives the same IR and reuses the result.

## 10. Trust base

A `Proved` result relies on:

1. The backend tool and its pinned toolchain.
2. `extract` and `lower` on the subset (evidence in section 8).
3. The extern contracts.
4. The domain and environment assumptions in the case, such as "the database keeps row locks until commit".
5. For bounded results: the bounds.

The report lists all five for every case.

## 11. Choosing a backend

| Question about the operation | Suggested backend |
| --- | --- |
| Pure arithmetic, linear or simple non-linear constraints, no induction | SMT (z3): fast, automatic, gives counterexamples |
| Pure function that needs induction, recursion, or rich math | Lean 4 (Mathlib), or Dafny for more automation |
| Pure function where step 1 should start from executable verified code | Dafny or Lean 4 (both have `lift`) |
| Order of events, locks, retries, interleaving of workers | TLA+ with TLC (bounded), or TLAPS / Apalache for stronger results |
| State machine without concurrency | Dafny classes with invariants, or TLA+ |

The table is advice, not a rule. Each case records its choice and the reason.

## 12. Examples

### 12.1 Upgrade charge (`arith`, Lean 4 or z3)

Rule: for `price ≥ 0`, `paid ≥ 0`: if `paid < price` then `charge > 0` and `paid + charge = price`, else `charge = 0`.

- Step 1: a Lean reference `if paid < price then price - paid else 0` on `Int` is proven, lifted, and printed as Python.
- Step 2: a developer changes the code to charge the full price whenever anything is still due. `check` returns `Refuted(price=100, paid=70 → 100)`. The report points to the changed `return` line.
- The same case runs with z3 when you change only `backend`. A z3 spec over unbounded `Int` gives an unbounded result for this linear rule.

### 12.2 Queue lock order (`transition`, TLA+)

Rule: a transaction that holds the queue-position lock never waits for a task row.

- `extract` turns the Python transaction into guarded steps: lock rows in ID order, then the loop over tasks, then the queue-lock operations. Each step keeps its Python line.
- TLC checks the invariant over all reachable states for the configured bounds (for example two transactions, two tasks). The result is `Proved(bounds=…)`.
- Assumptions in the ledger: row locks are held until commit, helpers take only the declared locks, and other code paths that take these locks follow the same order. The last assumption is outside this case and needs its own case or a review.

## 13. Limits

- The subset is small on purpose. Verified modules should follow its style: typed, pure where possible, few dependencies.
- Loop invariants in `arith` are written by people, as `invariant(...)` calls (section 5.5). This is the main cost for developers. Recursion often needs none.
- A pass covers the stated rule, domain and assumptions only. Side effects such as "record the charge exactly once" need their own case.
- The extractor is trusted, not proven.

## 14. Decisions and open questions

Decisions:

| ID | Decision | Reason |
| --- | --- | --- |
| D1 | Annotations are plain Python: `invariant(expr)` calls for loop invariants and `@extern(contract=...)` for externs (section 5.5). | `ast` parses them. Type checkers and linters see them. No comment parsing and no second expression language. |
| D2 | No `Decimal` in v1. Exact rationals use `Fraction`. Money uses integer minor units. | `Decimal` rounds to the context precision, so it is not ℚ. A precision model would add a large trusted part for little gain. |

Open questions:

1. Should `Open` with a waiver expire after a fixed time?
2. `transition` dialect: how do we declare resource semantics (locks, queues) once and reuse them across cases?
3. Is trace validation (runtime events checked against the TLA+ spec) part of v1 or a later extension?

## 15. Roadmap

| Milestone | Content | Exit criterion |
| --- | --- | --- |
| M1 | `arith` IR, `extract`, `print`, round-trip tests | Billing case round-trips |
| M2 | z3 backend and Lean 4 backend, with `evaluate` | Billing case passes with both backends. The faulty edit is refuted by both. |
| M3 | Runner, registry, base-version rule, report | CI job runs on a sample repository |
| M4 | `transition` dialect and TLA+ backend | Queue case: old version refuted, fixed version passes within bounds |
| M5 | Dafny backend with `lift` | Step 1 demonstrated end to end from Dafny |

## Appendix A. Worksheet for a new case

| Question | Answer |
| --- | --- |
| What decision does the code make? | |
| Where does the operation start and end (entry point)? | |
| Which inputs or states are allowed (domain)? | |
| What must always be true (rule, in plain language)? | |
| Which input or sequence would break it? | |
| Dialect: `arith` or `transition`? | |
| Backend, and why? | |
| Externs and environment assumptions? | |
| Bounds, if the backend is bounded? | |
| What needs a separate case? | |
