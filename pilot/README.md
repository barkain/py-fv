# Pilot: a coding agent repairs one case

`repair.py` shows how a program can use py-fv to control a coding agent. The agent gets an input for which the code is wrong, and repairs the code. The program then checks the repair with the replay, the proof and the approved models. It never merges.

This is a pilot, and not a part of the package `pyfv`.

## Try it

You need [uv](https://docs.astral.sh/uv/), Java for TLA+, and [Claude Code](https://code.claude.com/docs). Use a new clone:

```bash
git clone https://github.com/barkain/py-fv demo && cd demo && uv sync
```

```bash
git switch -c work && git apply pilot/defect.patch && git commit -am "Add a defect"
```

```bash
uv run python pilot/repair.py pilot/billing.toml --base main --candidate work --records ../records -- "$PWD/pilot/claude.sh"
```

The run needs about 30 seconds. The exit code is 0 if a repair is ready for the normal review. It is 1 if a person must look at the records. Look at `../records/repair.patch`.

The agent can be any command. It starts in a copy of the repository, and its last argument is the name of a JSON file with the task. [`claude.sh`](claude.sh) and [`AGENT.md`](AGENT.md) are the example for Claude Code. The tests use a scripted agent, so CI needs no language model.

## The plan

[`billing.toml`](billing.toml) is the plan: the project, the case, the files that the agent can change, and the limits. The agent must not be able to change the plan.

| Name | Content |
| --- | --- |
| `project` | The folder with the `pyproject.toml` of the cases. |
| `case` | The case that the agent repairs. |
| `editable` | The files that it can change, from the root of the repository. Never put a model, a rule, a type, `pyproject.toml` or a test here. |
| `attempts` | The largest number of repairs. The default is 3. |
| `minutes` | The time from the start of the first attempt to the end of the last one. The default is 15. The checks after the last attempt can need more time. |
| `tests` | An optional command, for example `["uv", "run", "pytest"]`. It must stop with the exit code 0. |

## How it works

1. **The approved version.** The program proves the commit of `--base` completely. The cases, systems, functions and specifications of this proof are the inventory. Each later version must have the same ones.
2. **The defect.** It runs the proof of the case for `--candidate`, and the replay of each failed goal. The agent starts only if [`decide`](../docs/GATE.md) says `repair`. So each failed goal has an input that gives a different result in Python.
3. **The attempt.** The agent works in a new copy. The program compares all files of this copy before and after the agent. If a file that is not permitted is new, different or missing, it stops. The permissions of a file count too. If not, it copies the permitted files and makes a commit in its own copy.
4. **The check.** The program runs all saved inputs and the proof of the case again. The agent gets another attempt only if an earlier failure is gone or has another result. It then gets all inputs that fail now.
5. **The end.** If the case is proved, the program runs the complete proof with `--base`, TLC if there is a system, and the tests. `repair.patch` is the proposal for a person.

Each check uses a new copy of a commit. The list of checks is in [REPLAY.md](../docs/REPLAY.md#use-a-confirmation-in-another-program).

## When it stops

| Reason | Meaning |
| --- | --- |
| `forbidden_change` | The agent changed another file, or replaced a permitted file by a link. Files that git ignores count too, for example `__pycache__`. Nothing runs then. |
| `no_change`, `agent_failed` | The agent changed no content, or its exit code is not 0. |
| `no_attempts_left`, `no_time_left` | The limits of the plan. |
| `same_failure` | Each earlier failure is still there with the same result, also if there is a new one. |
| `investigate` | A goal is open, the solvers disagree, py-fv does not support the code, a replay is not stable, or a goal has no exact input. |
| `incomplete`, `pyfv_failed` | A run of py-fv has no complete result, for example because of a syntax error. |
| `registration_changed`, `specification_changed`, `wrong_inventory`, `new_helper` | Something that a person approved is different. |
| `complete_proof_failed`, `tests_failed` | The repair broke something else. |
| `base_changed`, `candidate_changed` | A branch moved during the run. |
| `regressions_changed` | A saved input is missing or different. |
| `base_not_proved`, `nothing_to_repair`, `wrong_plan` | The start is not a defect in a proved program, or the plan names an unknown case, or a case that also needs [generated tests](../docs/TESTS.md). |
| `wrong_report`, `wrong_case`, `wrong_base`, `other_program`, `not_saved` | The reports of py-fv do not agree with each other. |
| `hold`, `review` | The rules of `decide` do not permit the result. |
| `error` | A command does not exist, a setting is wrong, or this program has a mistake. `error.txt` has the details. |

A second start with the same folder of records is not possible. So a restart never gives more attempts without a decision by a person.

## The records

| File | Content |
| --- | --- |
| `result.json` | The result, the reason, the commits and the time. |
| `candidate.patch` | The defect: the difference between `--base` and `--candidate`. |
| `regressions/` | Each input that showed a defect. |
| `attempt-1/`, ... | The task, the output and the time of the agent, and all reports of py-fv. The folder `files` has each new or different normal file. `agent.json` also names the links and the missing files. `changes.patch` is the change that py-fv checked. |
| `repair.patch` | The correct repair. This file is missing if there is none. |

The records are sufficient to see the defect again. Apply `candidate.patch` to the approved commit, and replay the folder `regressions`. To see a defect of an attempt, also apply its `changes.patch` and the ones before it. A person can also add these inputs to the repository. The program never does this.

## Limits

- **Only `int` and `bool` parameters.** py-fv has exact inputs only for them. For example, `checkout` has dataclasses as parameters. The program then stops with `investigate`, and the agent does not start.
- **It is not a sandbox.** The agent and the functions of the project run with your permissions. Use a container without passwords, and give the records and this program to another user. `claude.sh` permits only the tools that read and edit files.
- **This is not a measurement.** Claude Code repaired three small defects, each in one attempt of 11 to 14 seconds. This shows that the steps work together. It does not show how often an agent finds a repair.
- **A repair is only as good as the model.** The proof says that the code equals the model. It says nothing about the quality of the code.
- **The program reads the texts of the agent only as data.** They are in the records, and they decide nothing.
