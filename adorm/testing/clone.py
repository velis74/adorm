"""Test classes on a clone of the test database: concurrent transactions that commit, without emptying tables.

`ClonedDatabaseTestCase` is a Django ``TransactionTestCase`` whose class runs on a database created from the test
database as a template (``CREATE DATABASE … TEMPLATE``, PostgreSQL) and dropped after the class. Slots open
connections of their own, as in production, also with the native PostgreSQL driver; the tables are not emptied after
each test.
"""

from __future__ import annotations

import contextlib
import secrets
import time

from collections.abc import Iterable, Iterator

from django.db import connections
from django.db.utils import DatabaseError, OperationalError
from django.test import TransactionTestCase

__all__ = ["ClonedDatabaseTestCase", "cloned_databases"]

_OBJECT_IN_USE = "55006"
_INSUFFICIENT_PRIVILEGE = "42501"
_CLONE_ATTEMPTS = 50
_CLONE_INTERVAL = 0.1


def _sqlstate(exc: BaseException) -> str | None:
    cause = exc.__cause__ or exc
    return getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)


def _sharing(alias: str) -> list[str]:
    """The aliases whose ``DATABASES`` entry names the same database as ``alias``'s (test mirrors included)."""
    entry = connections.settings[alias]
    key = (entry.get("HOST"), entry.get("PORT"), entry["NAME"])
    return [
        other
        for other, settings in connections.settings.items()
        if (settings.get("HOST"), settings.get("PORT"), settings.get("NAME")) == key
    ]


def _create_clone(alias: str) -> str:
    wrapper = connections[alias]
    if wrapper.vendor != "postgresql":
        raise NotImplementedError(f"a cloned test database needs PostgreSQL; alias {alias!r} is {wrapper.vendor}")
    template = wrapper.settings_dict["NAME"]
    name = f"{template[:46]}_clone_{secrets.token_hex(4)}"
    quote = wrapper.ops.quote_name
    with wrapper._nodb_cursor() as cursor:
        for attempt in range(_CLONE_ATTEMPTS):
            try:
                cursor.execute(f"CREATE DATABASE {quote(name)} TEMPLATE {quote(template)}")
                return name
            except OperationalError as exc:
                # The template is in use while a connection of another thread to it closes.
                if _sqlstate(exc) != _OBJECT_IN_USE or attempt == _CLONE_ATTEMPTS - 1:
                    raise
            time.sleep(_CLONE_INTERVAL)
    raise AssertionError("unreachable")


def _drop(alias: str, name: str) -> None:
    wrapper = connections[alias]
    quote = wrapper.ops.quote_name
    with wrapper._nodb_cursor() as cursor:
        try:
            cursor.execute(f"DROP DATABASE IF EXISTS {quote(name)} WITH (FORCE)")
            return
        except DatabaseError as exc:
            # A session of another role (a monitoring agent) that the test's role may not terminate.
            if _sqlstate(exc) != _INSUFFICIENT_PRIVILEGE:
                raise
        for attempt in range(_CLONE_ATTEMPTS):
            try:
                cursor.execute(f"DROP DATABASE IF EXISTS {quote(name)}")
                return
            except OperationalError as exc:
                if _sqlstate(exc) != _OBJECT_IN_USE or attempt == _CLONE_ATTEMPTS - 1:
                    raise
            time.sleep(_CLONE_INTERVAL)


@contextlib.contextmanager
def cloned_databases(aliases: Iterable[str]) -> Iterator[dict[str, str]]:
    """Run the block on clones of the test databases of ``aliases``; yields ``{alias: clone name}``.

    Each database is created with ``CREATE DATABASE … TEMPLATE`` from the alias's test database after Django's
    connections of the running thread to it are closed; the ``NAME`` of every alias on that database (test mirrors
    included) names the clone inside the block. Afterwards the connections of the running thread are closed, the
    names restored and the clones dropped (``WITH (FORCE)``: connections other threads left open end; when the role
    may not end a session there, such as a monitoring agent's, the drop is retried for up to 5 s). PostgreSQL refuses
    a template another session is connected to: such a session (a thread's Django connection closing) is waited for
    up to 5 s."""
    clones: dict[str, str] = {}
    renamed: list[tuple[str, str]] = []
    try:
        for alias in aliases:
            if any(alias in _sharing(cloned) for cloned in clones):
                continue
            sharing = _sharing(alias)
            for other in sharing:
                connections[other].close()
            clones[alias] = _create_clone(alias)
            for other in sharing:
                renamed.append((other, connections.settings[other]["NAME"]))
                connections.settings[other]["NAME"] = clones[alias]
        yield clones
    finally:
        for other, _name in renamed:
            connections[other].close()
        for other, name in reversed(renamed):
            connections.settings[other]["NAME"] = name
        for alias, name in clones.items():
            _drop(alias, name)


class ClonedDatabaseTestCase(TransactionTestCase):
    """A ``TransactionTestCase`` whose class runs on clones of the test databases of its ``databases``
    (`cloned_databases()`): transactions commit and run concurrently, isolated as in production, and the tables are
    not emptied between its tests, which see each other's data. Fixtures load before each test as in
    ``TransactionTestCase``."""

    @classmethod
    def setUpClass(cls) -> None:
        stack = contextlib.ExitStack()
        stack.enter_context(cloned_databases(cls._databases_names(include_mirrors=False)))
        cls.addClassCleanup(stack.close)
        super().setUpClass()

    def _fixture_teardown(self) -> None:
        """Nothing: the clone is dropped after the class."""
