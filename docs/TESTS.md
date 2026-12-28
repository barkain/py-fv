# Generated tests

A generated test runs the code and the model in real Python with many inputs, and compares the results. py-fv chooses the inputs from the types of the model.

> **You cannot use this yet.** The command has no option for it, and `pyproject.toml` cannot register it. First, the plan of a test must be protected: a change must not make it weaker without a review. Until then, only the module [`pyfv/testing.py`](../src/pyfv/testing.py) and its tests use it.

A generated test does not use the translation to the solvers. So it can check code that the proof does not support, for example `text.strip(" ")`. But it is never a proof:

| | Proof | Generated test |
| --- | --- | --- |
| Result | `PROVED` | `TESTED` |
| Inputs | All of them | Only the ones that ran |
| Python | A small part | All of it, if the parameters and the result have a known type |
| Runs your functions | No | Yes, so use it only for functions without side effects |

For example, a test does not find an error that exists only for `x == 7777`, if this number is not one of its inputs.

## The inputs

| Type of a parameter | Edges | Random values |
| --- | --- | --- |
| `bool` | Both values | Both values |
| `Literal` with texts | All texts | All texts |
| `int`, also with limits | `-1`, `0`, `1`, each limit, and the number next to it | In a domain with an end, half of the numbers can be anywhere. The other ones are near an edge. The distance has 0 to 64 bits, and each number of bits is equally frequent. |
| `str` | The empty text, `a`, one space, `a` between spaces of several kinds, a zero character, an emoji, and a text with 20 characters | 0 to 20 characters. One third are ASCII, one third are spaces, and one third can be any Unicode character. |

- **Spaces** are all characters that `str.strip` removes, and also U+200B and U+FEFF.
- **Never generated:** a text with more than 20 characters, and surrogates (U+D800 to U+DFFF), because they are only parts of a character.
- **Edges come first.** Each edge runs, and the other parameters then have their simplest value. These inputs count for the target.
- **Two equal values.** One of four values is near an earlier value of the same input, because many functions compare two of their parameters.
- **A small domain runs completely.** This happens if the number of possible inputs is at most two times the target. The result is still `TESTED`.
- **The model decides.** The code must have the same parameters and types. If not, nothing runs.

The same seed always gives the same inputs, in each supported version of Python. If this changes, the version of the generator changes too. No other package is necessary.

The plan has these values:

| Value | Default | Meaning |
| --- | --- | --- |
| `samples` | 1000 | The number of different inputs, at least. It can be at most 50000. |
| `max_attempts` | 10000 | The number of random inputs that py-fv tries, also equal ones and ones outside of the limits |
| `seed` | 42 | The start of the random numbers |
| `seconds` | 30 | The time for the case, with the import of the project. The work after a failure has its own limit. |

## One run

1. A process reads the types and the hashes of the files. It does not translate anything.
2. py-fv generates the inputs. It adds all saved inputs of the case ([regressions](REPLAY.md#saved-inputs)). They do not count for the target.
3. The model and the code run in different processes with the same inputs.
4. Both run again in new processes, with the inputs in the opposite order. So py-fv often notices a function that depends on an earlier call.
5. py-fv compares the results with their exact types. `True` and `1` are different.
6. After a difference, py-fv looks for a simpler input with the same kind of failure, for at most 10 seconds. Then it runs this input again alone, two times in new processes. If the difference does not appear again, py-fv uses the original input.

A case without a difference needs five processes. For the billing example with 1000 inputs, this takes about 1.2 seconds.

## The results

A run can have several results, but `TESTED` is always alone. The rules in [GATE.md](GATE.md) use them.

| Result | Meaning |
| --- | --- |
| `TESTED` | All saved inputs and the complete plan ran. Both functions always returned the same. |
| `MISMATCH` | The results are different, or the code raises an error. The result contains the exact input. If a function does not always do the same, the replay fact is `unstable`. |
| `MODEL_ERROR` | The model raises an error, also if the code raises the same one. Or its result does not agree with its own type or with a saved input. A person must look at the model. |
| `EXHAUSTED` | There were not enough different inputs after `max_attempts`. |
| `ERROR` | The run is not complete, so nothing is known. For example, the time was over, a process stopped, no input is possible, or a saved input belongs to another version of the model. |

If the proof says `PROVED` and the test says `MISMATCH`, then one of them is wrong. The action is then `investigate`, and never `repair`.

## Limits

- **Types.** The parameters and the result can be only `int`, `bool`, `str` and `Literal`. A dataclass, a list, `None` or `float` gives `ERROR`.
- **Rules.** A case with `rules` gives `ERROR`, because a test does not check them yet.
- **Independent functions.** If a function of your project runs in the process of the model and also in the process of the code, the result is `ERROR`. Nothing would compare this function. Shared types and their `__post_init__` are permitted. py-fv does not notice what both sides share during the import, such as a constant. It also does not look at installed packages or at other programs that a function starts.
- **The same limits as a replay.** Each process has [limits](REPLAY.md#how-it-works) for its memory and its output. A process is not a sandbox. py-fv must find the text of both functions, so a function with a decorator does not run.
- **Side effects.** Each function runs at least two times for each input. Nothing stops it from writing a file or using the network.
