"""Choose the packages of `corpus.json` with a fixed rule, and pin their files.

The packages of `develop` are a list that a person wrote. We have looked at their functions. So
they cannot show if py-fv is general. The packages of `evaluate` come from this rule:

1. Take the 2,000 most downloaded packages of PyPI, from hugovk/top-pypi-packages.
2. Remove the packages of `develop`, and names that contain a word of `NOT_LOGIC`.
3. Sort them by the SHA-256 hash of the name. This is a random order that nobody can influence.
4. Take the first 50 with a pure Python wheel of at most 5 MB and 10 typed functions with logic.

The list of downloads changes each month. So the reference is `corpus.json` and not this script.
"""

import hashlib
import json
import sys
import urllib.request
from typing import Any

from measure import CORPUS, Package, analyse

TOP = "https://raw.githubusercontent.com/hugovk/top-pypi-packages/main/top-pypi-packages.min.json"
NOT_LOGIC = ("types-", "stubs", "sdk", "azure-", "google-", "aws", "boto", "grpc", "opentelemetry")
MAX_SIZE = 5_000_000


def load(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def pin(name: str, version: str | None, corpus: str) -> Package | None:
    """Return the newest wheel, or the one of a fixed version."""
    data = load(f"https://pypi.org/pypi/{name}/{f'{version}/' if version else ''}json")
    wheels = [f for f in data["urls"] if f["packagetype"] == "bdist_wheel" and not f["yanked"]]
    if corpus == "evaluate":
        wheels = [f for f in wheels if f["filename"].endswith("-none-any.whl")]
        wheels = [f for f in wheels if f["size"] <= MAX_SIZE]
    if not wheels:
        return None
    file = min(wheels, key=lambda f: ("none-any" not in f["filename"], f["filename"]))
    return Package(name, data["info"]["version"], file["url"], file["digests"]["sha256"], corpus)


def main() -> None:
    """The arguments are the packages of `develop`, for example `rich==15.0.0`."""
    develop = dict(argument.split("==") for argument in sys.argv[1:])
    pins = [pin(name, version, "develop") for name, version in sorted(develop.items())]
    ranked = [row["project"] for row in load(TOP)["rows"][:2000]]
    rest = [n for n in ranked if n not in develop and not any(word in n for word in NOT_LOGIC)]
    chosen: list[Package] = []
    for name in sorted(rest, key=lambda n: hashlib.sha256(n.encode()).hexdigest()):
        found = pin(name, None, "evaluate")
        if found and len(analyse(found)[2]) >= 10:
            chosen.append(found)
        if len(chosen) == 50:
            break
    items = [p for p in (*pins, *chosen) if p]
    fields = ("name", "version", "url", "sha256", "corpus")
    lines = [json.dumps({field: getattr(p, field) for field in fields}) for p in items]
    CORPUS.write_text("[\n" + ",\n".join(lines) + "\n]\n")
    print(f"{len(items) - len(chosen)} packages for develop, {len(chosen)} for evaluate")


if __name__ == "__main__":
    main()
