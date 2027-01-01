# Use py-fv in CI

CI runs one command and reads its exit code. If the code is incorrect, the job fails before the code reaches production.

## Example

This is the model of the `billing` case. A person reviewed it:

```python
def additional_charge(price: Cents, paid: Cents) -> Cents:
    return max(price - paid, 0)
```

A pull request changes the production code. The developer does not subtract `paid`:

```diff
 def additional_charge(price: Cents, paid: Cents) -> Cents:
-    return price - paid if paid < price else 0
+    return price if paid < price else 0
```

The types are correct, so a type checker finds no error. Unit tests can also miss the error, because it occurs only for a partial payment:

| Input | Code | Model | Equal |
| --- | --- | --- | --- |
| `paid = 0` | `price` | `price` | Yes |
| `0 < paid < price` | `price` | `price - paid` | **No** |
| `paid >= price` | `0` | `0` | Yes |

CI runs this command:

```bash
uv run pyfv . --base HEAD^1
```

The job fails with exit code 1:

```
billing: FAILED (2/3 goals)
  refuted: result equals the model (z3: refuted, cvc5: refuted)
    paid=1, price=2

Specification compared with HEAD^1 (184c189):
billing: MODEL UNCHANGED
```

To correct the error:

1. Read the values. For `price=2` and `paid=1`, the code returns 2, but the model returns 1.
2. Find which side is incorrect. Here, it is the code.
3. Correct the code and push it. CI runs again.

The job now passes with exit code 0:

```
billing: PROVED (3/3 goals)

Specification compared with HEAD^1 (184c189):
billing: MODEL UNCHANGED
```

If the business rule changed, the model is incorrect. Then refer to [When a business rule changes](#when-a-business-rule-changes).

## Protect the model

A pull request can change the code and the model together. Then the two can agree, but both can be wrong. The option `--base` finds this:

```bash
pyfv PROJECT --base origin/main
```

py-fv compares your files with the last common commit of `HEAD` and `origin/main`.

## What py-fv compares

The **specification** of a case has these parts:

- The registration in `pyproject.toml`.
- Each file of the git repository that py-fv reads for the model and the rules. This includes the shared types, because a proof assumes them.
- For a case with only [generated tests](TESTS.md#protect-the-tests): each file of the repository that the import of the model loads.

Comments and formatting are not a change. For a proof, an `import` that the model does not use is not a part of the specification.

| Message | Meaning | Approval necessary |
| --- | --- | --- |
| `MODEL UNCHANGED` | The proof uses the same model as the base version. | No |
| `NEW CASE` | The base version does not have this case. Review the model. | No |
| `MODEL CHANGED` | The specification is different. The message names the files. A file can also have the same content in another package. Then its relative imports can have another meaning. The message also names each change of the required methods and of the [plan of the tests](TESTS.md#the-inputs), and [what the new version does not check any more](GATE.md#a-weaker-check). | Yes |
| `CASE REMOVED` | py-fv no longer checks this function. | Yes |
| `SPECIFICATION CHANGED` | The TLA+ files, the registration or the Python models of a system are different. | Yes |
| `SYSTEM REMOVED` | py-fv no longer checks this system. | Yes |
| `PROJECT REMOVED` | Another project of the repository no longer registers a case or a system. Perhaps its cases moved to your project. Then they look new here. Compare the old and the new models. | Yes |
| `CHANGED IN ANOTHER PROJECT` | Your project has a new case or system. At the same time, another project removed one, or registered it in a different way. Compare the old and the new models. | Yes |
| `PROJECT NOT COMPARED` | The base registration of another project is not correct, and this registration changed. So its old cases are not known. | Yes |
| `MODEL NOT COMPARED` | The models of the base version do not run here, for example because the change removes a package or a git submodule. So their meaning is not known. | Yes |
| `MODEL NOT COMPARED`, with the path of an installed package | Python uses the model or the rules from this package, and not from the repository. So git does not show a change of them. | Yes. Put the model into the repository, or install it as editable. |
| `MODEL NOT COMPARED`, for a case with only [generated tests](TESTS.md#protect-the-tests) | The model uses something outside its own files, for example `pathlib` or an installed package. So an equal text can have another meaning. The message names each part. | Yes. Put the data into a Python file, and use only [these modules](TESTS.md#python-modules-for-a-model). |
| `MODEL DEPENDS ON THE CODE` | The model uses the file of the production function. So a change of the code can also change the model. | Yes. Correct the model. |

### Shared code in a monorepo

A model can use code outside the project folder, for example with `PYTHONPATH`, a symbolic link or an editable package. py-fv compares these files too.

For the base version, py-fv makes a temporary checkout with `git worktree`, and it removes this checkout at the end. The base version uses the same folders in it, with its own files and links. For example, `pyfv current --base main` compares the target of the link `current` in each version. But an operating system gives the current folder without links: after `cd current`, py-fv compares only the folder that is the target now. So write the link in the command. It also gets the submodules, if they are available. Files that are not in git, such as a virtual environment or a generated file, come from the new version. If the model itself uses such a file, py-fv always reports `MODEL CHANGED`.

If an environment variable contains the path of a file in git, for example `PWD` or `APP_CONFIG`, the base version gets the path of its own file.

> **Limit:** git does not contain the environment of a CI job. So the base version runs with the environment of the new version. py-fv does not notice if a pull request changes this environment, and the model then uses another file. Code owners must review the files that make the environment:
>
> - the workflow files, for example with a new value of `PYTHONPATH`
> - the lock file, and the build settings of a package that is installed as editable, for example the folder of its source code in `pyproject.toml`
> - a build step that writes a file outside git, if the program uses this file to choose another module
> - files that Python loads at its start, such as `sitecustomize.py` and `.pth` files

If py-fv cannot do the check, the exit code is 2:

| Message | Correction |
| --- | --- |
| `HEAD and REF have 2 common versions` | This occurs after a hotfix that is in both branches. git cannot say in which version your work started. Merge REF into your branch. |
| `the history is not complete` | The clone is not deep enough. Use `fetch-depth: 0`, or `HEAD^1` on the merge commit of a pull request. |
| `this is a sparse checkout` | Some files are not on the disk, so another project could lose a case unnoticed. Use a complete checkout. |
| `X is a submodule of Y` | The base version belongs to the outer repository. Check the submodule in its own clone. |
| `X.tla does not exist` | The specification of a registered system is not here. Perhaps its submodule is missing. |
| `the package X is installed as a copy` | Install the package as editable. With uv, use a workspace, or add `editable = true` to the source. |
| `X is not in this git repository` | Move the file into the repository. If it is a package, you can also install it from a lock file. |
| `The code and the model must be independent` | The model or a rule uses the production function, or this function uses the model. Write both independently. Otherwise the proof is trivial. |
| `the program stops its process` | The import of the project ends Python, for example with `os._exit`. Remove this from the import. |
| `files changed during the import of the project: X` | The import of your project changes a file or a folder. Then the processes of py-fv could load different files. Make a generated file or a cache in a step before the check. Open a log file in the function that starts your program, and not during the import. If another tool made the file at the same time, for example an editor, run the check again. |
| `Cannot compare with REF: files changed during the import of the project: X` | An old model does this, and the new code would then start in another state. Correct the import, and check this pull request without `--base`. A code owner must compare the models. |
| `py-fv cannot list these folders of the project: X` | Your program can use a file in X if it knows the name, but py-fv cannot see a new file there. Give this user the right to read the folder. |
| `the import of the project starts another program: X` | py-fv cannot see which files this program changes. Start it in a function, and not during the import. For example, read the version of a package with `importlib.metadata`, and not with `git`. |
| `another audit hook of this Python blocks the one of py-fv` | A `sitecustomize.py` or a security tool forbids new audit hooks. Then py-fv cannot see what the import changes. Run py-fv in an environment without this tool. |
| `the import of the project needs more than 300 seconds` | py-fv imports all registered modules of a version together. Perhaps one of them waits for another program. Remove this from the import. |
| `the import of the project does something else in a new Python that only imports X` | X means something else, or its import fails, if Python did not load another module of your project before. Add the missing `import` to X, or remove the dependence. |
| `Python imports X from Y, and not from Z` | Another package has the same name as a folder of your project. Rename the folder, or add `__init__.py` to it. This rule is also for the helpers and types of a model. |
| `py-fv cannot read X` | The model or one of its types is outside the supported subset. For example, a limit comes from a data file or from an environment variable. Write the limit in the Python file. |

If the folder of the shared code moves, py-fv reports `MODEL CHANGED`.

The model can use types and functions of an installed package. py-fv reports `MODEL CHANGED` if the new version selects another installed file for them, for example with a change of `sys.path`. Both versions use the installed packages of the present CI job. So py-fv does not notice a new version of a package. The lock file shows this change, so code owners must review it. The model, the rules and the production function themselves must be files of the repository. If Python loads the production function from an installed package, the verdict is `NOT TRANSLATABLE`, because the package can be an old copy. The verdict is the same if the code or the model uses any other file from an installed copy of the project.

### The old model

To compare the versions, py-fv imports the models of both, each version in a process of its own. So the top-level code of an old model runs too, but not the old production code.

For a changed model, py-fv also checks the new code with the old files of the specification:

| Message | Meaning |
| --- | --- |
| `The new code agrees with the old specification` | The change of the model did not change the results. |
| `The new code agrees with the old specification, if it uses the old version of X` | The code also uses the file X, and this file changed. This is not a proof about the exact new code. |
| `The new code does not agree with the old specification` | The results are different for some inputs. If the message also contains `if it uses the old version of X`, this is not certain for the exact new code. |
| `py-fv does not know whether the new code agrees with the old specification` | A goal failed, but this does not show different results. For example, the loop totals have new names, or a failure inside a loop starts from totals that no input reaches. |
| `The new code does not run with the old specification`, `The new code does not use the files of the old specification` or `The old specification does not fit into the folders of the new code` | This check is not possible. For example, the new version has another link, or an old file is a folder now. Perhaps the import of the new code also changed something that selects the files of the old model, for example in a database. |
| `py-fv does not know whether the new code agrees with the old specification, because an earlier check changed something` | The new code with the old types of another case changed a file during its import. So each later check of this kind would start in another state. |
| `The old specification contains X, the file of the code` | This check is not possible, because it would use the old code. |

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Each case has a success for each [required method](TESTS.md), and no approval is necessary. |
| 1 | A required proof or test failed. |
| 2 | The check cannot run, it is not complete, or it checked nothing. |
| 3 | A person must approve a changed specification. |

The option [`--gate`](GATE.md#what-is-different-from-the-usual-rules) uses the same codes with stricter rules.

The option `--format json` prints the same results for a program. It does not change the exit code. The [report guide](REPORT.md) describes the format. A proof never calls your functions. Only the option [`--replay`](REPLAY.md) and the cases that require [generated tests](TESTS.md) do this.

## Set up GitHub Actions

This repository uses the same steps in [`prove.yml`](../.github/workflows/prove.yml).

1. Add py-fv to your project. It is not on PyPI, so install it from GitHub:

   ```bash
   uv add --dev "py-fv @ git+https://github.com/barkain/py-fv"
   ```

2. Commit `pyproject.toml` and `uv.lock`. The lock file keeps the same version of py-fv in CI.
3. Add this workflow to your project:

   ```yaml
   name: pyfv
   on:
     pull_request:
       types: [opened, synchronize, reopened, labeled, unlabeled]
   permissions:
     contents: read
   jobs:
     prove:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v7
           with:
             fetch-depth: 2 # the merge commit and its parents
         - uses: astral-sh/setup-uv@v10.4.2
         - run: uv sync --locked
         - name: Prove the code and protect the models
           env:
             ACCEPT: ${{ contains(github.event.pull_request.labels.*.name, 'model-change-approved') && '--accept-model-changes' || '' }}
           run: uv run pyfv . --base HEAD^1 $ACCEPT
   ```

4. Add the label `model-change-approved` to the repository.
5. Add the owners of the specification to `.github/CODEOWNERS`:

   ```
   /models/          @your-org/billing-owners
   /specs/           @your-org/billing-owners
   /shop/domain.py   @your-org/billing-owners
   /pyproject.toml   @your-org/billing-owners
   /uv.lock          @your-org/billing-owners
   /.github/         @your-org/billing-owners
   ```

6. In the branch protection rules, make the `prove` job a required check.
7. In the same rules, require a review from code owners.
8. Also select the option that cancels an approval after a new commit.

The label only tells the job that a person approved the change. It stays on the pull request after new commits. The review of the code owners is the real protection, so do steps 6 to 8.

If your project has TLA+ systems, add `--tla` to the command. The GitHub runners have Java.

The option [`--gate`](GATE.md) uses stricter rules. For example, a new case then needs a review too, and a missing `--tla` is an error. It also prints one decision for the complete project. It does not accept `--accept-model-changes`, so it cannot replace this job yet. But you can add it as a second job that is not required.

For other CI systems, use the same command. `HEAD^1` is correct only if CI checks out a merge commit. If it does not, use your main branch: `--base origin/main`. Then CI must also get the history of that branch.

## When a business rule changes

1. Change the model and the code in the same pull request.
2. The job stops with exit code 3 and shows the difference from the old model.
3. A code owner reviews the model.
4. The code owner adds the label. The job runs again.

> **Warning:** This check finds errors and changes that nobody reviewed. It does not protect you from hostile code, because py-fv imports the project.
