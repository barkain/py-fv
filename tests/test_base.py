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
        # Python can use an old `.pyc` file, if a test changes a file in the same second.
        command = [sys.executable, "-B", "-m", "pyfv.cli", str(self.path), "--base", base]
        command += options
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
    assert "The new code does not agree with the old specification:" in output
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
    assert "The new code agrees with the old specification." in output


def test_the_old_model_does_not_check_the_old_code(project: Project) -> None:
    """The old model used the file of the code. So a copy with the old files has the old code."""
    project.add(
        "shop/billing.py",
        "from typing import Annotated\nfrom annotated_types import Ge\n"
        "type Cents = Annotated[int, Ge(0)]\n\n"
        "def charge(price: Cents, paid: Cents) -> Cents:\n    return max(price - paid, 0)\n",
    )
    project.edit("models/billing.py", "from shop.domain", "from shop.billing")
    project.git("add", "-A")
    project.git("commit", "-qm", "one file")
    project.edit("shop/billing.py", "max(price - paid, 0)", "max(price - paid, 0) // 2")
    project.edit("models/billing.py", "max(price - paid, 0)", "max(price - paid, 0) // 2")
    project.edit("models/billing.py", "from shop.billing", "from shop.domain")
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "agrees" not in output
    reason = "The old specification contains shop/billing.py, the file of the code."
    assert f"{reason} So it cannot check the new code." in output


def test_the_old_model_uses_an_old_helper(project: Project) -> None:
    """The code also uses `discount`, and the old version of this function returned 0."""
    project.edit("shop/domain.py", "    return 0", "    return price // 2")
    project.edit("models/billing.py", "max(price - paid, 0)", "max(price - price // 2 - paid, 0)")
    code, output = project.check()
    assert code == 3, output
    condition = "if it uses the old version of shop/domain.py"
    assert f"The new code agrees with the old specification, {condition}." in output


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
    assert "billing: NOT CHECKED\n  the model uses shop.billing.charge" in output
    assert code == 2


def test_a_type_that_uses_a_function_of_the_code(project: Project) -> None:
    """Then the type promises the result, and nothing compares the calculation."""
    project.add(
        "shop/domain.py",
        """
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Ge
from shop.fees import fee_for

type Cents = Annotated[int, Ge(0)]

@dataclass(frozen=True, slots=True)
class Order:
    price: Cents
    fee: Cents

    def __post_init__(self) -> None:
        assert self.fee == fee_for(self.price)
""",
    )
    fee = "def fee_for(price: int) -> int:\n    return price * 50 // 100\n"
    project.add("shop/fees.py", fee)
    head = "from shop.domain import Cents, Order\nfrom shop.fees import fee_for\n\n"
    start = "def charge(order: Order) -> Cents:\n    return"
    project.add("shop/billing.py", f"{head}{start} fee_for(order.price)\n")
    project.add("models/billing.py", f"{head}{start} order.fee\n")
    text = (project.path / "pyproject.toml").read_text()
    project.add("pyproject.toml", text.replace('rules = "models.billing:rules"\n', ""))
    _, output = project.check()
    assert "billing: PROVED" in output
    assert "  Not compared, because both sides use it: shop.fees.fee_for" in output


def test_model_in_the_file_of_the_code(project: Project) -> None:
    """The two functions are different, but a change of the code is a change of the model."""
    model = "\n\ndef policy(price: Cents, paid: Cents) -> Cents:\n    return max(price - paid, 0)\n"
    text = (project.path / "shop/billing.py").read_text()
    project.add("shop/billing.py", text + model)
    project.edit(
        "pyproject.toml", 'model = "models.billing:charge"', 'model = "shop.billing:policy"'
    )
    code, output = project.check()
    assert "billing: PROVED" in output, output
    assert "MODEL DEPENDS ON THE CODE" in output
    assert code == 3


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
    condition = ", if it uses the old version of ../common/prices.py."
    assert f"The new code agrees with the old specification{condition}" in output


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


@pytest.mark.parametrize("name", ["models", "shop"])
def test_an_installed_specification_is_not_compared(
    project: Project, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """Git does not contain the installed version, so nobody sees a change of it."""
    site = tmp_path / "site-packages"
    shutil.copytree(project.path / name, site / name)
    shutil.rmtree(project.path / name)
    project.git("add", "-A")
    project.git("commit", "-qm", "install")
    monkeypatch.setenv("PYTHONPATH", str(site))
    code, output = project.check(base="HEAD")
    if name == "shop":  # only the code and a type
        assert "billing: NOT TRANSLATABLE\n  shop.billing:charge comes from an installed" in output
        assert (code, "billing: MODEL UNCHANGED" in output) == (1, True), output
        return
    assert "billing: PROVED" in output
    assert code == 3, output
    assert "billing: MODEL NOT COMPARED" in output
    assert "queue: SPECIFICATION NOT COMPARED" in output
    assert f"  models.billing:rules in {site}/models/billing.py" in output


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
    assert "The old model needs files that are not in the base version." in output
    assert project.check("--accept-model-changes", base="HEAD")[0] == 0


DATA = {
    "file": "type Cents = Annotated[int, Ge(int(FILE.read_text()))]",
    "constant": "LIMIT = int(FILE.read_text())\ntype Cents = Annotated[int, Ge(LIMIT)]",
    "old alias": "Cents = Annotated[int, Ge(int(FILE.read_text()))]",
    "program": "type Cents = Annotated[int, Ge(int(check_output(['cat', FILE])))]",
    "exists": "type Cents = Annotated[int, Ge(0 if FILE.exists() else 1)]",
    "variable": "LIMIT = int(os.environ.get('LIMIT', 0))\ntype Cents = Annotated[int, Ge(LIMIT)]",
}


@pytest.mark.parametrize("way", DATA)
def test_a_type_must_be_text(project: Project, way: str) -> None:
    """A change of the data would change the type, but no file of the model."""
    old = FILES["shop/domain.py"]
    head = "import os\nfrom pathlib import Path\nfrom subprocess import check_output\n"
    head += 'FILE = Path(__file__).parents[1] / "limit"\n'
    project.add("limit", "0")
    project.add(
        "shop/domain.py", head + old.replace("type Cents = Annotated[int, Ge(0)]", DATA[way])
    )
    project.git("add", "-A")
    project.git("commit", "-qm", "data")
    code, output = project.check(base="HEAD")
    assert code == 2, output
    assert "billing: NOT TRANSLATABLE" in output
    assert "py-fv cannot read models.billing:charge" in output
    # A pull request can correct this, but a person must approve it.
    project.add("shop/domain.py", old)
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  shop/domain.py" in output


def test_an_unused_import_does_not_make_the_model_dependent(project: Project) -> None:
    """The model imports a module of the package `shop`. Python runs `shop/__init__.py` too."""
    project.add("shop/__init__.py", "from shop.billing import charge as charge\n")
    code, output = project.check()
    assert code == 0, output
    assert "billing: MODEL UNCHANGED" in output


@pytest.mark.parametrize("file", ["models/domain.py", "models/rules/__init__.py"])
def test_every_import_of_the_model_is_compared(project: Project, file: str) -> None:
    """The model finds a type through another module, with a relative import."""
    name = "rules" if "rules" in file else "domain"
    dots = ".." if "rules" in file else "."
    project.add("models/cents.py", "from shop.domain import Cents as Money\n")
    project.add(file, f"from {dots}cents import Money as Cents\n")
    project.edit("models/billing.py", "from shop.domain", f"from .{name}")
    project.git("add", "-A")
    project.git("commit", "-qm", "import")
    assert project.check(base="HEAD")[0] == 0
    project.add(
        "models/cents.py",
        "from typing import Annotated\nfrom annotated_types import Ge\n"
        "from shop.domain import Cents as Old\n\nMoney = Old\n",
    )
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  models/cents.py" in output
    assert "The new code agrees with the old specification." in output


def test_a_module_needs_an_import_in_the_model(project: Project) -> None:
    """Without this rule, py-fv would not compare `shop/domain.py`."""
    project.edit("models/billing.py", "from shop.domain import Cents", "import shop")
    text = (project.path / "models/billing.py").read_text()
    project.add("models/billing.py", text.replace("Cents", "shop.domain.Cents"))
    code, output = project.check()
    assert code == 2, output
    assert "models.billing uses shop.domain without an import of this module" in output

    project.edit("models/billing.py", "import shop\n", "import shop.domain\n")
    code, output = project.check()
    assert code == 3, output
    assert "billing: PROVED" in output


def test_a_deleted_file_that_was_first(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """The old model used another file with the same module name."""
    root = project.path.parent
    share_code(project, "PYTHONPATH", monkeypatch)
    project.add("common/prices.py", "def discount(price: int) -> int:\n    return 0\n")
    project.git("add", "-A")
    project.git("commit", "-qm", "own prices")
    assert project.check(base="HEAD")[0] == 0
    shutil.rmtree(project.path / "common")
    code, output = project.check(base="HEAD")
    assert (root / "common/prices.py").exists()
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  ../common/prices.py\n  common/prices.py" in output
    condition = "if it uses the old version of ../common/prices.py, common/prices.py"
    assert f"The new code agrees with the old specification, {condition}." in output


CHOOSE = {
    "path": "sys.path.insert(0, str(ROOT / 'SUB'))",
    "path of a package": "sys.modules['common'].__path__[:] = [str(ROOT / 'SUB/common')]",
    "import hook": "class Hook:\n"
    "    def find_spec(self, name, path=None, target=None):\n"
    "        file = ROOT / 'SUB/common/prices.py'\n"
    "        return spec_from_file_location(name, file) if name == 'common.prices' else None\n\n"
    "sys.meta_path.insert(0, Hook())",
}


@pytest.mark.parametrize("way", CHOOSE)
@pytest.mark.parametrize("last", ["b", None])
def test_a_program_that_chooses_its_files(project: Project, way: str, last: str | None) -> None:
    """The same `import` statement can load another file in each version.

    The folders `a`, `b` and `common` are the same in both versions. Without a choice, Python uses
    `common`.
    """
    price = "def discount(price: int) -> int:\n    return "
    for folder, value in {"a/": 1, "b/": 2, "": 3}.items():
        project.add(f"{folder}common/prices.py", f"{price}{value}\n")
        project.add(f"{folder}common/__init__.py", "")
    model = "from common.prices import discount\n\n"
    model += "def charge(price: int) -> int:\n    return price - discount(price)\n"
    project.add("models/billing.py", model)
    case = FILES["pyproject.toml"].partition("[tool.pyfv.systems")[0]
    project.add("pyproject.toml", case.replace('rules = "models.billing:rules"\n', ""))

    def choose(folder: str | None, value: int) -> None:
        head = "import sys\nfrom importlib.util import spec_from_file_location\n"
        head += "from pathlib import Path\n\nROOT = Path(__file__).parents[1]\n"
        if way != "path":
            head = f"import common\n{head}"
        text = head + CHOOSE[way].replace("SUB", folder) + "\n" if folder else ""
        project.add("models/__init__.py", text)
        code = f"import models\n\ndef charge(price: int) -> int:\n    return price - {value}\n"
        project.add("shop/billing.py", code)

    choose("a", 1)
    project.git("add", "-A")
    project.git("commit", "-qm", "first")
    code, output = project.check(base="HEAD")
    assert code == 0, output

    choose(last, 2 if last else 3)
    code, output = project.check(base="HEAD")
    assert "billing: PROVED" in output
    assert "billing: MODEL CHANGED" in output
    assert "The new code agrees" not in output
    assert code == 3


def test_a_link_to_the_project(project: Project) -> None:
    root = project.path.parent
    shutil.copytree(project.path, root / "second")
    project.path = root / "second"
    weaken_together(project)
    project.path = root / "current"
    project.path.symlink_to("project")
    project.git("add", "-A", str(root))
    project.git("commit", "-qm", "link")
    assert project.check(base="HEAD")[0] == 0
    project.path.unlink()
    project.path.symlink_to("second")
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  models/billing.py" in output


HOOK = """
import sys
from importlib.util import spec_from_file_location

class Editable:
    def find_spec(name, path=None, target=None):
        if name == "common.prices":
            return spec_from_file_location(name, FILE)

sys.meta_path.append(Editable)
"""


def test_an_import_hook_of_a_package_manager(
    project: Project, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The hook starts before py-fv, and it knows only the files of the new version."""
    share_code(project, "other", monkeypatch)
    file = str(project.path.parent / "common/prices.py")
    project.add("common/__init__.py", "")
    project.add(str(tmp_path / "site/sitecustomize.py"), HOOK.replace("FILE", repr(file)))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "site"))
    project.git("add", "-A")
    project.git("commit", "-qm", "package")
    code, output = project.check(base="HEAD")
    assert code == 0, output
    project.edit("../common/prices.py", "// 20", "// 2")
    code, output = project.check(base="HEAD")
    assert code == 3, output
    assert "billing: MODEL CHANGED\n  ../common/prices.py" in output
    condition = "if it uses the old version of ../common/prices.py"
    assert f"The new code agrees with the old specification, {condition}." in output


def test_files_that_are_not_in_git(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """A virtual environment and generated files are normal in a project folder."""
    project.add(".gitignore", ".venv\n_version.py\n")
    project.add("shop/__init__.py", "import tool\nfrom shop._version import x\nprint(x)\n")
    project.git("add", "-A")
    project.git("commit", "-qm", "package")
    project.add(".venv/lib/site-packages/tool.py", "")
    project.add("shop/_version.py", "x = 1\n")
    monkeypatch.setenv("PYTHONPATH", str(project.path / ".venv/lib/site-packages"))
    code, output = project.check(base="HEAD")
    assert code == 0, output
    assert "billing: MODEL UNCHANGED" in output
    project.edit("shop/domain.py", "Ge(0)", "Ge(1)")
    code, output = project.check(base="HEAD")
    assert "billing: MODEL CHANGED\n  shop/domain.py" in output
    assert "The new code does not run" not in output


def test_a_base_version_that_stops_its_process(project: Project) -> None:
    """Nobody knows what it changed before, so no later result is certain."""
    project.add("models/__init__.py", "import os; os._exit(0)\n")
    project.git("add", "-A")
    project.git("commit", "-qm", "old")
    project.add("models/__init__.py", "")
    code, output = project.check("--accept-model-changes", base="HEAD")
    assert (
        output == "Cannot compare with HEAD: the program stops its process with the exit code 0\n"
    )
    assert code == 2


@pytest.mark.parametrize("line", ["import missing", "exit()"])
def test_a_base_version_that_does_not_run(project: Project, line: str) -> None:
    """For example, the change removes a package. Then the old meaning of the model is unknown."""
    project.add("shop/__init__.py", f"{line}\n")
    project.git("add", "-A")
    project.git("commit", "-qm", "old")
    project.add("shop/__init__.py", "")
    code, output = project.check(base="HEAD")
    assert "billing: PROVED" in output
    assert "billing: MODEL NOT COMPARED\n  The base version does not run here: " in output
    assert "queue: SPECIFICATION NOT COMPARED" in output
    assert code == 3
    assert project.check("--accept-model-changes", base="HEAD")[0] == 0


def test_model_that_uses_the_code_with_another_name(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(project.path.parent))
    project.add(
        "models/billing.py",
        "from project.shop.billing import charge as code\nfrom shop.domain import Cents\n\n"
        "def charge(price: Cents, paid: Cents) -> Cents:\n    return code(price, paid)\n\n"
        "def rules(result: Cents, price: Cents) -> bool:\n    return result <= price\n",
    )
    code, output = project.check()
    assert "billing: NOT CHECKED\n  the model uses shop.billing.charge" in output
    assert code == 2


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
