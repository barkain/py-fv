"""The base version must be a complete copy of the old commit, and the user's files stay the same.

An independent attack on this project found most of these cases.
"""

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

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
def test_the_code_chooses_an_installed_file(make: Make, tmp_path: Path, part: str) -> None:
    """Both versions have the same environment, but not the same `sys.path`."""
    fee = "from typing import Annotated\nfrom annotated_types import Ge\n"
    fee += "Fee = Annotated[int, Ge({})]\ndef fee(n: int) -> int:\n    return {}\n"
    for name, low, value in (("old", 0, "max(n, 0)"), ("new", -9, "n")):
        folder = tmp_path / name / "site-packages"
        folder.mkdir(parents=True)
        (folder / "fees.py").write_text(fee.format(low, value))
    kind, call = ("int", "fee(n)") if part == "helper" else ("Fee", "n")
    policy = f"from fees import Fee, fee\n\ndef charge(n: {kind}) -> int:\n    return {call}\n"
    path = f"import sys\nsys.path.insert(0, {str(tmp_path)!r} + '/{{}}/site-packages')\n"
    impl = f"{path}from fees import Fee\n\ndef charge(n: {kind}) -> int:\n    return {{}}\n"
    repository = make({"impl.py": impl.format("old", "max(n, 0)"), "policy.py": policy})
    repository.commit()
    repository.unchanged()
    repository.add({"impl.py": impl.format("new", "n")})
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
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = next(folder for folder in HERE.parents if (folder / ".git").exists())
subprocess.run(["git", "rev-parse", "HEAD"], cwd=HERE, check=True, capture_output=True)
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
