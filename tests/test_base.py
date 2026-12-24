"""A pull request must not weaken the specification unnoticed."""

import json
import shutil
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
    code, output = project.check(*(() if "REMOVED" in message else ("--only", "queue")))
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


LIMIT = """
import json
from pathlib import Path
from typing import Annotated
from annotated_types import Ge

FILE = Path(__file__).parents[1] / "limits.json"
type Cents = Annotated[int, Ge(json.loads(FILE.read_text()))]
"""

FIND = """
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))
"""


def share_code(project: Project, way: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the code and the model use a file outside the project."""
    root = project.path.parent
    project.add("../common/prices.py", "def discount(price: int) -> int:\n    return price // 20\n")
    for name in ("shop", "models"):
        project.add(
            f"{name}/billing.py",
            "from common.prices import discount\n\n"
            "def charge(price: int) -> int:\n    return price - discount(price)\n",
        )
    if way == "PYTHONPATH":
        monkeypatch.setenv("PYTHONPATH", str(root))
    elif way == "link":
        (project.path / "common").symlink_to("../common")
    elif way == "code":
        project.add("shop/__init__.py", FIND)
        project.add("models/__init__.py", FIND)
    case = FILES["pyproject.toml"].partition("[tool.pyfv.systems")[0]
    project.add("pyproject.toml", case.replace('rules = "models.billing:rules"\n', ""))
    project.git("add", "-A", str(root))
    project.git("commit", "-qm", "share")


@pytest.mark.parametrize("way", ["PYTHONPATH", "link", "code"])
def test_shared_code_outside_the_project(
    project: Project, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    share_code(project, way, monkeypatch)
    code, output = project.check(base="HEAD")
    assert code == 0, output
    assert "billing: MODEL UNCHANGED" in output

    project.edit("../common/prices.py", "// 20", "// 2")
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: PROVED" in output  # the code and the model use the same wrong rule
    assert "agrees with the old model if it uses the old ../common/prices.py" in output


def test_shared_code_outside_the_repository(
    project: Project, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share_code(project, "other", monkeypatch)
    (project.path.parent / "common").rename(tmp_path / "common")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    code, output = project.check(base="HEAD")
    assert code == 2, output
    assert "common.prices is not in this git repository" in output


def test_shared_code_that_is_a_copy(
    project: Project, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share_code(project, "other", monkeypatch)
    site = tmp_path / "site-packages"
    shutil.copytree(project.path.parent / "common", site / "common")
    source = {"url": (project.path.parent / "common").as_uri(), "dir_info": {}}
    for name, text in {
        "METADATA": "Name: common\nVersion: 1\n",
        "RECORD": "common/prices.py,,\n",
        "direct_url.json": json.dumps(source),
    }.items():
        project.add(str(site / "common-1.dist-info" / name), text)
    monkeypatch.setenv("PYTHONPATH", str(site))
    code, output = project.check(base="HEAD")
    assert code == 2, output
    assert "the package common is installed as a copy" in output


def test_a_new_path_to_shared_code(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """The base version cannot find its file, so a person must review the move."""
    share_code(project, "PYTHONPATH", monkeypatch)
    root = project.path.parent
    (root / "common").rename(root / "moved")
    project.git("commit", "-qam", "remove")
    project.add("../new/common/prices.py", "def discount(price: int) -> int:\n    return 0\n")
    monkeypatch.setenv("PYTHONPATH", str(root / "new"))
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  ../new/common/prices.py" in output
    assert "did not check it" in output
    assert project.check("--accept-model-changes", base="HEAD")[0] == 0


def test_data_that_a_type_reads(project: Project) -> None:
    project.add("limits.json", "0")
    project.add("shop/limits.py", LIMIT)
    project.edit("shop/billing.py", "import Cents, discount", "import discount")
    for file in ("shop/billing.py", "models/billing.py"):
        text = (project.path / file).read_text().replace("from shop.domain import Cents\n", "")
        project.add(file, "from shop.limits import Cents\n" + text)
    project.git("add", "-A")
    project.git("commit", "-qm", "limits")
    assert project.check(base="HEAD")[0] == 0
    project.add("limits.json", "7")
    code, output = project.check(base="HEAD")
    assert code != 0
    assert "billing: MODEL CHANGED\n  limits.json" in output


HEAD = """
import mmap
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated
from annotated_types import Ge

FILE = Path(__file__).parents[1] / "data" / "0"
"""

READ = {
    "flags": "FD = os.open(FILE, os.O_RDWR)\nLIMIT = int(os.read(FD, 9))\n",
    "thread": "with ThreadPoolExecutor(1) as pool:\n"
    "    LIMIT = int(pool.submit(FILE.read_text).result())\n",
    "names": "LIMIT = int(next(FILE.parent.iterdir()).name)\n",
    "program": "LIMIT = int(subprocess.check_output(['cat', FILE]))\n",
}


def use_data(project: Project, source: str) -> None:
    """Read the limit of a type from a file."""
    project.add("data/0", "0")
    project.add("shop/limits.py", source)
    for name in ("shop", "models"):
        project.add(
            f"{name}/billing.py",
            "from shop.limits import Types\n\n"
            "def charge(price: Types.Cents) -> int:\n    return price\n",
        )
    case = FILES["pyproject.toml"].partition("[tool.pyfv.systems")[0]
    project.add("pyproject.toml", case.replace('rules = "models.billing:rules"\n', ""))
    project.git("add", "-A")
    project.git("commit", "-qm", "data")


ALIAS = "class Types:\n    type Cents = Annotated[int, Ge(LIMIT)]\n"


@pytest.mark.parametrize("way", ["flags", "thread", "names"])
def test_other_ways_to_read_data(project: Project, way: str) -> None:
    use_data(project, HEAD + READ[way] + ALIAS)
    assert project.check(base="HEAD")[0] == 0
    (project.path / "data/0").rename(project.path / "data/7")
    if way != "names":
        project.add("data/0", "7")
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  data" in output


def test_data_that_a_type_in_a_class_reads(project: Project) -> None:
    use_data(project, HEAD + ALIAS.replace("LIMIT", "int(FILE.read_text())"))
    assert project.check(base="HEAD")[0] == 0
    project.add("data/0", "7")
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  data/0" in output


def test_a_model_that_starts_a_program(project: Project) -> None:
    use_data(project, HEAD + READ["program"] + ALIAS)
    code, output = project.check(base="HEAD")
    assert code == 2, output
    assert "a model uses subprocess.Popen" in output


def test_data_outside_the_repository(project: Project, tmp_path: Path) -> None:
    outside = tmp_path / "limit"
    outside.write_text("0")
    source = HEAD + READ["flags"] + ALIAS
    file = 'Path(__file__).parents[1] / "data" / "0"'
    use_data(project, source.replace(file, f"Path({str(outside)!r})"))
    code, output = project.check(base="HEAD")
    assert code == 2, output
    assert f"is not in this git repository: {outside}" in output
    # A pull request can correct this, but a person must approve it.
    project.add("shop/limits.py", source)
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "MODEL CHANGED" in output


def test_model_that_uses_the_code_with_another_name(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(project.path.parent))
    project.edit("models/billing.py", "from shop", "import project.shop.billing\nfrom shop")
    code, output = project.check()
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
