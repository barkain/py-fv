"""A pull request must not weaken the specification unnoticed."""

import subprocess
import sys
from pathlib import Path

import pytest

FILES = {
    "pyproject.toml": """
[tool.pyfv.cases.billing]
code = "shop.billing:charge"
model = "models.billing:charge"
rules = "models.billing:rules"

[tool.pyfv.systems.queue]
spec = "specs/Queue.tla"
operators = { Charge = "models.billing:charge" }
""",
    "specs/Queue.tla": "---- MODULE Queue ----\n====\n",
    "specs/Queue.cfg": "INVARIANT Safe\n",
    "shop/__init__.py": "",
    "models/__init__.py": "",
    "shop/domain.py": """
from typing import Annotated
from annotated_types import Ge, Le

type Cents = Annotated[int, Ge(0)]

def discount(price: Cents) -> Cents:
    return 0
""",
    "shop/billing.py": """
from shop.domain import Cents, discount

def charge(price: Cents, paid: Cents) -> Cents:
    due = price - discount(price)
    return due - paid if paid < due else 0
""",
    "models/billing.py": """
from shop.domain import Cents

def charge(price: Cents, paid: Cents) -> Cents:
    return max(price - paid, 0)

def rules(result: Cents, price: Cents) -> bool:
    return result <= price
""",
}


class Project:
    def __init__(self, path: Path) -> None:
        self.path = path

    def edit(self, file: str, old: str, new: str) -> None:
        text = (self.path / file).read_text()
        assert text.count(old) == 1
        (self.path / file).write_text(text.replace(old, new))

    def add(self, file: str, text: str) -> None:
        (self.path / file).parent.mkdir(parents=True, exist_ok=True)
        (self.path / file).write_text(text)

    def git(self, *arguments: str) -> None:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        command = ["git", *identity, "-c", "commit.gpgsign=false", *arguments]
        subprocess.run(command, cwd=self.path, check=True, capture_output=True)

    def check(self, *options: str, base: str = "main") -> tuple[int, str]:
        command = [sys.executable, "-m", "pyfv.cli", str(self.path), "--base", base, *options]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        return result.returncode, result.stdout + result.stderr


@pytest.fixture
def project(tmp_path: Path) -> Project:
    made = Project(tmp_path / "repository" / "project")  # not the root of the repository
    for file, text in FILES.items():
        made.add(file, text)
    subprocess.run(["git", "init", "-q", "-b", "main", str(made.path.parent)], check=True)
    made.git("add", "-A")
    made.git("commit", "-q", "-m", "base")
    made.git("switch", "-q", "-c", "change")
    return made


def test_no_change_passes(project: Project) -> None:
    code, output = project.check()
    assert code == 0, output
    assert "billing: MODEL UNCHANGED" in output


def test_wrong_code_fails(project: Project) -> None:
    project.edit("shop/billing.py", "return due - paid if", "return due if")
    code, output = project.check()
    assert code == 1
    assert "MODEL UNCHANGED" in output


def weaken_together(project: Project) -> None:
    project.edit("shop/billing.py", "return due - paid if", "return due if")
    project.edit("models/billing.py", "max(price - paid, 0)", "price if paid < price else 0")


def test_code_and_model_weakened_together(project: Project) -> None:
    weaken_together(project)
    code, output = project.check()
    assert "billing: PROVED" in output  # the normal check does not see the problem
    assert code == 3
    assert "models/billing.py" in output
    assert "The new code does not agree with the old model:" in output
    assert "refuted: result equals the model" in output


def test_committed_change_is_seen_too(project: Project) -> None:
    weaken_together(project)
    project.git("commit", "-qam", "weaken")
    assert project.check()[0] == 3


def test_accepted_change_passes_but_stays_visible(project: Project) -> None:
    weaken_together(project)
    code, output = project.check("--accept-model-changes")
    assert code == 0
    assert "MODEL CHANGED" in output


def test_accept_does_not_hide_wrong_code(project: Project) -> None:
    project.edit("shop/billing.py", "return due - paid if", "return due if")
    assert project.check("--accept-model-changes")[0] == 1


def test_equivalent_model_change_tells_the_reviewer(project: Project) -> None:
    project.edit("models/billing.py", "max(price - paid, 0)", "price - min(price, paid)")
    code, output = project.check()
    assert code == 3
    assert "The new code still agrees with the old model." in output


def test_comment_in_the_model_passes(project: Project) -> None:
    project.edit("models/billing.py", "    return max(", "    # never negative\n    return max(")
    assert project.check()[0] == 0


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        pytest.param(
            "shop/domain.py", "Ge(0)]", "Ge(0), Le(0)]", "shop/domain.py", id="smaller type"
        ),
        pytest.param(
            "shop/domain.py", "return 0", "return price * 0", "shop/domain.py", id="shared helper"
        ),
        pytest.param(
            "models/billing.py", "result <= price", "True", "models/billing.py", id="weaker rules"
        ),
        pytest.param(
            "pyproject.toml",
            'rules = "models.billing:rules"\n',
            "",
            "registration: rules",
            id="rules removed",
        ),
        pytest.param(
            "pyproject.toml", "cases.billing", "cases.other", "CASE REMOVED", id="case removed"
        ),
    ],
)
def test_weaker_specification_needs_approval(
    project: Project, file: str, old: str, new: str, message: str
) -> None:
    project.edit(file, old, new)
    code, output = project.check()
    assert code == 3, output
    assert message in output


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        pytest.param("specs/Queue.cfg", "Safe", "Other", "specs/Queue.cfg", id="settings"),
        pytest.param("specs/Queue.tla", "\n====", "\nX == 1\n====", "specs/Queue.tla", id="spec"),
        pytest.param(
            "models/billing.py", "max(price - paid, 0)", "0", "models/billing.py", id="model"
        ),
        pytest.param("pyproject.toml", "Charge =", "Other =", "registration", id="registration"),
        pytest.param("pyproject.toml", "systems.queue", "systems.x", "SYSTEM REMOVED", id="name"),
    ],
)
def test_changed_system_needs_approval(
    project: Project, file: str, old: str, new: str, message: str
) -> None:
    project.edit(file, old, new)
    code, output = project.check("--only", "queue")
    assert code == 3, output
    assert message in output[output.index("Specification compared") :]


def test_all_cases_removed(project: Project) -> None:
    project.add("pyproject.toml", "")
    code, output = project.check()
    assert code == 3
    assert "billing: CASE REMOVED" in output


def test_other_code_function_needs_approval(project: Project) -> None:
    project.add("shop/copy.py", FILES["shop/billing.py"])
    project.edit("pyproject.toml", "shop.billing:charge", "shop.copy:charge")
    code, output = project.check()
    assert code == 3
    assert "registration: code" in output


@pytest.mark.parametrize("file", ["shop/domain/__init__.py", "annotated_types.py"])
def test_new_file_that_hides_a_module(project: Project, file: str) -> None:
    source = FILES["shop/domain.py"].replace("Ge(0)]", "Ge(0), Le(0)]")
    library = "from dataclasses import dataclass\n" + "".join(
        f"\n@dataclass\nclass {name}:\n    {name.lower()}: int\n" for name in ("Ge", "Le")
    )
    project.add(file, source if "domain" in file else library)
    code, output = project.check()
    assert file in output
    assert code != 0


def test_model_that_uses_the_code(project: Project) -> None:
    project.add(
        "models/billing.py",
        "from shop.billing import charge as code\nfrom shop.domain import Cents\n\n"
        "def charge(price: Cents, paid: Cents) -> Cents:\n    return code(price, paid)\n\n"
        "def rules(result: Cents, price: Cents) -> bool:\n    return result <= price\n",
    )
    code, output = project.check()
    assert "billing: PROVED" in output
    assert "MODEL DEPENDS ON THE CODE" in output
    assert code == 3


def test_new_case_is_reported(project: Project) -> None:
    registration = FILES["pyproject.toml"]
    case = registration[: registration.index("[tool.pyfv.systems")]
    project.add("pyproject.toml", registration + case.replace("cases.billing]", "cases.second]"))
    code, output = project.check()
    assert code == 0
    assert "second: NEW CASE" in output


def test_unknown_base_is_an_error(project: Project) -> None:
    code, output = project.check(base="missing")
    assert code == 2
    assert "Cannot compare" in output
