"""Each test is a finding of the ninth review of `--replay`, or another form of the mistake.

A report is about one version of all files. And a saved input tells more than the program that ran.
"""

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from projects import Json, outcomes, replayed, report_of, write_case
from shop.domain import Bill
from test_replay import CODE, HASH, MODEL
from test_replay_review import F, returns
from test_replay_review_2 import PAIR, RETURNS_PAIR, goals_of, write
from test_replay_review_3 import rejected
from test_replay_review_4 import WRONG, as_proved, codes, reasons
from test_replay_review_7 import HASHES, KEEP, refused, say_proved, subject_in, twins
from test_replay_review_8 import helper, reports, saved_for

from pyfv.config import Case
from pyfv.inputs import Input, InputError, Reported, check_goals
from pyfv.proving import Report, Translation, field_in, fields_of, name_of_goal
from pyfv.reports import Proof
from pyfv.schema import INPUT, check_form
from pyfv.solve import Problem
from pyfv.strict_json import FormError
from pyfv.versions import versions_in
from pyfv.worker import Identity

__all__ = ["helper", "twins"]  # fixtures

NO_HASH = {"specification": None, "program": None}
OLD_HASHES = {"specification": "1" * 64, "program": "2" * 64}
OTHER = "f" * 64
RULES = "def r(result: int, x: int) -> bool:\n    return result == x\n"


def write_cases(project: Path, **cases: str) -> None:
    """Register `name="code model"` or `name="code model rules"`, each with a module and `:f`."""
    lines = ["[tool.pyfv.cases]"]
    for name, functions in cases.items():
        parts = zip(("code", "model", "rules"), functions.split(), strict=False)
        lines.append(f"{name} = {{ {', '.join(f'{key} = "{part}"' for key, part in parts)} }}")
    (project / "pyproject.toml").write_text("\n".join(lines) + "\n")


# --- 1: a proof of another case with the same model ---------------------------------------------


CASES = {
    "f": "implementation:f reference:f",
    "same_model": "other:f reference:f",
    "other_rules": "other:f reference:f rules:r",
    "same_code": "other:f second:f",  # only another case connects it with the model
    "unrelated": "flags:f flags:g",
}


@pytest.fixture
def related(tmp_path: Path) -> tuple[Path, Json]:
    """Only the last case has another signature than the case `f`."""
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    (project / "other.py").write_text(MODEL.replace("return x", "return x + 2"))
    (project / "second.py").write_text(MODEL)
    (project / "rules.py").write_text(RULES)
    flags = "def f(x: bool) -> bool:\n    return x\n\n\ndef g(x: bool) -> bool:\n    return not x\n"
    (project / "flags.py").write_text(flags)
    write_cases(project, **CASES)
    return project, report_of(project)


def test_a_genuine_report_about_related_cases(related: tuple[Path, Json], tmp_path: Path) -> None:
    project, report = related
    write(tmp_path / "all", report)
    for name in CASES:
        found = report_of(project, "--only", name, "--replay", "all")
        assert (codes(found), replayed(found)["confirmation"]) == ([], "confirmed"), name


@pytest.mark.parametrize("hashes", [{}, NO_HASH, OLD_HASHES])
@pytest.mark.parametrize("name", ["same_model", "other_rules", "same_code"])
def test_arguments_that_the_model_cannot_have(
    related: tuple[Path, Json], tmp_path: Path, name: str, hashes: Json
) -> None:
    project, report = related
    subject = subject_in(report, name)
    subject["fingerprints"] |= hashes
    [argument] = goals_of({"subjects": [subject]})[0]["witness"]["arguments"]
    argument |= {"type": "bool", "value": True}
    for goal in goals_of({"subjects": [subject]}):
        goal["display_values"] = {}
    write(tmp_path / "all", report)
    found = report_of(project, *KEEP)
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    reasons = ("x has another type than int", HASHES)
    assert any(reason in found["issues"][0]["message"] for reason in reasons)
    assert not (tmp_path / "keep").exists()


def test_the_same_change_in_an_older_report(related: tuple[Path, Json], tmp_path: Path) -> None:
    """A report about another version can be about a model with other parameters."""
    project, report = related
    write(tmp_path / "all", report, "new.json")
    for number, name in enumerate(CASES):
        model = "a" if name in ("f", "same_model") else str(number)
        hashes = {"specification": model * 64, "program": f"b{number}" * 32}
        subject_in(report, name)["fingerprints"] = hashes
    [goal] = goals_of({"subjects": [subject_in(report, "same_model")]})
    goal["witness"]["arguments"][0] |= {"type": "bool", "value": True}
    goal["display_values"] = {}
    write(tmp_path / "all", report, "old.json")
    assert sorted(outcomes(report_of(project, *F, "--replay", "all"))) == ["different", "stale"]


@pytest.mark.parametrize("hashes", [{}, NO_HASH])
@pytest.mark.parametrize("status", ["refuted", "proved"])
def test_a_field_that_the_model_does_not_have(tmp_path: Path, status: str, hashes: Json) -> None:
    """Also a proved goal is a statement about the model."""
    project = write_case(
        tmp_path / "project", RETURNS_PAIR.format("x + 1", "x"), RETURNS_PAIR.format("x", "x")
    )
    (project / "pairs.py").write_text(PAIR)
    (project / "other.py").write_text(RETURNS_PAIR.format("x", "x + 1"))
    write_cases(project, f=CASES["f"], g=CASES["same_model"])
    report = report_of(project)
    write(tmp_path / "all", report)
    assert outcomes(report_of(project, *KEEP)) == ["different"]
    subject = subject_in(report, "g")
    subject["fingerprints"] |= hashes
    [goal] = [g for g in goals_of({"subjects": [subject]}) if g["status"] == status]
    goal |= {"name": "result.c equals the model", "result_path": ["c"]}
    write(tmp_path / "all", report)
    reason = "g: result.c equals the model: the result of the model does not have this field"
    assert refused(project, f"all/report.json: {reason}")


def test_a_program_without_a_hash_and_the_same_model(tmp_path: Path) -> None:
    """py-fv cannot always read the complete module of the code. So a hash can really be missing."""
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    long = f"table = {' + '.join(['1'] * 2000)}\n"
    (project / "other.py").write_text(MODEL.replace("return x", "return x + 2") + long)
    write_cases(project, f=CASES["f"], g=CASES["same_model"])
    report = report_of(project)
    assert subject_in(report, "g")["fingerprints"] == NO_HASH
    assert subject_in(report, "g")["methods"]["prove"]["summary"] == "FAILED"
    write(tmp_path / "all", report)
    assert outcomes(report_of(project, *KEEP)) == ["different"]


# --- The same code and model, but other rules ----------------------------------------------------


@pytest.fixture
def with_rules(tmp_path: Path) -> tuple[Path, Json]:
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    (project / "rules.py").write_text(RULES)
    write_cases(project, f=CASES["f"], g=f"{CASES['f']} rules:r")
    return project, report_of(project)


@pytest.mark.parametrize("selected", ["f", "g"])
def test_the_same_goals_with_other_rules(
    with_rules: tuple[Path, Json], tmp_path: Path, selected: str
) -> None:
    project, report = with_rules
    [other] = {"f", "g"} - {selected}
    options = ("--only", selected, "--replay", "all", "--save", "keep")
    write(tmp_path / "all", report)
    assert outcomes(report_of(project, *options))[0] == "different"

    goal = goals_of({"subjects": [subject_in(report, other)]})[0]
    genuine = json.dumps(goal)
    goal["witness"]["arguments"][0]["value"] = "5"
    goal["display_values"] = {}
    write(tmp_path / "all", report)
    found = report_of(project, *options)
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])

    goal |= json.loads(genuine)
    say_proved(report, other)
    write(tmp_path / "all", report)
    found = report_of(project, *options)
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    assert f"{other}: result equals the model" in found["issues"][0]["message"]


def test_other_rules_in_another_version(with_rules: tuple[Path, Json], tmp_path: Path) -> None:
    """The proof of `g` is about an older code. So it says nothing about the present goals."""
    project, _ = with_rules
    write(tmp_path / "all", report_of(project, *F), "now.json")
    (project / "implementation.py").write_text(MODEL)
    write(tmp_path / "all", report_of(project, "--only", "g"), "old.json")
    (project / "implementation.py").write_text(CODE.format(WRONG))
    assert outcomes(report_of(project, *KEEP)) == ["different"]


@pytest.fixture
def saved_with_rules(with_rules: tuple[Path, Json], tmp_path: Path) -> tuple[Path, Json]:
    """Return the project and the saved input of `g`. The folder `all` has the report of both."""
    project, report = with_rules
    write(tmp_path / "all", report)
    assert outcomes(report_of(project, "--only", "g", *KEEP[2:])) == ["different"]
    [file] = (tmp_path / "keep").iterdir()
    data: Json = json.loads(file.read_text())
    file.unlink()
    assert data["specification"] != subject_in(report, "f")["fingerprints"]["specification"]
    return project, data


def test_a_saved_input_with_other_rules(
    saved_with_rules: tuple[Path, Json], tmp_path: Path
) -> None:
    """The report shows that both hashes are about the same version. So `f` has the same results."""
    project, data = saved_with_rules
    write(tmp_path / "keep", data)
    assert outcomes(report_of(project, *F, "--replay", "all")) == ["different"]
    origin = data["origin"]
    for change, reason in (
        ({"expected": returns(9)}, "the model returns 0, but in keep/report.json it returns 9"),
        ({"origin": origin | {"code": returns(9)}}, "the code returns 1, but"),
    ):
        write(tmp_path / "keep", data | change)
        found = report_of(project, *KEEP)
        assert (outcomes(found), replayed(found)["confirmation"]) == (["unstable"], "unstable")
        assert reason in reasons(found)
    write(tmp_path / "keep", data | {"expected": origin["code"]})
    assert refused(project, "both results are equal, so there is no difference")


@pytest.mark.parametrize("place", ["program", "reports"])
def test_a_difference_with_other_rules(
    saved_with_rules: tuple[Path, Json], tmp_path: Path, place: str
) -> None:
    """The saved input says that this code had a difference for x=5."""
    project, data = saved_with_rules
    present = data["origin"]["program"]
    data["arguments"][0]["value"] = "5"
    data |= {"expected": returns(5)}
    data["origin"] = {
        "references": data["origin"]["references"],
        "program": present if place == "program" else OTHER,
        "reports": reports(present if place == "reports" else OTHER),
    }
    write(tmp_path / "keep", data)
    assert refused(project, "keep/report.json: ")
    data["origin"] |= {"program": OTHER, "reports": reports(OTHER)}
    write(tmp_path / "keep", data)
    assert outcomes(report_of(project, *KEEP)) == ["different"]


def test_two_saved_inputs_that_do_not_run(
    saved_with_rules: tuple[Path, Json], tmp_path: Path
) -> None:
    """Both are about the present model and x=5, but they name different results."""
    project, data = saved_with_rules
    data["arguments"][0]["value"] = "5"
    data["origin"] = {"references": data["origin"]["references"], "program": OTHER}
    write(tmp_path / "keep", data | {"expected": returns(5)}, "g.json")
    specification = subject_in(report_of(project, *F), "f")["fingerprints"]["specification"]
    data |= {"case": "f", "specification": specification, "expected": returns(9)}
    data["origin"]["references"]["rules"] = None
    write(tmp_path / "keep", data, "f.json")
    assert refused(project, "keep/f.json and keep/g.json have different results for one input")


def test_a_false_proof_with_other_rules_in_its_own_report(
    with_rules: tuple[Path, Json], tmp_path: Path
) -> None:
    """The other report shows what the hashes of `g` mean."""
    project, report = with_rules
    false = as_proved(report_of(project, "--only", "g"))
    write(tmp_path / "all", report_of(project, *F), "f.json")
    write(tmp_path / "all", false, "g.json")
    assert outcomes(report_of(project, *KEEP)) == ["different"], "nobody knows these hashes"
    write(tmp_path / "all", report, "f.json")
    assert refused(project, "all/g.json: g: result equals the model")


def test_another_signature_in_its_own_report(related: tuple[Path, Json], tmp_path: Path) -> None:
    project, report = related
    write(tmp_path / "all", report)
    genuine = json.dumps(report_of(project, "--only", "other_rules"))
    for goal_change, argument_change, reason in (
        ({"display_values": {}}, {"type": "bool", "value": True}, "x has another type than int"),
        (
            {"name": "result.c equals the model", "result_path": ["c"]},
            {},
            "other.json: other_rules: result.c equals the model: the result of the model",
        ),
    ):
        changed = json.loads(genuine)
        [goal] = [goal for goal in goals_of(changed) if goal["is_result"]]
        goal |= goal_change
        goal["witness"]["arguments"][0] |= argument_change
        write(tmp_path / "all", changed, "other.json")
        assert refused(project, reason)


def test_the_hashes_of_the_present_functions() -> None:
    """One report can explain another one. A report about another version explains nothing."""

    def proof(
        rules: str | None, model: str | None, program: str | None, code: str = "implementation:f"
    ) -> Proof:
        functions = Case(code, "reference:f", rules)
        return Proof("f", functions, Report(()), None, model, program)

    case = Case("implementation:f", "reference:f")
    files = [
        [proof("rules:c", "c", "C"), proof("rules:b", "b", "B")],
        [proof(None, "a", "A"), proof("rules:b", "b", "B"), proof("rules:x", None, None)],
        [proof(None, "a", "A"), proof("rules:d", "d", "D", code="other:f")],
        [proof(None, "a", "N"), proof("rules:e", "e", "E")],
        [proof(None, "o", "O"), proof("rules:g", "g", "G")],
        [proof(None, None, None), proof("rules:h", "h", "H")],
    ]
    named = [(Path(str(number)), each) for number, proofs in enumerate(files) for each in proofs]
    for hashes, models, programs in (
        (("a", "A"), {"a", "b", "c", "d", "e"}, {"A", "B", "C"}),
        ((None, None), set[str](), set[str]()),
    ):
        versions = versions_in(case, proof(None, *hashes), named)
        found = {
            n for n, each in versions.contents.items() if versions.is_present(n, each, "model")
        }
        assert {name for name in found if versions.contents[name].code is None} == models
        assert {name for name in versions.contents if versions.is_program(name)} == programs


# --- 2: the goals in a saved input ---------------------------------------------------------------


FIRST, SECOND = "result.a equals the model", "result.b equals the model"
NOT_THERE = "does not have these failed goals for its input"


class Saved:
    """A project with a wrong field `a`, its report, and the saved input of this report."""

    def __init__(self, folder: Path) -> None:
        code, model = RETURNS_PAIR.format("x + 1", "x"), RETURNS_PAIR.format("x", "x")
        self.project = write_case(folder / "project", code, model)
        (self.project / "pairs.py").write_text(PAIR)
        write_cases(self.project, f=CASES["f"], g=CASES["f"])
        write(folder / "all", report_of(self.project, *F))
        assert outcomes(report_of(self.project, *KEEP)) == ["different"]
        [self.file] = (folder / "keep").iterdir()
        self.genuine = self.file.read_text()

    def change(self, *less: str, name: str = "f", ran: Any = ..., **entry: Any) -> None:
        """Change the only entry of `reports`, and perhaps the case and the program that ran."""
        data = json.loads(self.genuine) | {"case": name}
        data["origin"]["reports"][0] |= entry
        data["origin"] |= {} if ran is ... else {"program": ran}
        data["origin"] = {key: part for key, part in data["origin"].items() if key not in less}
        self.file.write_text(json.dumps(data))

    def alone(self) -> Json:
        """Replay only the saved input, without the report that it names."""
        return report_of(self.project, *F, "--replay", "keep")


@pytest.fixture
def saved(tmp_path: Path) -> Saved:
    return Saved(tmp_path)


def test_a_genuine_saved_input(saved: Saved) -> None:
    [entry] = json.loads(saved.genuine)["origin"]["reports"]
    report = (saved.project.parent / "all" / "report.json").read_bytes()
    assert entry["sha256"] == hashlib.sha256(report).hexdigest()
    assert entry["goals"] == [FIRST]
    for name in ("f", "g"):
        saved.change(name=name)
        found = report_of(saved.project, *KEEP)
        assert (codes(found), replayed(found)["confirmation"]) == ([], "confirmed")


@pytest.mark.parametrize("name", ["f", "g"])
@pytest.mark.parametrize("has_code", [True, False])
@pytest.mark.parametrize(
    "entry", [{"goals": [SECOND]}, {"goals": [FIRST, SECOND]}, {"program": OTHER}]
)
def test_an_entry_that_the_report_does_not_have(
    saved: Saved, entry: Json, has_code: bool, name: str
) -> None:
    less = () if has_code else ("code",)
    saved.change(*less, name=name, ran=... if has_code else None, **entry)
    assert refused(saved.project, f"keep/{saved.file.name}: all/report.json {NOT_THERE}")


@pytest.mark.parametrize("name", ["f", "g"])
def test_the_report_has_the_goal_for_another_input(saved: Saved, name: str) -> None:
    saved.change("code", name=name, ran=None)
    text = saved.file.read_text()
    value = json.loads(text)["arguments"][0]["value"]
    saved.file.write_text(text.replace(f'"value": "{value}"', '"value": "7"'))
    assert refused(saved.project, f"keep/{saved.file.name}: all/report.json {NOT_THERE}")


def test_a_renewed_input_with_its_old_report(saved: Saved, tmp_path: Path) -> None:
    """Somebody approved a new model and renewed the input. The rest of `origin` is history."""
    (saved.project / "reference.py").write_text(RETURNS_PAIR.format("x", "x + 0"))
    present = subject_in(report_of(saved.project, *F), "f")["fingerprints"]["specification"]
    data = json.loads(saved.genuine) | {"specification": present}
    value = data["arguments"][0]["value"]
    text = json.dumps(data).replace(f'"value": "{value}"', '"value": "7"')
    write(tmp_path / "all", json.loads(text), "input.json")
    found = report_of(saved.project, *F, "--replay", "all")
    assert codes(found) == ["incomplete_replay"]
    assert sorted(outcomes(found)) == ["different", "stale"]


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_goal_that_does_not_fail(saved: Saved, name: str) -> None:
    """The report is not here. But the present program has the goal, and it is true."""
    file = f"keep/{saved.file.name}"
    saved.change(name=name, goals=[SECOND], sha256=OTHER)
    assert refused(saved.project, f"{file}: both results are equal, so there is no difference")
    saved.change("code", name=name, ran=None, goals=[SECOND], sha256=OTHER)
    assert refused(saved.project, f"{file}: {SECOND}: the goal does not fail for its input")
    saved.change("code", name=name, ran=None, goals=[SECOND], sha256=OTHER)
    found = saved.alone()
    if name == "g":
        assert codes(found) == ["nothing_checked"]
    else:  # it runs, so Python decides
        assert (codes(found), outcomes(found)) == ([], ["contradiction"])
        assert replayed(found)["confirmation"] == "unstable"


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_goal_that_the_program_does_not_have(saved: Saved, name: str) -> None:
    saved.change(name=name, goals=["result.c equals the model"], sha256=OTHER)
    reason = "this program does not have the goal result.c equals the model"
    assert refused(saved.project, f"keep/{saved.file.name}: {reason}")
    if name == "f":
        assert reason in saved.alone()["issues"][0]["message"]


def test_a_failed_goal_of_the_report_that_is_not_about_the_result(
    helper: tuple[Path, str], tmp_path: Path
) -> None:
    """The report has a failed goal for x=0. But this goal is about the argument of a helper."""
    project, present = helper
    write(tmp_path / "all", json.loads((tmp_path / "now" / "report.json").read_text()), "now.json")
    digest = hashlib.sha256((tmp_path / "all" / "now.json").read_bytes()).hexdigest()
    [entry] = reports(present)
    saved_for(project, "keep", "g", reports=[entry | {"sha256": digest}])
    assert refused(project, f"keep/g.json: all/now.json {NOT_THERE}")


def test_a_goal_of_the_program_that_is_not_about_the_result() -> None:
    """Such a goal has no path. It is not the goal of a complete result."""
    problems = Problem("x >= 0", "", ""), Problem("", "", "", is_result=True, path=("a",))
    identity, functions = Identity(HASH, HASH), Case("implementation:f", "reference:f")
    for path, is_known in ((("a",), True), ((), False)):
        reported = (Reported(OTHER, HASH, (path,)),)
        given = Input("file", "f", HASH, None, functions, (), reported=reported)
        reason = "file: this program does not have the goal result equals the model"
        with nullcontext() if is_known else pytest.raises(InputError, match=reason):
            check_goals([given], identity, Translation(problems))


def test_the_results_of_another_program(saved: Saved) -> None:
    """`code` is about the program that ran. The goals are about the program of the report."""
    data = json.loads(saved.genuine)
    data["case"] = "g"
    data["origin"]["program"] = OTHER
    fields = data["origin"]["code"]["returned"]["fields"]
    fields |= {"a": fields["b"], "b": fields["a"]}
    saved.file.write_text(json.dumps(data))
    assert outcomes(report_of(saved.project, *KEEP)) == ["different"]


def test_a_result_with_another_form(saved: Saved) -> None:
    data = json.loads(saved.genuine)
    data["case"] = "g"
    del data["expected"]["returned"]["fields"]["a"]
    saved.file.write_text(json.dumps(data))
    reason = "the result of the model has no field a"
    assert refused(saved.project, f"keep/{saved.file.name}: {reason}")


@pytest.mark.parametrize(
    "goal",
    ["x", "result", "model rules: r", f"{FIRST} ", "results equals the model", "resultequals"],
)
def test_an_entry_about_something_else(saved: Saved, goal: str) -> None:
    saved.change(goals=[goal])
    message = saved.alone()["issues"][0]["message"]
    assert f"origin.reports: the goal {goal} is not about the results" in message


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ({"goals": []}, "origin.reports[0].goals is too short"),
        ({"program": None}, "origin.reports[0].program must have the type string"),
    ],
)
def test_an_entry_without_a_goal_or_a_program(saved: Saved, entry: Json, reason: str) -> None:
    saved.change(**entry)
    with pytest.raises(FormError) as error:
        check_form(json.loads(saved.file.read_text()), INPUT)
    assert reason in str(error.value)
    found = saved.alone()
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])


def test_a_false_proof_and_a_saved_input_of_its_report(saved: Saved, tmp_path: Path) -> None:
    """The file names another report. So nobody can compare them, but the goal is known."""
    write(tmp_path / "saved", as_proved(report_of(saved.project, *F)))
    write(tmp_path / "saved", json.loads(saved.genuine), "input.json")
    assert rejected(saved.project, "saved/report.json: f: result.a equals the model")


# --- The path in the name of a goal ---------------------------------------------------------------


@pytest.mark.parametrize("path", [(), ("a",), ("first", "a"), ("a", "b", "c")])
def test_the_path_in_the_name_of_a_goal(path: tuple[str, ...]) -> None:
    assert field_in(name_of_goal(".".join(["result", *path]))) == path


@pytest.mark.parametrize("name", ["", "result", "total equals the model", "before the loop: x"])
def test_a_goal_without_a_path(name: str) -> None:
    assert field_in(name) is None


def test_the_fields_of_a_type() -> None:
    assert fields_of(int) == fields_of(bool) == [()]
    assert fields_of(Bill) == [(name,) for name in Bill.__dataclass_fields__]
