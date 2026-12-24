# Benchmark: how much real Python can py-fv read?

```bash
uv run python benchmarks/measure.py evaluate
```

The script downloads pinned packages from PyPI and checks their hashes. It reads the syntax only. It does not import or run the packages. A run needs less than one minute after the download.

## Corpus

[`corpus.json`](corpus.json) contains the URL and the SHA-256 hash of each package.

| Part | Packages | Choice | Use |
| --- | --- | --- | --- |
| `develop` | 53 | A person wrote the list. | We look at the functions to decide what to build next. |
| `evaluate` | 50 | A fixed rule in [`select_corpus.py`](select_corpus.py). | We look only at the final share. |

Do not read the functions of `evaluate` during the development. The script does not show which features are missing there. Without this rule, we could adapt py-fv to these packages.

## Results

Each package has the same weight. The two limits are explained in [`measure.py`](measure.py).

| Typed functions with a result and with logic | `develop` | py-fv can read | `evaluate` | py-fv can read |
| --- | --- | --- | --- | --- |
| All | 25,120 | 0.24% to 0.52% | 18,051 | 0.02% to 0.27% |
| Without side effects | 12,435 | 0.34% to 0.82% | 9,515 | 0.05% to 0.96% |

The best order for new features in `develop`. The last column is the share of functions without side effects that need only the features up to this line:

| Order | Feature | Share |
| --- | --- | --- |
| 1 | methods, properties and other classes | 3% |
| 2 | `str` | 6% |
| 3 | calls through a dot | 10% |
| 4 | `tuple`, `list`, `len`, `in`, index | 18% |
| 5 | `None` and `Optional` | 25% |
| 6 | default arguments, `x: int = 1`, `:=`, `match` | 31% |
| 7 | `raise`, `try`, `assert` | 38% |
| 8 | unknown types, such as `Any` | 44% |
| 9 | `Union` and `isinstance` | 57% |
| 10 | all loops and comprehensions | 67% |
| 11 | `float`, `Decimal`, `/`, `**`, `round` | 78% |
| 12 | dates and times | 86% |
| 13 | `dict` and `set` | 94% |
| 14 | enum classes | 97% |
| 15 | `bytes` | 98% |
| 16 | `sorted`, and `min` or `max` of a sequence | 100% |

The script finds an enum only if the class is in the same package, and it does not count `Flag`.

These shares are upper limits. A feature has parts that py-fv will not support, and a solver can give no answer in time.
