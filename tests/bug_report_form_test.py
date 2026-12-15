# Copyright (c) The btclib developers
# Distributed under the MIT software license, see the accompanying
# LICENSE file or https://opensource.org/license/mit for the full text.

"""The bug report form asks which distribution provides `rocksdict`."""

import re
import shlex
import subprocess
import sys
from importlib.metadata import version
from itertools import takewhile
from pathlib import Path

import pytest

_FORM = Path(__file__).parents[1] / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
_SPLIT_LINE = "        packages_distributions as p;\n"


def _indent(line: str) -> int:
    """Return how many spaces `line` opens with."""
    return len(line) - len(line.lstrip(" "))


def _platform_description(text: str) -> str:
    """Return the `platform` field's description as YAML folds it.

    It reads one shape: a `description: >` block whose lines are all
    non-empty and equally indented, which YAML folds into one line, each
    line break read as one space. It refuses any other shape, as an
    empty line or a more-indented one, where YAML keeps a line break.
    """
    _, found_field, field = text.partition("id: platform\n")
    assert found_field, "the form has no `platform` field"
    lines = field.split("\n")
    start = [line.strip() for line in lines].index("description: >")
    key = _indent(lines[start])
    block = list(
        takewhile(
            lambda line: not line.strip() or _indent(line) > key,
            lines[start + 1 :],
        )
    )
    assert all(line.strip() for line in block), (
        "an empty line in the description: YAML keeps a line break there"
    )
    assert len({_indent(line) for line in block}) == 1, (
        "a line indented differently in the description: YAML keeps a line break there"
    )
    return " ".join(line.strip() for line in block)


def _platform_command(text: str) -> list[str]:
    """Return the `python -c` command the `platform` field gives."""
    found = re.search(r"`(python -c '[^`]*')`", _platform_description(text))
    assert found, "the `platform` field gives no `python -c` command"
    return shlex.split(found[1])


def test_the_bug_report_form_names_rocksdict_for_a_pypi_install() -> None:
    """ISS 2478: the form asks which distribution provides `rocksdict`.

    A checkout and every PyPI release from 2026.9.4 on import the store's
    `rocksdict` module, so the form names no `sqlite3` store for a
    reporter to give in place of the command's answer. The command,
    run as the form renders it, names the distribution that provides
    the module, `btclib-rocksdict` here (issue #2643), and its version.
    """
    text = _FORM.read_text(encoding="utf-8")
    command = _platform_command(text)
    assert command[:2] == ["python", "-c"]
    answer = subprocess.run(  # noqa: S603
        [sys.executable, *command[1:]],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    ).stdout
    assert answer.strip() == repr([("btclib-rocksdict", version("btclib-rocksdict"))])
    assert "sqlite3" not in text


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param(f"\n{_SPLIT_LINE}", id="an empty line"),
        pytest.param(f"  {_SPLIT_LINE}", id="a more-indented line"),
    ],
)
def test_a_description_yaml_does_not_fold_into_one_line_is_refused(
    shape: str,
) -> None:
    """A line break YAML keeps in the command fails the read, not passes.

    With an empty line before `packages_distributions as p;`, GitHub
    renders the command with a line break that Python reads as a syntax
    error, so a read that joined the lines anyway would pass a command
    that fails for the reporter.
    """
    text = _FORM.read_text(encoding="utf-8")
    assert _SPLIT_LINE in text
    with pytest.raises(AssertionError, match="YAML keeps a line break"):
        _platform_description(text.replace(_SPLIT_LINE, shape))
