"""The how-to recipe docs/howto/validating-input.md on every driver that runs ``full_clean``: its blocks run in order
and give the values the recipe states."""

from __future__ import annotations

import ast
import datetime
import re
import textwrap

from pathlib import Path

import pytest

from tests.clubmodels.clubs import Member

pytestmark = pytest.mark.django_db(transaction=True)

RECIPE = Path(__file__).parent.parent.parent / "docs" / "howto" / "validating-input.md"
PYTHON_FENCE = re.compile(r"^( *)```(?:python|py)\b[^\n]*\n(.*?)^\1```", re.MULTILINE | re.DOTALL)


@pytest.mark.usefixtures("router")
async def test_the_recipe_gives_the_values_it_states(driver):
    if "full_clean" not in driver.capabilities.operations:
        pytest.skip("the driver does not run full_clean")
    namespace = {"Member": Member}
    for match in PYTHON_FENCE.finditer(RECIPE.read_text(encoding="utf-8")):
        code = compile(textwrap.dedent(match.group(2)), str(RECIPE), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        await eval(code, namespace)  # noqa: S307 - the recipe's own code
    assert namespace["errors"] == {"last_name": ["max_length"], "level": ["invalid_choice"]}
    assert namespace["too_long"].params["limit_value"] == 60
    assert namespace["joined"] == datetime.datetime(2026, 3, 2, 7, 0, tzinfo=datetime.UTC)
    stored = await Member.objects.get(email="ana.novak@example.com")
    assert (stored.last_name, stored.level, stored.joined) == ("Novak", "advanced", namespace["joined"])
    assert namespace["partial"] == {"last_name": ["Ensure this value has at most 60 characters (it has 61)."]}
