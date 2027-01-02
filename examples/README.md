# Examples

This directory is a small project with four cases:

| Case | Production code | Model |
| --- | --- | --- |
| `billing` | [`shop/billing.py`](shop/billing.py) | [`models/billing.py`](models/billing.py) |
| `checkout` | [`shop/checkout.py`](shop/checkout.py) | [`models/checkout.py`](models/checkout.py) |
| `job` | [`jobs/machine.py`](jobs/machine.py) | [`models/job.py`](models/job.py) |
| `coupon` | [`shop/coupon.py`](shop/coupon.py) | [`models/coupon.py`](models/coupon.py) |

It also has one system, `job_queue`. Its TLA+ specification is [`specs/JobQueue.tla`](specs/JobQueue.tla).

- [`shop/domain.py`](shop/domain.py) and [`jobs/domain.py`](jobs/domain.py) contain the data types. The code and the models use the same types.
- [`pyproject.toml`](pyproject.toml) connects each function to its model, and the system to its Python operators.

Do all commands on this page from the root directory of the repository.

## The checkout case

The function calculates the bill for a cart. It applies these rules:

- A line of 10 items or more gets a 10% discount.
- One coupon applies: a percentage, a free item, or a fixed amount.
- Clearance items get no discount from these two rules.
- A VIP customer gets 5% off if the subtotal is more than $100.
- Shipping is less expensive for a VIP customer, and for an order of $50 or more.
- Tax is 17%, unless the customer is tax-exempt.
- The customer can pay a part with points and with a gift card.
- If a gift card cannot pay the full amount, a minimum of 50 cents stays for the card payment. If the amount is less than 50 cents, the customer pays it all by card.

**The production code** puts all rules in one function. It has a loop, a flag, and many `if` statements.

**The model** has one small function for each rule. For example:

```python
def vip_discount(net: Cents, subtotal: Cents, vip: bool) -> Cents:
    return net * 5 // 100 if vip and subtotal > 100_00 else 0
```

The model also has a function with the name `rules`. It contains facts that must be true for each bill. For example, the discount is never more than the subtotal. py-fv proves these facts too.

## Run the check

```bash
uv run pyfv examples
```

The result is:

```
checkout: PROVED (41/41 goals)
billing: PROVED (3/3 goals)
job: PROVED (70/70 goals)
job_queue: NOT CHECKED (use --tla)
coupon: TESTED (1000 generated inputs, this is not a proof)
```

The proof of `checkout` is for all prices, all quantities, and carts of all lengths.

## Change the checkout

Make each change in `examples/shop/checkout.py`. Run the check again. Then undo the change:

```bash
git restore examples/shop/checkout.py
```

### 1. Change a business rule

Change `* 5 // 100` to `* 50 // 100`.

```
checkout: FAILED (40/41 goals)
  refuted: result.discount equals the model (z3: refuted, cvc5: refuted)
```

The VIP discount in the code is not the same as in the model.

### 2. Add an error that is difficult to find

Change `max(0, left - 50)` to `left - 50`.

```
checkout: FAILED (39/41 goals)
  refuted: Bill is valid: gift_used [checkout.py:46] (z3: refuted, cvc5: refuted)
  refuted: checkout return type: gift_used [checkout.py:4] (z3: refuted, cvc5: refuted)
```

The value of `gift_used` can now be negative. For example, a tax-exempt VIP customer buys one item for 30 cents and has no gift card. The code charges 50 cents.

### 3. Improve the code

Change `(net + shipping) * 17 // 100` to `net * 17 // 100 + shipping * 17 // 100`.

```
checkout: PROVED (41/41 goals)
```

This change looks dangerous, because it rounds two times. But each shipping price is a full number of dollars, so the tax on shipping has no fraction. The result is always the same.

### 4. Use Python that is not supported

Change `discount += off` to `discount += round(off)`.

```
checkout: NOT TRANSLATABLE
  checkout.py:25: `round(off)`: this call is not supported
```

py-fv does not know the meaning of `round`. It does not guess, and the check fails.

## How to read a failure

A failure has these parts:

```
  refuted: result.discount equals the model (z3: refuted, cvc5: refuted)
    coupon.amount=0, coupon.kind="none", ..., total t.discount=9899, total t.subtotal=10001
```

- `result.discount` is the field that is not correct.
- `z3` and `cvc5` are the answers of the two solvers.
- The second line gives values that cause the failure. The values can be different on your computer.
- A name that starts with `total` is a value from the loop, not an input. The same is true for `loop item`. In this example, the discount is 9899 and the subtotal is 10001 after the loop.

Correct the first failure first. The other goals can depend on it.

## The job case

Several workers take jobs from one queue. A worker gets a job for 60 seconds. This time is the **lease**. If the worker crashes, another worker can take the job after the lease.

```
          claim               complete
queued ─────────▶ running ─────────────▶ done
   ▲                │ │
   └──── fail ──────┘ └── third fail, or a claim after the third lease ──▶ failed
```

- Each claim increases the `token` of the job. An old worker has an old token, so it cannot complete the job of another worker.
- A job has a maximum of 3 attempts.

This logic is a pure function, `step(job, event)`. It does not use a database. In production, a small function around it gets the lock and saves the result. This function is not in the example:

```python
def handle(db, job_id: int, event: Event) -> None:
    with db.transaction():
        job = load_for_update(db, job_id)  # SELECT ... FOR UPDATE
        save(db, job_id, step(job, event))
```

### What each tool checks

| Question | Tool |
| --- | --- |
| Does the production `step` agree with the model? | z3 and cvc5 |
| Does each step keep the job valid, for all jobs and events? | z3 and cvc5 |
| Can two workers have the same job? | TLA+ |
| Does each job end, also after crashes? | TLA+ |
| Does the database give the lock? | Not checked. Test it with the real database. |

### Run the TLA+ check

You must have Java.

```bash
uv run pyfv examples --tla --only job_queue
```

```
job_queue: CHECKED (all 4324 states)
```

### Remove the database lock

In `examples/specs/JobQueue.cfg`, change `UseLock = TRUE` to `UseLock = FALSE`. This describes a query without `FOR UPDATE`. The check fails:

```
job_queue: FAILED
  Error: Invariant OneOwner is violated.
```

The output shows the steps:

1. Worker 1 reads the job. Its state is `queued`.
2. Worker 2 reads the same job before worker 1 saves it.
3. Worker 1 saves the job and starts to work with token 1.
4. Worker 2 also saves the job and starts to work with token 1.

Two workers now do the same job. The function `step` is correct, so z3 and cvc5 cannot find this error.

### Make a job that never ends

In `examples/models/job.py`, change `return Job("failed", job.token, 0, 3)` to `return job`. Now nobody can take a job whose worker crashed in the third attempt. TLC finds that the job stays in the state `running`:

```
job_queue: FAILED
  Error: Temporal properties were violated.
```

The `rules` of the model also find this error, but only because one of them describes it. The TLA+ property is more general: each job ends.

To undo your changes:

```bash
git restore examples
```

## The coupon case

The function `normalize` changes the code of a coupon that a customer types. It uses `str`, which the proof does not support. So this case requires only [generated tests](../docs/TESTS.md):

```toml
[tool.pyfv.cases.coupon]
code = "shop.coupon:normalize"
model = "models.coupon:normalize"
require = ["test"]
```

py-fv runs both functions with 1000 inputs. This can find an error, but it is never a proof.

In `examples/shop/coupon.py`, change `strip(" ")` to `strip()`. This also removes tabs and other characters, and the model does not. The check fails:

```
coupon: FAILED (generated tests)
  MISMATCH: text='\xa0'
    the model returns '\xa0', and the code returns ''
```
