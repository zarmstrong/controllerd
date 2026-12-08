"""Loading frozen fixtures and failing with a message that names the contract."""

import json

import pytest

from .layout import FIXTURES, GOLDEN_MESSAGE, baseline


def fixture_path(name):
    return FIXTURES / name


def load(name):
    return json.loads((FIXTURES / name).read_text())


def fail(contract: str, detail: str = "") -> None:
    msg = GOLDEN_MESSAGE.format(contract=contract, baseline=baseline())
    pytest.fail(msg + ("\n" + detail if detail else ""), pytrace=False)


def check(contract: str, actual, expected) -> None:
    if actual != expected:
        fail(contract, f"expected (frozen): {expected!r}\nactual (now):      {actual!r}")


def check_true(contract: str, ok: bool, detail: str = "") -> None:
    if not ok:
        fail(contract, detail)
