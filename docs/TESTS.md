# Generated tests

A generated test runs the code and the model in real Python with many inputs, and compares the results. py-fv chooses the inputs from the types of the model.

A case needs them only if its registration says it:

```toml
[tool.pyfv.cases.coupon]
code = "shop.coupon:normalize"
model = "models.coupon:normalize"
require = ["test"]

[tool.pyfv.cases.coupon.testing]  # optional
samples = 5000
```

| `require` | Meaning |
| --- | --- |
| No `require`, or `["prove"]` | The case needs a proof. py-fv does not run the functions. |
| `["test"]` | The case needs generated tests. py-fv does not translate the functions. |
| `["prove", "test"]` | The case needs both. Each method has its own result, and one never replaces the other one. |

> **Warning:** `require = ["test"]` permits `pyfv` to run the code and the model of this case. So use it only for functions without side effects.

A generated test does not use the translation to the solvers. So it can check code that the proof does not support, for example `text.strip(" ")`. But it is never a proof:

| | Proof | Generated test |
| --- | --- | --- |
| Result | `PROVED` | `TESTED` |
| Inputs | All of them | Only the ones that ran |
| Python | A small part | Almost all of it, with a few [limits](#limits) for the function itself |
| Runs your functions | No | Yes, so use it only for functions without side effects |

For example, a test does not find an error that exists only for `x == 7777`, if this number is not one of its inputs.

## The inputs

| Type of a parameter | Edges | Random values |
| --- | --- | --- |
| `bool` | Both values | Both values |
| `Literal` with texts | All texts | All texts |
| `int`, also with limits | `-1`, `0`, `1`, each limit, and the number next to it | In a domain with an end, half of the numbers can be anywhere. The other ones are near an edge. The distance has 0 to 64 bits, and each number of bits is equally frequent. |
| `str` | The empty text, `a`, one space, `a` between spaces of several kinds, a zero character, an emoji, and a text with 20 characters | 0 to 20 characters. One third are ASCII, one third are spaces, and one third can be any Unicode character. |

For `X | None`, `None` is the first edge. One of eight random values is `None`, and the other ones are values of X.

- **Spaces** are all characters that `str.strip` removes, and also U+200B and U+FEFF.
- **Never generated:** a random text with more than 20 characters, and surrogates (U+D800 to U+DFFF), because they are only parts of a character.
- **Edges come first.** Each edge runs, and the other parameters then have their simplest value. These inputs count for the target.
- **Two equal values.** One of four values is near an earlier value of the same input, because many functions compare two of their parameters. So a `str` can also be a copy of a longer `Literal`.
- **A small domain runs completely.** This happens if the number of possible inputs is at most two times the target. The result is still `TESTED`.
- **The model decides.** The code must have the same parameters and types. If not, nothing runs.

The same seed always gives the same inputs, in each supported version of Python. If this changes, the version of the generator changes too. No other package is necessary.

The table `testing` can change the plan:

| Value | Default | Meaning |
| --- | --- | --- |
| `samples` | 1000 | The number of different inputs, at least. It can be at most 50000. |
| `max_attempts` | 10000 | The number of random inputs that py-fv tries, also equal ones and ones outside of the limits |
| `seed` | 42 | The start of the random numbers |
| `seconds` | 30 | The time for the case, with the import of the project. The work after a failure has its own limit. |

## One run

1. A process reads the types and the hashes of the files. It does not translate anything.
2. py-fv generates the inputs.
3. The model and the code run in different processes with the same inputs.
4. Both run again in new processes, with the inputs in the opposite order. So py-fv often notices a function that depends on an earlier call.
5. py-fv compares the results with their exact types. `True` and `1` are different.
6. After a difference, py-fv looks for a simpler input with the same kind of failure, for at most 10 seconds. Then it runs this input again alone, two times in new processes. If the results are not exactly the same again, the function is not stable. Then py-fv keeps the original input.
7. py-fv keeps each answer of each process, also from this search. All answers for one input must be equal. If the model raises an error for a simpler input, the result is `MISMATCH` and `MODEL_ERROR`. If a process stops itself, the result is `MISMATCH` and `ERROR`. Only a process that py-fv stops after the 10 seconds has no meaning.

The two processes of a function are different on purpose. [The first one is like production](REPLAY.md#how-it-works), and the second one has more modules. So a missing `import` gives two results, and the function is not stable.

A case without a difference needs five processes. For the billing example with 1000 inputs, this takes about 1.4 seconds.

## The results

A run can have several results, but `TESTED` is always alone. The rules in [GATE.md](GATE.md) use them.

| Result | Meaning |
| --- | --- |
| `TESTED` | The complete plan ran. Both functions always returned the same. |
| `MISMATCH` | The results are different, or the code raises an error. The result contains the exact input. If a function does not always do the same, the replay fact is `unstable`. |
| `MODEL_ERROR` | The model raises an error, also if the code raises the same one. Or its result does not agree with its own type or with a saved input. A person must look at the model. |
| `EXHAUSTED` | There were not enough different inputs after `max_attempts`. |
| `ERROR` | The summary is `NOT TESTED`, and the exit code is 2. A run is not complete, or it shows nothing. For example, the time was over, a process stopped, no input is possible, both functions use the same function, or a saved input belongs to another version of the model. |

If the proof says `PROVED` and the test says `MISMATCH`, then one of them is wrong. The action is then `investigate`, and never `repair`.

## Protect the tests

The option [`--base`](CI.md#what-py-fv-compares) compares the registration and the model with the base version:

- **The registration.** Each change of `require` or of the plan needs an approval. The message also says what the new version does not require any more.
- **The model.** A proof reads the text of the model, but a test cannot know which part of a file is important. So py-fv compares each file of the repository that the import of the model loads. This includes the `__init__.py` of each package.
- **Everything else.** An equal text has an equal meaning only if the model uses nothing outside these files. So the model can use other modules of your project and [a list of Python modules](#python-modules-for-a-model). If it uses anything else, the message is always `MODEL NOT COMPARED`, and it names this part. For example, this happens for `pathlib`, `os`, `open`, an installed package, or an `import` in a function if nothing loads this module before the test. It also happens if a file of your project takes the place of a Python module, for example `heapq.py`, because Python itself can import this file. Put the data into a Python file, and import it at the top of the module.

This rule reads the text of the model, and it does not depend on the inputs of the test. The comparison never runs the model of the base version. It also works for a case that `--only` leaves out.

If the model imports the code, or a package whose `__init__.py` imports the code, the message is `MODEL DEPENDS ON THE CODE`. The types of a test are simple, so the model often needs no import from the package of the code.

py-fv does not run the new code with the old model for a case without a proof.

### Python modules for a model

These modules only calculate with their arguments:

`__future__`, `abc`, `annotated_types`, `array`, `base64`, `binascii`, `bisect`, `calendar`, `cmath`, `collections`, `collections.abc`, `colorsys`, `contextlib`, `copy`, `csv`, `dataclasses`, `datetime`, `decimal`, `difflib`, `enum`, `fractions`, `functools`, `graphlib`, `hashlib`, `heapq`, `hmac`, `html`, `html.entities`, `http`, `ipaddress`, `itertools`, `json`, `keyword`, `math`, `numbers`, `operator`, `random`, `re`, `statistics`, `string`, `struct`, `textwrap`, `tomllib`, `types`, `typing`, `typing_extensions`, `unicodedata`, `urllib`, `urllib.parse`, `uuid`, `weakref`, `zlib`

These functions of Python can use other files or other code: `open`, `input`, `eval`, `exec`, `compile`, `breakpoint`, `__import__`, `help`, `copyright`, `credits` and `license`. The same is true for the names `__builtins__`, `__loader__` and `__spec__`. A function of your project with one of these names counts too. A parameter or a field does not.

Some parts of the modules above also use something else. `chdir` needs a folder. `ForwardRef`, `evaluate_forward_ref`, `get_annotations`, `get_type_hints`, `singledispatch` and `singledispatchmethod` can run the text of a type as code. For these words, each place in the file counts, also a text such as `getattr(typing, "get_type_hints")`.

## Limits

- **Types.** The parameters and the result can be only `int`, `bool`, `str`, `Literal`, and each of these as `X | None`. A dataclass, an enum, a list or `float` gives `ERROR`.
- **Rules.** A case with `rules` cannot require tests, because a test does not check them yet.
- **The function itself.** The code and the model must be plain functions at the top level of a module. They cannot have decorators, default values, `*args`, `**kwargs` or type parameters, and they cannot be generators. They cannot call a local name, for example a nested function or a function from an `import` in their body. Each line must be able to run, so there can be no line after a `return`. Functions that they call do not have these limits.
- **Independent functions.** If a function of your project runs for the model and also for the code, the result is `ERROR`. This includes a generator or a thread that started during the import. Nothing would compare this function. It is the same for other code that runs for both sides, such as a script or an expression with `eval`. This rule is for all runs of a case together. It includes the methods of a shared class, such as `__post_init__`. A shared class without its own methods is permitted, if it is a dataclass, a named tuple or a class of `attrs`. The library writes the other methods of such a class. If you tell Python to omit the columns (`PYTHONNODEBUGRANGES`), two functions in one line can count as one function. py-fv does not notice what both sides share during the import, such as a constant or a `partial` of a built-in function. It also does not look at installed packages, at compiled extensions, or at other processes and interpreters that a function starts.
- **A known source.** All code of your project that runs must be exactly the code that Python makes from its file. If not, the result is `ERROR`, because py-fv cannot know if both sides use the code. This happens for code from a ZIP file or from a text with `exec` or `eval`, also if a library runs the text. For example, `beartype` makes such a function around your function. It also happens if a file is new or changes during the run, or if a tool changes the code during the import.
- **Hidden shared code.** py-fv finds the usual ways to share a function. But a project can change how Python loads and runs code, so a rare way can stay unnoticed. Then `TESTED` can be wrong, and also the action `repair`. So the review of a model must also look at what the model imports. Two examples are known. In both, the same script of the project calculates the answer for the code and for the model:
  - The code and the model run the same file again for each input, with `spec_from_file_location` and `exec_module`.
  - The code and the model run `exec` with the code object of an imported module.
- **The same limits as a replay.** Each process has [limits](REPLAY.md#how-it-works) for its memory and its output. A process is not a sandbox.
- **Saved inputs.** The command does not run [saved inputs](REPLAY.md#saved-inputs) as a part of the tests yet, and `--save` does not save the input of a failed test. But the same plan gives the same inputs again.
- **The model alone.** The comparison is about the text of the model and of its modules. If another module of the project changes something for the model during the import, the comparison does not notice it. Examples are a name in one of these modules, or the precision of `decimal`.
- **The environment.** The comparison with the base version does not contain the version of Python and the installed packages. Also, a model can use the present time or the time zone of the computer. [CI.md](CI.md#shared-code-in-a-monorepo) lists the files that need a review.
- **An earlier input.** A process runs all inputs. If the first input loads a module, the module is there for all later ones. So a missing `import` can stay unnoticed.
- **The start of a program.** `sys.argv` and `__main__` are not the ones of your program. If a function reads a file next to its start file, the test uses another folder. Use `__file__` of the module, or a parameter.
- **Side effects.** Each function runs at least two times for each input. Nothing stops it from writing a file or using the network. All tests run after the proofs and after the comparison with the base version, so they cannot change these results. But the next test finds the files that an earlier one wrote.
