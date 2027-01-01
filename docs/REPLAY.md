# Run the code with the input of a failed goal

A failed proof can give an exact input for which the code is wrong. The option `--replay` runs the code and the model with this input, and compares what they really do. You can use it for two things:

1. **Confirm a failure.** Python shows the same difference as the solvers.
2. **Keep a regression.** After a repair, run the same input again.

> **Warning:** A proof never calls your functions. `--replay` does. So use it only for functions without side effects.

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
| `--replay PATH` | Run the functions with the inputs from `PATH`: a JSON report, a saved input, or a folder. In a folder, py-fv reads each file with a name that ends with `.json`, also in its folders. It stops if one of them is not valid, also if this file is about another case. Each case in a file must be [registered](#the-name-of-a-case). It does not read a pipe or a device, and it does not follow a link to another folder. |
| `--only NAME` | The case. `--replay` needs it, because this is the permission to run the functions of the case. |
| `--save FOLDER` | Save each input of a report that shows a difference. py-fv reads the complete folder first, and its files must agree with the ones of `--replay`. The inputs in this folder do not run. The output shows how many there are, and you run them with `--replay FOLDER`. py-fv saves the same input for the same model only one time, also if a person gave the file another name. It never replaces a file. If another input has the name of the file, the new name ends with a number. The folder can have another result for an input that runs. Then this input is `unstable`. |
| `--format json` | Print a [JSON report](REPORT.md#the-result-of-a-replay). |

`--replay` does not work together with `--base`, `--tla` or `--accept-model-changes`. It needs Linux or macOS.

**The project cannot give the permission.** No setting in `pyproject.toml` starts a replay. In CI, write the name of each permitted case into the workflow file, and protect this file.

## The result for each input

| Result | Meaning | Exit code |
| --- | --- | --- |
| `equal` | The code and the model do the same. | 0 |
| `different` | They return different values, or the code raises an error. | 1 |
| `contradiction` | They do the same now. But this exact program had a difference before, in the proof or in an earlier replay. A file that does not run can also say this. So py-fv, a solver or the environment is wrong. | 1 |
| `unstable` | A function did not always do the same. For example, the module of the model changes a value that the code uses, or an `import` is missing. Or a saved input says something else about the present model or exactly this program, also one that does not run. | 1 |
| `model error` | The model raises an error, or its result has a type that py-fv cannot compare. A person must look at the model. | 1 |
| `no input` | A goal of the report is not proved, but no comparison of results can confirm it. For example, it is about the argument of a helper function or the middle of a loop, or a solver gave no answer. Or the proof failed without any goal, or it did not run. Or the report has a [generated test](TESTS.md) without a success. `--replay` cannot use the inputs of a test yet. | 1 |
| `stale` | The input or the goal belongs to another version of the model. This is more important than `no input`. | 2 |
| `failed` | A process gave no correct answer. For example, the time was over, the process stopped, or the arguments are not valid. Or the code used the model, or it returned [another class with the same name](#how-it-works). | 2 |

If the run has no issue, the exit code is the highest one of all inputs. It is 0 only if there is at least one input, and all of them are `equal`.

With an [issue](REPORT.md#issues), the exit code is always 2, also if each input has a result. For example, py-fv can run all inputs, but it cannot save one of them (`not_saved`). So a program must look at the exit code and at `issues`, and not only at the results. [This list](#use-a-confirmation-in-another-program) contains all its checks.

A report about the case gives one result for each goal that is not proved, and at least one if the case is not proved. So it can only disappear from the results if it says that the case is proved.

## How it works

- **One process for each run.** py-fv calls the model and the code in different processes. It calls both two times, so one input needs four new processes. Both functions must do the same in both runs. In the first run, a process imports only the module of its own function. In the second run, it imports all modules of the case, in the same order as the proof. So a replay also notices a module that changes something in another one. A module can call its own function while Python imports it, for example `example = f(0)`. In the second run, such a call of the model happens in the process of the code, and the opposite too.
- **The first process is like production.** For its own work, py-fv loads many modules of Python, for example `urllib.parse`. A program with only `import urllib` works then, but it fails in production. So the first process of each function loads py-fv only after the last call. Then py-fv checks what happened. This process also has exactly the options of Python and the environment that you gave to py-fv. The second process has the settings of py-fv, and it loads py-fv before the project. If a function depends on this, the result is `unstable`.
- **The recursion limit.** Python limits how many functions can call each other at one time. In production, nobody knows how many other functions already run. So the first process permits a few calls more than Python, and the second one 100 calls less. If a function depends on this, the result is `unstable`.
- **The checker decides.** The processes with your functions only send back what happened, as data with exact types. The process that compares never imports the project.
- **Exact types.** `True` and `1` are different results. For an error, only its class counts, and not its text.
- **Exact classes.** Two processes can only compare the name of a class. So py-fv compares each dataclass in a result with its source file, with the same check as in the proof. For example, `importlib.reload` makes a second class with the same name. Two records of these classes are never equal in Python, also with equal fields. The result is then `failed`, also if only one of the two modules loads the class again. It is also `failed` if the function itself imports the module of the class, because py-fv cannot know if this is the first import.
- **Each goal alone.** Two goals can fail for different fields of a result. An input confirms a goal only if exactly the field of this goal is different.
- **Checked before a run.** The arguments must agree with the names, types and limits of the present model. A text from a file never becomes Python code.
- **The correct files.** Each process compares the hashes of its files with the ones that the checker knows. It also compiles the source again, and never uses old bytecode from `__pycache__`.
- **The correct report.** Each file must be strict JSON in UTF-8, so `NaN` is not permitted. It must have the form of its [schema](../src/pyfv/report.schema.json). Then py-fv calculates each part again that it can calculate. For example, the answers of the solvers give the status of a goal, all goals give the summary, and all summaries give the exit code. The values for a person must also be the exact ones of the input, and the name of a goal must agree with its field. If a part is missing or different, the exit code is 2. So one changed part can never hide a failed goal.
- **The correct goals.** A report about the present program must contain exactly the goals of this program. Each input must break its own goal. No input can break a proved goal. For this check, py-fv uses each exact input in the files, if its names and values are possible for this function: also a saved input, an input of another case, of an older program or of an older model, and the inputs in the folder of `--save`. py-fv puts the values into the goals for this, so no solver searches. This work has its own process, because z3 can stop it if there is not enough memory. If a report contradicts the program, the exit code is 2. A report about another program confirms nothing.
- **Hashes, and not names.** Two cases can have the same functions. Then a file about one of them says something about the other one too. So a hash decides what a file is about, and not the name of the case. All proofs with the hash of the present program must agree with it and with each other. The same model or the same program must have the same result for the same arguments, in all saved inputs and in the run. If a saved input says that the present program had a difference, then its two results must be different, and at least one goal must be false for its arguments. The difference must also appear in a run with the same arguments. If not, the result is `contradiction`, also if the file does not contain what the code did. If the files do not agree about the present model or the present program, the exit code is 2. But only the inputs of the selected case run, and only they can confirm a goal. A saved input with another `specification` is about another model. So its `origin` says nothing about the present program.
- **One report, one version.** All proofs in a report are about the same version of the files. A hash is also about one version of its functions, and always about the same functions. So py-fv connects all files that have an equal hash. Then one present hash says something about the other proofs in these files too, also if they have no hash. In one report, equal functions must have equal hashes, or all of them have no hash. Each proof with a function of the case must have the parameters and the result fields of the present model. This is also true for a proof with another code or other rules. Two cases can also have the same model, but other rules. Then their hashes are different, but such a report shows that both are about the present model. So the saved inputs of both cases must have the same results. If they also have the same code, then their goals must agree too, except the goals of the rules.
- **The history of a saved input.** A saved input names the reports that it comes from. If one of the files has the hash of such a report, then it must contain a failed goal with exactly this name and program. If the saved input and the report have the same `specification`, then the arguments must be equal too. If somebody renewed the input for another model, then py-fv does not compare them. If something does not agree, the exit code is 2. A file without any proof does not contain this goal, so the exit code is 2 too. If the report is about the present program, then py-fv also puts the arguments into each named goal of this program. This also works without the report. The goal must be false. If the input runs, the field of this goal must be different in Python. If not, the result is `contradiction`.
- **Two independent functions.** Code that calls its own model always gives the same result. py-fv cannot translate each code, so it also looks at what runs: the model must not start in the process of the code, also not through another name of its file. The opposite is also not permitted. In the first run, this includes the import. In the second run, it starts after the import of all modules, because each module can call its own function there.

These limits apply to each process, also to the one that finds the hashes before the first run:

| Limit | Value |
| --- | --- |
| Time, with the import of the project | 30 seconds |
| Memory | 4 GiB of address space, only on Linux |
| Output and written files | 10 MiB for each file |
| Size of the result | 1 MB |

After each run, py-fv also stops the programs that the function started.

## The name of a case

A file with a wrong name for its case would lose its inputs, because a run uses only the inputs of one case. So the exit code is 2 in these situations:

- A file contains a case that `pyproject.toml` does not register. For example, somebody changed the name of the case.
- A file has the functions of the selected case, but the name of another case. This also happens if two cases exchange their functions. Two cases with the same model are permitted.
- The hashes of a file belong to the selected case, but the functions in this file are different.
- A report about all cases, or about the selected case, does not contain this case. For example, py-fv could not read `pyproject.toml`.

Write a new report, or correct the name in the saved input. If a case does not exist any more, delete its files in the same reviewed change.

A run shows the number of inputs that it did not use: inputs of other cases, and inputs in the folder of `--save`. Sometimes a file has other functions than the ones that are registered for its case now. For example, a function moved to another module. Then py-fv cannot know if the name is correct. So it shows the file and the name, and a person must check them.

py-fv also rejects the report of a replay. Its inputs come from another file, so use that one.

## Saved inputs

A saved input is a small JSON file. [`input.schema.json`](../src/pyfv/input.schema.json) describes it, and [`input.json`](reports/input.json) is an example.

- **`specification`** is a hash of the model, its rules, and all their types and helpers. Comments, formatting, the folder and the version of Python do not change it.
- **`expected`** is what the model returned. The model must return it again.
- **`origin`** says where the input comes from. `references` contains the registered functions, `program` is the hash of the program that failed, and `code` is what this program did. Each entry of `reports` has the hash of a report, and the names of its goals that failed for this input. The report can be about another program. Then its goals say nothing about the program that failed here, so each entry also has the hash of its own program. So a saved input can name several programs, and each one had a difference for these arguments: the program in `program` in any part of the result, and the program of a report in the fields of its goals. Another program can add more fields to `origin`, for example the commit.

Put the files into your repository, and let a person review them. Protect the folder: if somebody deletes a file, py-fv cannot know this. A coding agent must not have write access to it.

**When the model changes**, its saved inputs become `stale`, and the exit code is 2. This also happens if only another function in the same file changes. Review each input, and decide:

- The input is still useful: change `specification` to the new hash, and `expected` to the new correct result. The new hash is in the JSON report of a normal check, in `fingerprints.specification`. If the model has another name now, also correct `origin.references`. If a parameter has another name now, also correct `arguments`. The other parts of `origin` stay, because they say what happened before. If the folder already has this input for the new model, delete one of the two files.
- The input is not valid any more: delete the file in the same reviewed change.

## Use a confirmation in another program

For example, a CI job can start a coding agent for a failure that is real. The value `confirmed` alone is not enough for this. The [pilot](../pilot/README.md) is a small program with these checks, for the repair of one case.

The job must have a fixed plan: the project, all required cases and systems with their registered functions, the approved commit, and the files that a repair can change. Nobody who writes the repair can change this plan.

**Before the repair**, this program must check:

1. **Its own runs.** It has both JSON reports, of the proof and of the replay, from its own runs. Nobody who writes the repair can change these files.
2. **The correct case.** Both reports are about the project and a case of the plan. `references` in both reports are the functions in the plan.
3. **Two complete runs.** Both processes stop with the exit code 1. In both reports, `exit_code` is the same number, `complete` is `true`, and `issues` is empty. A replay can be `confirmed` and still have the exit code 2, for example with the issue `not_saved`.
4. **The same report.** `sha256` in `reports` is the hash of the report of the proof.
5. **The same program.** Both `fingerprints` are equal in the two reports.
6. **The same goals.** `inputs` contains exactly the goals of the proof with a `status` other than `proved`.
7. **A saved regression.** Each entry has a file in `saved_as`. This file has the same arguments and the same `specification`.
8. **The strict rules.** Their action is `repair`. For example, an open goal gives `investigate`. See [GATE.md](GATE.md).

**After the repair**, it must check:

1. **Only permitted files.** The repair changes only the files in the plan. `pyproject.toml`, the models, the rules, their types and the saved inputs are never in this list. A change of the registration needs the review of a person who did not write the repair.
2. **One version.** This program starts a new replay and a new proof itself. The replay, the proof and the later merge are about exactly the same commit. `fingerprints.program` of the case is equal in the new reports of the replay and the proof.
3. **The same functions.** `references` in both new reports are exactly the functions in the plan. A regression works for each function that is registered for the case. So somebody can register a correct copy of the function. Then the regressions and the proof pass, but the program still uses the wrong function.
4. **The same specification.** `fingerprints.specification` is still the approved hash. An agent can also change the model until it agrees with the wrong code. The proof then passes, and only this check, `--base` and the `stale` regressions show the change.
5. **The regressions.** No saved file is missing or changed, and their replay stops with the exit code 0.
6. **The complete proof.** A normal run with `--base` and the approved commit stops with the exit code 0, and `subjects` contains everything in the plan. This run does not use `--only`, `--replay` or `--accept-model-changes`. It uses `--tla` if the plan contains a system. A regression is only one input. The option `--base` gives the exit code 3 if the registration of a case changed, or if a case is missing.
7. **Independent helpers.** `not_compared` in the report of the proof is empty, or a person approved it. A function or a constant in `not_compared` belongs to both sides. If the code calls a helper of the model for the complete calculation, each comparison gives equal results.

## Limits

- **Only `int` and `bool` parameters** have exact inputs now, also with `| None`. The result can also be a `Literal` text, a member of an enum or a dataclass. py-fv does not compare a text that is not valid Unicode.
- **py-fv must find the text of the function.** So it does not run, for example, a function with a decorator, or one that calls a local name. The result is then `failed`.
- **Python must be able to import the module of the model alone.** If two modules import each other, this can depend on the order. The result is then `failed`, although the proof works. Import the missing module first in the module of the model.
- **Side effects.** Nothing stops a function from writing a file or using the network. Four runs also cause each side effect four times. Run a replay in a job without passwords or access to production.
- **It is not a sandbox.** The limits stop mistakes. They do not stop a program that wants to do damage. For example, a program can leave the group of its process, and continue to run.
- **A changed file.** py-fv finds many contradictions in files that somebody changed, but not all of them. For example, a person can change the status of a goal, both answers and the witness together. Often, only a new proof can notice this. But a changed file cannot change what Python does: `equal` and `different` always come from a run of both functions with exactly these arguments. So a confirmation belongs only to the file that `reports` names with its hash. See [Use a confirmation in another program](#use-a-confirmation-in-another-program).
- **The code can use the model in another way.** For example, it can start a new Python process, or call a helper function of the model. py-fv notices only the two functions of the case, in the same process.
- **An input that does not run.** If no other input has the same arguments, py-fv cannot know if the two results in this file are correct. It only compares them with the other files, and the arguments with the goals. The output shows how many inputs did not run.
- **A saved input without its report.** A saved input names each report only with its hash. Without the report, py-fv cannot check an entry about another program than the present one.
- **Other cases in a report.** py-fv compares a proof of another case only in the ways that [How it works](#how-it-works) describes. It does not check what such a proof says about functions that the selected case does not have. Two cases with the same functions but other rules have different hashes. Without a report about both, a saved input of one of them says nothing about the other one.
- **The recursion limit.** The two runs permit a different number of calls. So most results that depend on the limit are `unstable`, but not all of them. For example, a function can catch `RecursionError` two times. The import of a module always has the normal limit.
- **The start of a program.** `sys.argv` and `__main__` are not the ones of your program. If a function reads a file next to its start file, the replay uses another folder. Use `__file__` of the module, or a parameter.
- **Two equal runs** do not show that a function is always stable.
- **No rules.** A replay compares only the results. It does not check the rules of the case.
