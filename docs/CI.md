# Use py-fv in CI

A pull request can change the code and the model together. Then the two can agree, but both can be wrong. The option `--base` finds this:

```bash
pyfv PROJECT --base origin/main
```

py-fv compares your files with the last common commit of `HEAD` and `origin/main`.

## What py-fv compares

The **specification** of a case has these parts:

- The registration in `pyproject.toml`.
- The files of the model and the rules.
- All project files that these files import. This includes the shared types, because a proof assumes them.

Comments and formatting are not a change.

| Message | Meaning | Approval necessary |
| --- | --- | --- |
| `MODEL UNCHANGED` | The proof uses the same model as the base version. | No |
| `NEW CASE` | The base version does not have this case. Review the model. | No |
| `MODEL CHANGED` | The specification is different. | Yes |
| `CASE REMOVED` | py-fv no longer checks this function. | Yes |
| `MODEL DEPENDS ON THE CODE` | The model imports the production code. The proof has no value. | Yes. Correct the model. |

For a changed model, py-fv also checks the new code against the old model. If they do not agree, the message shows values that cause a difference.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | py-fv proved all goals, and no approval is necessary. |
| 1 | py-fv did not prove a goal. |
| 2 | The check cannot run. |
| 3 | A person must approve a changed specification. |

## Set up GitHub Actions

This repository uses the same steps in [`prove.yml`](../.github/workflows/prove.yml).

1. Add this workflow to your project:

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

2. Add the label `model-change-approved` to the repository.
3. Add the owners of the specification to `.github/CODEOWNERS`:

   ```
   /models/          @your-org/billing-owners
   /shop/domain.py   @your-org/billing-owners
   /pyproject.toml   @your-org/billing-owners
   /uv.lock          @your-org/billing-owners
   /.github/         @your-org/billing-owners
   ```

4. In the branch protection rules, make the `prove` job a required check.
5. In the same rules, require a review from code owners.
6. Also select the option that cancels an approval after a new commit.

The label only tells the job that a person approved the change. It stays on the pull request after new commits. The review of the code owners is the real protection, so do steps 4 to 6.

## When a business rule changes

1. Change the model and the code in the same pull request.
2. The job stops with exit code 3 and shows the difference from the old model.
3. A code owner reviews the model.
4. The code owner adds the label. The job runs again.

> **Warning:** This check finds errors and changes that nobody reviewed. It does not protect you from hostile code, because py-fv imports the project.
