# Run the code with the input of a failed goal

A failed proof can give an exact input for which the code is wrong. The option `--replay` runs the code and the model with this input, and compares what they really do. You can use it for two things:

1. **Confirm a failure.** Python shows the same difference as the solvers.
2. **Keep a regression.** After a repair, run the same input again.

> **Warning:** A normal check never calls your functions. `--replay` does. So use it only for functions without side effects.

A replay is about single inputs. It is never a proof, and it does not replace one.

## Example

In the [billing example](../examples/README.md), replace `price - paid` by `price` in the code. Then the proof fails. Save the report:

```bash
pyfv examples --only billing --format json > report.json
```

Run the input of the failed goal, and save it as a regression:

```bash
pyfv examples --only billing --replay report.json --save regressions
```

```text
billing: DIFFERENT RESULTS (0/1 inputs are equal)
  different: price=2, paid=1 (result equals the model)
    the model returns 1, and the code returns 2
    saved in regressions/billing-615d673f1a9b23cc.json
  This is not a proof. Run the check again without --replay.
```

Repair the code. Then use the saved input again:

```bash
pyfv examples --only billing --replay regressions
```

```text
billing: SAME RESULTS (1/1 inputs are equal)
  equal: price=2, paid=1
  This is not a proof. Run the check again without --replay.
```

Now the proof must pass too. A wrong repair can be correct for only this one input:

```bash
pyfv examples --only billing
```

## The options

| Option | Meaning |
| --- | --- |
| `--replay PATH` | Run the functions with the inputs from `PATH`: a JSON report, a saved input, or a folder. In a folder, py-fv reads all `.json` files, also in its folders. It stops if it cannot read one of them, or if it finds a link to another folder. |
| `--only NAME` | The case. `--replay` needs it, because this is the permission to run the functions of the case. |
| `--save FOLDER` | Save each input of a report that shows a difference. py-fv reads the complete folder first. It saves the same input for the same model only one time, also if a person gave the file another name. It never replaces a file. If the folder has another result for the same input, the exit code is 2. |
| `--format json` | Print a [JSON report](REPORT.md#the-result-of-a-replay). |

`--replay` does not work together with `--base`, `--tla` or `--accept-model-changes`. It needs Linux or macOS.

**The project cannot give the permission.** No setting in `pyproject.toml` starts a replay. In CI, write the name of each permitted case into the workflow file, and protect this file.

## The result for each input

| Result | Meaning | Exit code |
| --- | --- | --- |
| `equal` | The code and the model do the same. | 0 |
| `different` | They return different values, or the code raises an error. | 1 |
| `contradiction` | They do the same now. But this exact program had a difference before, in the proof or in an earlier replay. So py-fv, a solver or the environment is wrong. | 1 |
| `unstable` | A function did not do the same two times. Or the model does not return the saved value any more. | 1 |
| `model error` | The model raises an error, or its result has a type that py-fv cannot compare. A person must look at the model. | 1 |
| `no input` | A goal of the report failed, but no comparison of results can confirm it. For example, it is about the argument of a helper function, or about the middle of a loop. | 1 |
| `stale` | The input belongs to another version of the model. | 2 |
| `failed` | A process gave no correct answer. For example, the time was over, the process stopped, or the arguments are not valid. Or the code used the model. | 2 |

The exit code is the highest one of all inputs. It is 0 only if there is at least one input, and all of them are `equal`.

## How it works

- **One process for each run.** The model and the code never share a process. py-fv runs both two times, so one input needs four new processes. Both functions must do the same in both runs.
- **The checker decides.** The processes with your functions only send back what happened, as data with exact types. The process that compares never imports the project.
- **Exact types.** `True` and `1` are different results. For an error, only its class counts, and not its text.
- **Each goal alone.** Two goals can fail for different fields of a result. An input confirms a goal only if exactly the field of this goal is different.
- **Checked before a run.** The arguments must agree with the names, types and limits of the present model. A text from a file never becomes Python code.
- **The correct files.** Each process compares the hashes of its files with the ones that the checker knows. It also compiles the source again, and never uses old bytecode from `__pycache__`.
- **The correct report.** The parts of each goal must agree with each other. If the report is about the present program, it must also contain exactly the goals of this program. If not, the exit code is 2. A report about another program confirms nothing.
- **Two independent functions.** Code that calls its own model always gives the same result. py-fv cannot translate each code, so it also looks at what runs: the model must not start in the process of the code. The opposite is also not permitted.

These limits apply to each process, also to the one that finds the hashes before the first run:

| Limit | Value |
| --- | --- |
| Time, with the import of the project | 30 seconds |
| Memory | 4 GiB of address space, only on Linux |
| Output and written files | 10 MiB for each file |
| Size of the result | 1 MB |

After each run, py-fv also stops the programs that the function started.

## Saved inputs

A saved input is a small JSON file. [`input.schema.json`](input.schema.json) describes it, and [`input.json`](reports/input.json) is an example.

- **`specification`** is a hash of the model, its rules, and all their types and helpers. Comments, formatting, the folder and the version of Python do not change it.
- **`expected`** is what the model returned. The model must return it again.
- **`origin`** says where the input comes from: the goals, the result of the code, and a hash of the program that failed. Another program can add more fields here, for example the commit.

Put the files into your repository, and let a person review them. Protect the folder: if somebody deletes a file, py-fv cannot know this. A coding agent must not have write access to it.

**When the model changes**, its saved inputs become `stale`, and the exit code is 2. This also happens if only another function in the same file changes. Review each input, and decide:

- The input is still useful: change `specification` to the new hash, and `expected` to the new correct result. The new hash is in the JSON report of a normal check, in `fingerprints.specification`.
- The input is not valid any more: delete the file in the same reviewed change.

## Limits

- **Only `int` and `bool` parameters** have exact inputs now. The result can also be a `Literal` text or a dataclass. py-fv does not compare a text that is not valid Unicode.
- **py-fv must find the text of the function.** So it does not run, for example, a function with a decorator, or one that calls a local name. The result is then `failed`.
- **Side effects.** Nothing stops a function from writing a file or using the network. Four runs also cause each side effect four times. Run a replay in a job without passwords or access to production.
- **It is not a sandbox.** The limits stop mistakes. They do not stop a program that wants to do damage. For example, a program can leave the group of its process, and continue to run.
- **A changed report.** A person can change the status of a goal, both answers and the witness together. Only a new proof can notice this. So a confirmation belongs only to the file that `reports` names with its hash. The program that uses the confirmation must compare this hash with its own report.
- **The code can use the model in another way.** For example, it can start a new Python process, or call a helper function of the model. py-fv notices only the two functions of the case, in the same process.
- **Two equal runs** do not show that a function is always stable.
- **No rules.** A replay compares only the results. It does not check the rules of the case.
