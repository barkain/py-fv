"""The base version must be a complete copy of the old commit, and the user's files stay the same.

An independent attack on this project found most of these cases.
"""

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from pyfv.plain import Copy, path_in

type Files = dict[str, str]

CASE = '[tool.pyfv.cases.c]\ncode = "impl:charge"\nmodel = "{}:charge"\n'


SYSTEM = "[tool.pyfv.systems.s]\nspec = {}\noperators = {}\n"


def charge(extra: int) -> str:
    return f"def charge(n: int) -> int:\n    return n + {extra}\n"


def extra(value: int) -> str:
    return f"def extra(n: int) -> int:\n    return n + {value}\n"


def uses(module: str) -> str:
    return f"from {module} import extra\n\ndef charge(n: int) -> int:\n    return extra(n)\n"


class Repository:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.environment: dict[str, str] = {}

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        settings = [*identity, "-c", "commit.gpgsign=false", "-c", "protocol.file.allow=always"]
        command = ["git", *settings, *arguments]
        run = subprocess.run(command, cwd=cwd or self.root, check=True, capture_output=True)
        return run.stdout.decode()

    def add(self, files: Files) -> None:
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit(self, files: Files | None = None) -> None:
        self.add(files or {})
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

    def link(self, name: str, target: str | Path) -> None:
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).symlink_to(target)

    def check(self, *options: str, folder: str = ".", base: str = "HEAD") -> tuple[int, str]:
        command = [sys.executable, "-B", "-m", "pyfv.cli", folder, "--base", base, *options]
        environment = os.environ | self.environment
        run = subprocess.run(
            command, cwd=self.root, env=environment, capture_output=True, text=True, check=False
        )
        return run.returncode, run.stdout + run.stderr

    def unchanged(self, **options: str) -> None:
        code, output = self.check(**options)
        assert "c: MODEL UNCHANGED" in output, output
        assert code == 0

    def changed(self, **options: str) -> str:
        code, output = self.check(**options)
        assert "c: PROVED" in output, output
        assert "c: MODEL CHANGED" in output
        assert "The new code agrees" not in output
        assert code == 3
        return output


type Make = Callable[..., Repository]


@pytest.fixture
def make(tmp_path: Path) -> Make:
    def new(files: Files, model: str = "policy", name: str = "repository") -> Repository:
        made = Repository(tmp_path / name)
        made.add({"pyproject.toml": CASE.format(model), "impl.py": charge(1), **files})
        return made

    return new


# --- A changed model must be visible ---------------------------------------------------------


@pytest.mark.parametrize(
    ("link", "target", "source"),
    [
        ("models/policy.py", "../shared/policy/__init__.py", "shared/policy/__init__.py"),
        ("models/policy.py", "../shared/policy.v1", "shared/policy.v1"),
        ("models/policy/__init__.py", "../../shared/policy.py", "shared/policy.py"),
    ],
)
def test_a_module_that_is_a_link(make: Make, link: str, target: str, source: str) -> None:
    """The name of the module gives its imports, and not the file at the end of the link."""
    module = ".prices"
    prices = "models/policy/prices.py" if "__init__" in link else "models/prices.py"
    repository = make(
        {"models/__init__.py": "", source: uses(module), prices: extra(1)}, "models.policy"
    )
    repository.link(link, target)
    repository.commit()
    repository.unchanged()
    repository.add({"impl.py": charge(2), prices: extra(2)})
    assert prices in repository.changed()


RATES = """
from ..pricing import calc
from shops.pricing import calc as global_rate
from shops.local.pricing import calc as local_rate

def charge(n: int) -> int:
    if n == 1:
        return global_rate(n)
    if n == 2:
        return local_rate(n)
    return calc(n)
"""


@pytest.mark.parametrize("extra", ["", "OTHER = 1\n"], ids=["same text", "other text"])
def test_the_same_file_in_another_package(make: Make, extra: str) -> None:
    """The link has another place, so the relative import has another meaning."""
    calc = "def calc(n: int) -> int:\n    return {}\n"
    code = "def charge(n: int) -> int:\n    return {}\n"
    files = {f"{name}/__init__.py": "" for name in ("shops", "shops/local")}
    files |= {"shops/pricing.py": calc.format("max(n, 0)"), "shared/policy.py": RATES}
    files |= {"shops/local/pricing.py": calc.format("n")}
    files |= {"impl.py": code.format("n if n == 2 else max(n, 0)")}
    repository = make(files, "shops.local.policy")
    repository.link("shops/local/policy.py", "../../shared/policy.py")
    repository.commit()
    repository.unchanged()
    (repository.root / "shops/local/policy.py").unlink()
    repository.link("shops/local/policy/__init__.py", "../../../shared/policy.py")
    repository.commit({"impl.py": code.format("n"), "shared/policy.py": RATES + extra})
    output = repository.changed(base="HEAD^")
    assert "shared/policy.py: the module shops.local.policy is in another package" in output
    assert "The new code does not use the files of the old specification." in output


@pytest.mark.parametrize("part", ["helper", "type"])
def test_the_project_chooses_an_installed_file(make: Make, tmp_path: Path, part: str) -> None:
    """Both versions have the same environment, but not the same `sys.path`."""
    fee = "from typing import Annotated\nfrom annotated_types import Ge\n"
    fee += "Fee = Annotated[int, Ge({})]\ndef fee(n: int) -> int:\n    return {}\n"
    for name, low, value in (("old", 0, "max(n, 0)"), ("new", -9, "n")):
        folder = tmp_path / name / "site-packages"
        folder.mkdir(parents=True)
        (folder / "fees.py").write_text(fee.format(low, value))
    kind, call = ("int", "fee(n)") if part == "helper" else ("Fee", "n")
    head = f"import start\nfrom fees import Fee, fee\n\ndef charge(n: {kind}) -> int:\n    return "
    path = f"import sys\nsys.path.insert(0, {str(tmp_path)!r} + '/{{}}/site-packages')\n"
    files = {"impl.py": f"{head}max(n, 0)\n", "start.py": path.format("old")}
    repository = make({**files, "policy.py": f"{head}{call}\n"})
    repository.commit()
    repository.unchanged()
    repository.add({"impl.py": f"{head}n\n", "start.py": path.format("new")})
    code, output = repository.check()
    assert code == 3, output
    assert "c: PROVED" in output
    assert f"  {tmp_path}/new/site-packages/fees.py\n" in output
    assert "The new code agrees" not in output


def test_files_that_an_archive_leaves_out(make: Make) -> None:
    repository = make(
        {
            ".gitattributes": "/overrides export-ignore\n",
            "policy.py": uses("prices"),
            "overrides/prices.py": extra(1),
            "libs/prices.py": extra(2),
        }
    )
    folders = [str(repository.root / name) for name in ("overrides", "libs")]
    repository.environment["PYTHONPATH"] = os.pathsep.join(folders)
    repository.commit()
    repository.unchanged()
    (repository.root / "overrides/prices.py").unlink()
    repository.add({"impl.py": charge(2)})
    repository.changed()


def test_the_project_is_not_in_an_archive(make: Make) -> None:
    app = {"app/pyproject.toml": CASE.format("policy"), "app/impl.py": charge(1)}
    repository = make({".gitattributes": "/app export-ignore\n", **app, "app/policy.py": charge(1)})
    repository.commit()
    repository.unchanged(folder="app")
    repository.add({"app/impl.py": charge(2), "app/policy.py": charge(2)})
    repository.changed(folder="app")


@pytest.fixture
def with_submodule(make: Make) -> Repository:
    vendor = make({"prices.py": extra(1)}, name="vendor")
    vendor.commit()
    repository = make({"policy.py": uses("vendor.prices")})
    repository.git("submodule", "add", "-q", str(vendor.root), "vendor")
    repository.commit()
    return repository


def test_a_changed_submodule(with_submodule: Repository) -> None:
    repository, vendor = with_submodule, with_submodule.root / "vendor"
    repository.unchanged()
    (vendor / "prices.py").write_text(extra(2))
    repository.git("commit", "-qam", "new price", cwd=vendor)
    repository.add({"impl.py": charge(2)})
    assert "vendor/prices.py" in repository.changed()


def test_a_submodule_with_the_name_of_a_folder_for_packages(make: Make) -> None:
    prices = make({"prices.py": extra(1)}, name="prices")
    prices.commit()
    start = "import sys\nsys.path.append('site-packages')\n"
    repository = make({"policy.py": start + uses("prices")})
    repository.git("submodule", "add", "-q", str(prices.root), "site-packages")
    repository.commit()
    repository.unchanged()
    (repository.root / "site-packages/prices.py").write_text(extra(2))
    repository.git("commit", "-qam", "new price", cwd=repository.root / "site-packages")
    repository.add({"impl.py": charge(2)})
    assert "site-packages/prices.py" in repository.changed()


def test_a_removed_submodule(with_submodule: Repository) -> None:
    """The old files are not available, so nobody knows the old meaning of the model."""
    repository = with_submodule
    repository.git("rm", "-q", "-f", "vendor")
    repository.add({"impl.py": charge(2), "vendor/prices.py": extra(2)})
    code, output = repository.check()
    assert "c: MODEL NOT COMPARED" in output, output
    assert "these submodules are not available: vendor" in output
    assert code == 3


def test_the_variables_of_a_git_hook(make: Make) -> None:
    app = {"app/pyproject.toml": CASE.format("policy"), "app/impl.py": charge(1)}
    repository = make({**app, "app/policy.py": charge(1)})
    repository.commit()
    repository.environment["GIT_DIR"] = str(repository.root / ".git")
    repository.unchanged(folder="app")
    repository.add({"app/impl.py": charge(2), "app/policy.py": charge(2)})
    repository.changed(folder="app")


def test_a_project_with_a_new_folder(make: Make) -> None:
    app = {"app/pyproject.toml": CASE.format("policy"), "app/impl.py": charge(1)}
    repository = make({**app, "app/policy.py": charge(1), "tests/pyproject.toml": "not TOML"})
    (repository.root / "pyproject.toml").unlink()
    repository.commit()
    repository.git("mv", "app", "billing")
    code, output = repository.check(folder="billing")
    assert "c: NEW CASE" in output, output
    assert "app: PROJECT REMOVED" in output
    assert code == 3


@pytest.mark.parametrize("billing", [CASE.format("other").replace("cases.c", "cases.b"), "broken"])
def test_one_case_moves_to_another_project(make: Make, billing: str) -> None:
    """Its old project still exists, or nobody can read it now."""
    files = {"impl.py": charge(1), "policy.py": charge(1), "other.py": charge(1)}
    both = CASE.format("policy") + CASE.format("other").replace("cases.c", "cases.b")
    repository = make({f"billing/{name}": text for name, text in files.items()})
    repository.add({"billing/pyproject.toml": both})
    app = {"app/pyproject.toml": CASE.format("policy").replace("cases.c", "cases.a")}
    repository.add({**app, "app/impl.py": charge(1), "app/policy.py": charge(1)})
    (repository.root / "pyproject.toml").unlink()
    repository.commit()
    code, output = repository.check(folder="app")
    assert code == 0, output
    repository.add({"billing/pyproject.toml": billing})
    repository.add({"app/pyproject.toml": CASE.format("policy")})
    code, output = repository.check(folder="app")
    assert "c: NEW CASE" in output, output
    expected = "PROJECT REMOVED" if billing == "broken" else "c: CHANGED IN ANOTHER PROJECT"
    assert f"billing: {expected}" in output
    assert code == 3


def test_a_base_with_two_common_versions(make: Make) -> None:
    """A hotfix is in both branches. git returns only the hotfix, and it does not have the case."""
    repository = make({"pyproject.toml": ""})
    repository.commit()
    repository.git("branch", "hotfix")
    repository.commit({"pyproject.toml": CASE.format("policy"), "policy.py": charge(1)})
    repository.git("branch", "feature")
    repository.git("checkout", "-q", "hotfix")
    repository.commit({"hotfix.py": "FIXED = True\n"})
    for branch in ("main", "feature"):
        repository.git("checkout", "-q", branch)
        repository.git("merge", "-q", "--no-edit", "hotfix")
    repository.commit({"impl.py": charge(2), "policy.py": charge(2)})
    code, output = repository.check(base="main")
    assert "HEAD and main have 2 common versions" in output, output
    assert code == 2
    repository.git("merge", "-q", "--no-edit", "main")
    assert "policy.py" in repository.changed(base="main")


def test_a_clone_without_the_complete_history(make: Make, tmp_path: Path) -> None:
    """The real common version is not in the clone, but an older one is."""
    origin = make({"policy.py": charge(1)}, name="origin")
    origin.commit()
    origin.git("branch", "hotfix")
    origin.commit({"impl.py": charge(2), "policy.py": charge(2)})
    origin.git("branch", "feature")
    for branch in ("hotfix", "main", "feature"):
        origin.git("checkout", "-q", branch)
        origin.commit({f"{branch}.py": ""})
        if branch != "hotfix":
            origin.git("merge", "-q", "--no-edit", "hotfix")
    origin.commit({"impl.py": charge(1), "policy.py": charge(1)})
    clone = make({}, name="clone")
    options = ("--depth=3", "--no-tags", "+refs/heads/*:refs/remotes/origin/*")
    clone.git("fetch", "-q", options[0], options[1], f"file://{origin.root}", options[2])
    clone.git("checkout", "-q", "-f", "-B", "feature", "origin/feature")
    code, output = clone.check(base="origin/main")
    assert "the history is not complete" in output, output
    assert code == 2
    code, output = clone.check(base="HEAD^1")  # this version is here
    assert "c: MODEL CHANGED" in output, output
    assert code == 3


def test_a_sparse_checkout(make: Make) -> None:
    """Without a file of git, py-fv does not know the complete version."""
    repository = make({})
    for app in ("app", "billing"):
        files = {f"{app}/impl.py": charge(1), f"{app}/policy.py": charge(1)}
        repository.add({**files, f"{app}/pyproject.toml": CASE.format("policy")})
    (repository.root / "pyproject.toml").unlink()
    repository.commit()
    repository.git("sparse-checkout", "set", "app")
    code, output = repository.check(folder="app")
    assert "this is a sparse checkout. It does not contain billing/impl.py" in output, output
    assert code == 2
    # The base version contains all files, also if the checkout of the new one does not.
    repository.git("rm", "-r", "-q", "--sparse", "billing")
    code, output = repository.check(folder="app")
    assert "billing: PROJECT REMOVED" in output, output
    assert code == 3


def test_a_project_in_a_submodule(with_submodule: Repository) -> None:
    """The versions of the outer repository say which version of the submodule is the base."""
    vendor = with_submodule.root / "vendor"
    files = {"pyproject.toml": CASE.format("policy"), "impl.py": charge(1), "policy.py": charge(1)}
    with_submodule.add({f"vendor/{name}": text for name, text in files.items()})
    with_submodule.git("add", "-A", cwd=vendor)
    with_submodule.git("commit", "-q", "-m", "a case", cwd=vendor)
    code, output = with_submodule.check(folder="vendor")
    assert f"{vendor} is a submodule of {with_submodule.root}" in output, output
    assert code == 2


def test_a_case_moves_out_of_a_submodule(with_submodule: Repository) -> None:
    vendor = with_submodule.root / "vendor"
    case = CASE.format("policy").replace("cases.c", "cases.vip")
    files = {"pyproject.toml": case, "impl.py": charge(1), "policy.py": charge(1)}
    with_submodule.add({f"vendor/{name}": text for name, text in files.items()})
    with_submodule.git("add", "-A", cwd=vendor)
    with_submodule.git("commit", "-q", "-m", "a case", cwd=vendor)
    with_submodule.commit()
    with_submodule.unchanged()
    (vendor / "pyproject.toml").unlink()
    with_submodule.add({"pyproject.toml": CASE.format("policy") + case})
    code, output = with_submodule.check()
    assert "vip: NEW CASE" in output, output
    assert "vendor: PROJECT REMOVED" in output
    assert code == 3


def test_a_specification_that_does_not_exist(make: Make) -> None:
    """It can be in a submodule that the job does not have. Then both versions look the same."""
    system = SYSTEM.format('"Q.tla"', '{ C = "policy:charge" }')
    repository = make({"pyproject.toml": system, "policy.py": charge(1)})
    repository.commit({"Q.tla": "", "Q.cfg": ""})
    (repository.root / "Q.cfg").unlink()
    code, output = repository.check()
    assert "s: SPECIFICATION CHANGED\n  Q.cfg" in output, output
    assert code == 3
    (repository.root / "Q.tla").unlink()
    code, output = repository.check()
    assert "Cannot compare with HEAD: Q.tla does not exist" in output, output
    assert code == 2


FEES = """
import json, os, sys
from pathlib import Path

{}
sys.path[:0] = [str(FOLDER / name) for name in json.loads((FOLDER / "paths.json").read_text())]
"""


@pytest.mark.parametrize(
    ("variable", "value", "folder"),
    [
        ("PWD", "{}", 'FOLDER = Path(os.environ["PWD"])'),
        ("APP", "/x:{}/", 'FOLDER = Path(os.environ["APP"].split(":")[1])'),
        ("APP", "file://{}/paths.json", 'FOLDER = Path(os.environ["APP"][7:]).parent'),
        ("APP", "--folder={}/paths.json,1", 'FOLDER = Path(os.environ["APP"][9:-2]).parent'),
        ("APP", "a word {}", 'FOLDER = Path(os.environ["APP"][7:])'),
        ("PYTHONPATH", "{}/new:{}/old", "FOLDER = Path(__file__).parent"),
    ],
)
@pytest.mark.parametrize("change", ["other folder", "removed file"])
def test_an_absolute_path_leads_to_the_same_version(
    make: Make, variable: str, value: str, folder: str, change: str
) -> None:
    """A program reads the path of its files from the environment, for example from `PWD`."""
    settings = FEES.format(folder)
    repository = make({"settings.py": settings, "new/fees.py": extra(1), "old/fees.py": extra(2)})
    repository.add(
        {"policy.py": f"import settings\n{uses('fees')}", "paths.json": '["new", "old"]'}
    )
    repository.environment[variable] = value.replace("{}", str(repository.root))
    repository.commit()
    repository.unchanged()
    if change == "removed file":
        (repository.root / "new/fees.py").unlink()
    else:
        repository.add({"paths.json": '["old", "new"]'})
    repository.add({"impl.py": charge(2)})
    output = repository.changed()
    assert "old/fees.py" in output


def test_an_installed_package_hides_a_folder(make: Make, tmp_path: Path) -> None:
    """The base version runs with the same package, so it does not use its own file."""
    installed = tmp_path / "site-packages"
    installed.mkdir()
    repository = make({"policy.py": uses("common.fees"), "common/fees.py": extra(1)})
    repository.environment["PYTHONPATH"] = str(installed)
    repository.commit()
    repository.unchanged()
    (installed / "common").mkdir()
    (installed / "common/__init__.py").touch()
    (installed / "common/fees.py").write_text(extra(2))
    repository.add({"impl.py": charge(2)})
    code, output = repository.check()
    file = repository.root / "common/fees.py"
    assert (
        f"Python imports common.fees from {installed}/common/fees.py, and not from {file}" in output
    )
    assert code == 2
    (repository.root / "common/fees.py").unlink()
    code, output = repository.check()
    assert "c: MODEL NOT COMPARED" in output, output
    assert code == 3


def test_the_code_is_an_old_copy(make: Make, tmp_path: Path) -> None:
    """With the folder `src`, Python can load an old copy of the project from an old environment."""
    installed = tmp_path / "site-packages"
    installed.mkdir()
    (installed / "impl.py").write_text(charge(1))
    repository = make({"src/impl.py": charge(2), "policy.py": charge(1)})
    (repository.root / "impl.py").unlink()
    repository.commit()
    repository.environment["PYTHONPATH"] = str(installed)
    code, output = repository.check()
    reason = f"impl:charge comes from an installed package: {installed}/impl.py"
    assert f"c: NOT TRANSLATABLE\n  {reason}" in output, output
    assert code == 1
    repository.environment["PYTHONPATH"] = str(repository.root / "src")
    code, output = repository.check()
    assert "c: FAILED" in output, output


def test_the_code_uses_an_old_copy(make: Make, tmp_path: Path) -> None:
    """Only a helper of the code comes from the old version of the project."""
    installed = tmp_path / "site-packages"
    helper = "def rate() -> int:\n    return {}\n"
    code = "from shop.rates import rate\n\n\ndef charge(n: int) -> int:\n    return rate()\n"
    repository = make({"src/shop/rates.py": helper.format(2), "impl.py": code})
    model = "def charge(n: int) -> int:\n    return 1\n"
    text = '[project]\nname = "Shop"\n\n' + (repository.root / "pyproject.toml").read_text()
    repository.add({"pyproject.toml": text, "policy.py": model})
    (installed / "shop").mkdir(parents=True)
    (installed / "shop/rates.py").write_text(helper.format(1))
    (installed / "shop-1.dist-info").mkdir()
    (installed / "shop-1.dist-info/METADATA").write_text("Name: shop\nVersion: 1\n")
    (installed / "shop-1.dist-info/RECORD").write_text("shop/rates.py,,\n")
    command = [sys.executable, "-B", "-m", "pyfv.cli", "."]
    for folder, expected in [
        (installed, f"shop.rates comes from an installed copy of the project: {installed}/shop"),
        (repository.root / "src", "c: FAILED"),
    ]:
        environment = os.environ | {"PYTHONPATH": str(folder)}
        run = subprocess.run(
            command, cwd=repository.root, env=environment, capture_output=True, text=True
        )
        assert expected in run.stdout, run.stdout + run.stderr
        assert run.returncode == 1


def test_the_metadata_of_a_package_in_its_own_folder(make: Make) -> None:
    """setuptools writes `X.egg-info` next to the source code. This is not an installed copy."""
    repository = make({"policy.py": charge(1)})
    text = '[project]\nname = "shop"\n\n' + (repository.root / "pyproject.toml").read_text()
    repository.add({"pyproject.toml": text, "shop.egg-info/PKG-INFO": "Name: shop\nVersion: 1\n"})
    repository.add({"shop.egg-info/SOURCES.txt": "impl.py\npolicy.py\npyproject.toml\n"})
    repository.commit()
    repository.environment["PYTHONPATH"] = str(repository.root)
    repository.unchanged()


def test_a_package_from_an_index_of_the_job(make: Make, tmp_path: Path) -> None:
    """A job can build a package of this repository, and install it without `direct_url.json`."""
    installed = tmp_path / "site-packages"
    repository = make({"policy.py": uses("fees"), "libs/fees/src/fees.py": extra(1)})
    repository.add({"libs/fees/pyproject.toml": '[project]\nname = "Acme.Fees"\n'})
    repository.environment["PYTHONPATH"] = str(installed)
    repository.commit()
    information = installed / "acme_fees-1.0.dist-info"
    information.mkdir(parents=True)
    (information / "METADATA").write_text("Metadata-Version: 2.1\nName: acme-fees\nVersion: 1.0\n")
    (information / "RECORD").write_text("fees.py,,\n")
    (installed / "fees.py").write_text(extra(1))
    code, output = repository.check()
    assert "the package acme-fees is installed as a copy" in output, output
    assert code == 2


def test_an_empty_base_is_an_error(make: Make) -> None:
    """For example, the variable of a CI system can be empty."""
    repository = make({"policy.py": charge(1)})
    repository.commit()
    code, output = repository.check(base="")
    assert "Cannot compare" in output, output
    assert code == 2


def test_a_base_with_a_wrong_registration(make: Make) -> None:
    repository = make({"policy.py": charge(1), "pyproject.toml": "[tool.pyfv.cases.c]\nx = 1\n"})
    repository.commit()
    repository.add({"pyproject.toml": CASE.format("policy")})
    code, output = repository.check()
    assert "c: MODEL NOT COMPARED" in output, output
    assert code == 3


@pytest.mark.parametrize("target", ["inside", "outside"])
def test_a_specification_behind_a_link(make: Make, tmp_path: Path, target: str) -> None:
    """The base version has the same link, so it would read the new file."""
    folder = (tmp_path if target == "outside" else tmp_path / "repository") / "shared"
    queue = '[tool.pyfv.systems.queue]\nspec = "specs/Q.tla"\noperators = { C = "policy:charge" }\n'
    repository = make({"policy.py": charge(1), "pyproject.toml": queue})
    repository.add({str(folder / "Q.tla"): "---- MODULE Q ----\n====\n"})
    repository.link("specs", folder)
    repository.commit()
    repository.add({str(folder / "Q.tla"): "---- MODULE Q ----\nWeak == TRUE\n====\n"})
    code, output = repository.check()
    if target == "outside":
        assert "specs/Q.tla is not in this git repository" in output, output
        assert code == 2
    else:
        assert "queue: SPECIFICATION CHANGED\n  specs/Q.tla" in output, output
        assert code == 3


# --- A normal project must not need an approval ----------------------------------------------

ROOT = """
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = next(folder for folder in HERE.parents if (folder / ".git").exists())
GIT = ROOT / ".git"  # a worktree has a file with the place of the folder
HEAD = ((Path(GIT.read_text().split()[1]) if GIT.is_file() else GIT) / "HEAD").read_text()
DATA = (ROOT / "secret.txt").read_text()
"""


def test_the_base_version_is_a_real_checkout(make: Make) -> None:
    repository = make(
        {
            ".gitignore": "_version.py\nsecret.txt\n",
            ".gitattributes": "domain.py export-subst\n",
            "impl.py": "",
            "shop/billing.py": charge(1),
            "shop/domain.py": "type Cents = int  # $Format:%H$\n",
            "shop/__init__.py": f"{ROOT}\nfrom shop._version import version\n"
            "from shop.billing import charge as charge\nfrom shop.domain import Cents as Cents\n",
            "policy.py": "from shop import Cents\n\n"
            "def charge(n: Cents) -> Cents:\n    return n + 1\n",
            "pyproject.toml": CASE.format("policy").replace("impl", "shop.billing"),
        }
    )
    repository.link("docs", "/usr/share/doc")
    repository.commit()
    repository.add({"shop/_version.py": "version = 1\n", "secret.txt": "a"})
    repository.unchanged()
    assert repository.git("worktree", "list").count("\n") == 1


FINDER = """
import sys
from importlib.machinery import ModuleSpec

class Finder:
    @staticmethod
    def find_spec(name, target=None):
        if name == "space":
            spec = ModuleSpec(name, None, is_package=True)
            spec.submodule_search_locations = [FOLDER, "__editable__"]
            return spec

def hook(path):
    if path != "__editable__":
        raise ImportError
    return Finder

sys.path_hooks.append(hook)
sys.path.append("__editable__")
"""


@pytest.mark.parametrize("way", ["link", "namespace"])
def test_a_package_that_is_installed_as_editable(make: Make, tmp_path: Path, way: str) -> None:
    """flit makes a link in `site-packages`, and setuptools adds an import hook."""
    repository = make({"src/space/prices.py": extra(1), "policy.py": uses("space.prices")})
    site, folder = tmp_path / "site-packages", repository.root / "src/space"
    site.mkdir()
    if way == "link":
        (site / "space").symlink_to(folder)
    else:
        (site / "sitecustomize.py").write_text(FINDER.replace("FOLDER", repr(str(folder))))
    repository.environment["PYTHONPATH"] = str(site)
    repository.commit()
    repository.unchanged()
    repository.add({"src/space/prices.py": extra(2), "impl.py": charge(2)})
    assert "src/space/prices.py" in repository.changed()


@pytest.mark.parametrize("options", [("--depth", "2"), ("--filter=blob:none",)])
def test_a_clone_without_all_objects(make: Make, tmp_path: Path, options: tuple[str, ...]) -> None:
    """CI systems make such clones. git gets a missing file from the server."""
    origin = make({"policy.py": charge(1)}, name="origin")
    origin.git("config", "uploadpack.allowFilter", "true")
    for _ in range(3):
        origin.commit({"notes": origin.git("rev-list", "--all")})
    origin.commit({"impl.py": charge(2), "policy.py": charge(2)})
    origin.git("clone", "-q", *options, origin.root.as_uri(), str(tmp_path / "clone"))
    origin.root = tmp_path / "clone"
    origin.changed(base="HEAD^1")


@pytest.mark.parametrize(
    ("path", "inside"),
    [
        ("root", "."),
        ("root/a/link/x.py", "a/link/x.py"),  # another version can have another link
        ("root/a/link/../x.py", "a/link/../x.py"),
        ("root/alias/../x.py", "a/link/../x.py"),  # only the second link is in git
        ("root/local/../b/c", "b/c"),
        ("root/local/c/../x.py", "b/x.py"),
        ("root/circle", None),
        ("root/a/../b/c/x.py", "b/c/x.py"),
        ("other/a/x.py", "a/x.py"),
        ("root/a/outside/x.py", None),
        ("rooted/x.py", None),
    ],
)
def test_a_path_from_the_root(tmp_path: Path, path: str, inside: str | None) -> None:
    root = tmp_path.resolve() / "root"
    for folder in ("a", "b/c", "../rooted"):
        (root / folder).mkdir(parents=True)
    (root / "a/link").symlink_to("../b/c")
    (root / "a/outside").symlink_to(tmp_path / "rooted")
    (tmp_path / "other").symlink_to("root")
    (root / "alias").symlink_to("a/link")
    (root / "local").symlink_to(root / "b")
    (root / "circle").symlink_to("circle")
    assert path_in(str(root), str(tmp_path / path), frozenset({"a/link", "a/outside"})) == inside


@pytest.mark.parametrize(
    ("path", "place"),
    [
        ("active/..", "v1"),  # in the new version, this is v2
        ("active/../rates.py", "v1/rates.py"),
        ("v2/../active/../rates.py", "v1/rates.py"),
        ("../new/active/../rates.py", "v1/rates.py"),
        ("active/x.py", "active/x.py"),
        ("v2/bin/..", "v2"),
        ("own/..", "v2"),  # this link is not in git, so all versions use the same one
        ("active/../../..", None),
    ],
)
def test_each_version_has_its_own_links(tmp_path: Path, path: str, place: str | None) -> None:
    tmp_path = tmp_path.resolve()
    for name, target in (("old", "v1/bin"), ("new", "v2/bin")):
        for folder in ("v1/bin", "v2/bin"):
            (tmp_path / name / folder).mkdir(parents=True)
        (tmp_path / name / "active").symlink_to(target)
    (tmp_path / "new/own").symlink_to("v2/bin")
    tracked = frozenset({"active", "v1/rates.py", "v2/rates.py", "v1/bin/x.py", "v2/bin/x.py"})
    copy = Copy(str(tmp_path / "old"), str(tmp_path / "new"), tracked)
    expected = str(tmp_path / "old" / place) if place else None
    assert copy.twin(str(tmp_path / "new" / path)) == expected


# --- py-fv must not change other files --------------------------------------------------------


def test_the_check_never_writes_through_a_link(make: Make, tmp_path: Path) -> None:
    """The new version has links to files outside the copy, and py-fv puts old files there."""
    old = {"policy.py": uses("rules.prices"), "rules/prices.py": extra(1)}
    repository = make(old)
    repository.commit()
    outside = {"policy.py": uses("rules.prices").replace("(n)\n", "(n) + 0\n")}
    outside["rules/prices.py"] = extra(2)
    for name, text in outside.items():
        (repository.root / name).unlink()
        (tmp_path / "outside" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "outside" / name).write_text(text)
    (repository.root / "rules").rmdir()
    repository.add({"shared/policy.py": outside["policy.py"], "impl.py": charge(2)})
    repository.add({"shared/rules/prices.py": outside["rules/prices.py"]})
    repository.link("policy.py", repository.root / "shared/policy.py")
    repository.link("rules", repository.root / "shared/rules")
    repository.changed()
    for name, text in outside.items():
        assert (repository.root / "shared" / name).read_text() == text


# --- Mistakes of the user --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"pyproject.toml": CASE.format("policy") + "modle = 1\n"}, "The registration of c"),
        ({"pyproject.toml": CASE.format("policy") + "rules = 1\n"}, "The registration of c"),
        ({"pyproject.toml": "[tool.pyfv"}, "pyproject.toml: "),
        ({"pyproject.toml": "[tool]\npyfv = false"}, "pyproject.toml: pyfv must be a table"),
        ({"pyproject.toml": "[tool.pyfv]\ncases = []"}, "pyproject.toml: cases must be a table"),
        ({"pyproject.toml": "[tool.pyfv.cases]\nc = 1"}, "The registration of c"),
        ({"pyproject.toml": CASE.format("policy") + "rules = 'policy'\n"}, "The registration of c"),
        ({"pyproject.toml": CASE.format("")}, "The registration of c"),
        (
            {"pyproject.toml": SYSTEM.format("''", "{ A = 'policy:charge' }")},
            "The registration of s",
        ),
        ({"pyproject.toml": SYSTEM.format("'S.tla'", "{}")}, "The registration of s"),
        ({"pyproject.toml": SYSTEM.format("'S.tla'", "false")}, "The registration of s"),
        ({"pyproject.toml": SYSTEM.format("'S.tla'", "{ A = '' }")}, "The registration of s"),
        (
            {"pyproject.toml": SYSTEM.format("'S.tla'", "{ 'A == 1\\n B' = 'policy:charge' }")},
            "The registration of s",
        ),
        ({"pyproject.toml": CASE.format("polcy")}, "Cannot import polcy: ModuleNotFoundError"),
        ({"policy.py": "1 / 0\n"}, "Cannot import policy: ZeroDivisionError"),
    ],
)
def test_a_mistake_has_a_message(make: Make, change: Files, message: str) -> None:
    repository = make({"policy.py": charge(1)})
    repository.commit()
    repository.add(change)
    code, output = repository.check()
    assert output.splitlines()[-1].startswith(message), output
    assert code == 2
