"""Test mode of the native PostgreSQL driver: asyncpg connections on the session of Django's ``TestCase``.

In Django's test environment, Django opens the connections of an alias through a `adorm.testing.pgproxy.SessionProxy`
of the process when a registered profile of that alias uses `AsyncpgDriver` (or the alias is named by
`share_test_sessions()`): `route_test_connection()` runs on Django's ``connection_created`` signal. Inside a
``TestCase`` the driver's connections attach to the session of the test's connection through the proxy
(`shared_asyncpg_connection()`) and share it with Django's ORM code and with the Django driver's slots
(`adorm.testing.shared.SharedSession`).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import logging

from collections.abc import AsyncIterator, Callable
from typing import Any, TYPE_CHECKING

import asyncpg

from adorm.drivers.asyncpg.driver import _settings_dict, AsyncpgConnection, compiler_for
from adorm.drivers.django.driver import backend_pid, map_django_error
from adorm.drivers.sql import set_options_sql
from adorm.events import NOTIFY
from adorm.exceptions import InterfaceError, NotSupportedError, TransactionManagementError, TransactionOverlapError
from adorm.testing.django import (
    in_test_environment,
    NO_NOTIFICATIONS,
    OPTIONS_SAVEPOINT,
    shared_test_connection,
    SharedTestConnection,
    TestDatabase,
)
from adorm.testing.pgproxy import ATTACH_PARAMETER, proxy_at, session_proxy

if TYPE_CHECKING:
    from adorm.drivers.asyncpg.driver import AsyncpgDriver
    from adorm.drivers.base import Profile
    from adorm.events import Emit

__all__ = [
    "NOT_ROUTED",
    "SharedAsyncpgMixin",
    "route_test_connection",
    "routes_alias",
    "share_test_sessions",
    "shared_asyncpg_class",
    "shared_asyncpg_connection",
]

logger = logging.getLogger("adorm.testing.asyncpg")

NOT_ROUTED = (
    "Django's connection of alias {alias!r} did not open through adorm's test proxy, so the asyncpg driver cannot "
    "share the session of Django's TestCase: register the profile with the asyncpg driver (or call "
    "adorm.testing.asyncpg.share_test_sessions({alias!r})) before Django connects, and give the DATABASES entry no "
    "OPTIONS['pool'] or sslmode that requires SSL"
)
"""The message of the `NotSupportedError` of a connection inside a ``TestCase`` whose test connection is not on the
proxy."""

_REQUIRED_SSL = frozenset({"require", "verify-ca", "verify-full"})
_ids = itertools.count(1)
_shared_aliases: set[str] = set()

_ABORTED = "current transaction is aborted, commands ignored until end of transaction block"


def share_test_sessions(*aliases: str) -> None:
    """Have Django open the connections of ``aliases`` through the test proxy in Django's test environment, also
    without a registered profile of the asyncpg driver (pools built from profiles directly). Takes effect for
    connections Django opens afterwards."""
    _shared_aliases.update(aliases)


def routes_alias(alias: str) -> bool:
    """Whether Django's connections of ``alias`` pass through the test proxy: `share_test_sessions()` named it, or a
    profile of adorm's settings for it uses the asyncpg driver (a driver given by import path is imported)."""
    from adorm.drivers.asyncpg.driver import AsyncpgDriver
    from adorm.settings import profiles

    if alias in _shared_aliases:
        return True
    for profile in profiles:
        if profile.alias != alias:
            continue
        try:
            driver = profile.get_driver()
        except Exception:  # noqa: BLE001, S112 - a profile that cannot load its driver uses no proxy
            continue
        if isinstance(driver, AsyncpgDriver):
            return True
    return False


def route_test_connection(wrapper: Any) -> None:
    """Reconnect Django's connection wrapper ``wrapper``, just connected, through the process's test proxy
    (`adorm.testing.pgproxy.session_proxy()`) in Django's test environment when `routes_alias()` its alias.

    Django's ``connect()`` runs again with ``HOST`` and ``PORT`` of the proxy, in a copy of ``wrapper.settings_dict``
    that the wrapper uses only while it connects, and the direct connection is closed. Only a wrapper with the alias's
    ``DATABASES`` entry as its ``settings_dict`` and Django's own ``get_new_connection()`` is routed. A connection with
    ``OPTIONS["pool"]`` or an ``sslmode`` that requires SSL is left as it is: the proxy reaches the server without SSL.
    When the reconnect fails, a warning is logged and the wrapper keeps its direct connection."""
    from django.db import connections

    if wrapper.vendor != "postgresql" or not in_test_environment() or not routes_alias(wrapper.alias):
        return
    if wrapper.settings_dict is not connections.settings.get(wrapper.alias) or "get_new_connection" in vars(wrapper):
        return  # settings of its own (a Django driver slot's outside a TestCase) or a hook that opens its connection
    settings = wrapper.settings_dict
    options = settings.get("OPTIONS") or {}
    if options.get("pool") or options.get("sslmode") in _REQUIRED_SSL:
        return
    raw = wrapper.connection
    if raw is None or proxy_at(getattr(getattr(raw, "info", None), "host", None)) is not None:
        return
    proxy = session_proxy(settings.get("HOST") or "", settings.get("PORT") or None)
    # A copy: the alias's DATABASES entry is shared by the wrappers of every thread.
    wrapper.settings_dict = {**settings, "HOST": proxy.host, "PORT": str(proxy.port)}
    try:
        wrapper.connect()
    except Exception:
        # The direct connection stays the wrapper's; a TestCase's asyncpg slots then raise NOT_ROUTED.
        logger.warning(
            "reconnecting %r through %r failed; it stays connected directly", wrapper.alias, proxy, exc_info=True
        )
        routed = wrapper.connection
        if routed is not None and routed is not raw:
            with contextlib.suppress(Exception):
                routed.close()
        wrapper.connection = raw
        return
    finally:
        wrapper.settings_dict = settings
    raw.close()


def _cause(exc: BaseException, kind: type[BaseException]) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, kind):
            return True
        seen = seen.__cause__
    return False


class SharedAsyncpgMixin:
    """Makes an `AsyncpgConnection` class use the session of Django's ``TestCase`` (`shared_asyncpg_class()`).

    The connection is an asyncpg connection attached through the test proxy to the session of the test's connection.
    Every call holds the session (`adorm.testing.shared.SharedSession.holding()`); the Django driver's slots and Django
    ORM code of other threads take turns with it. The rules of the Django driver's test mode apply
    (`adorm.testing.django.SharedConnectionMixin`):

    - A transaction is a savepoint in the test's transaction; ``begin`` and an operation outside a transaction raise
      `TransactionOverlapError` when a transaction they are not inside is open; ending a transaction while one begun
      inside it is open rolls back both.
    - An operation outside a transaction runs in a savepoint of its own; one whose cached statement the database
      invalidated (``InvalidCachedStatementError`` after DDL in the session) runs once more, as asyncpg reruns it
      outside a transaction, and so does one whose prepared statement another client of the session deallocated
      (``InvalidSQLStatementNameError`` after ``DEALLOCATE ALL``), with the connection's statement cache emptied.
    - A statement that fails inside a transaction rolls back to the transaction's innermost savepoint at once; until
      the transaction or a savepoint is rolled back, operations, savepoints and their releases raise the error of
      SQLSTATE ``25P02``, and a commit rolls back and raises `TransactionManagementError`, as on a connection of its
      own. A cancelled statement rolls back the operation's savepoint, or the transaction, and the connection leaves
      the pool, as in production.
    - Connection options are kept per connection and applied with ``SET LOCAL`` before each operation.
    - A profile with ``params`` that differ from the wrapper's settings or a ``connect`` hook cannot attach; SQL a
      profile hook runs raises `NotSupportedError`; ``listen()`` raises `NotSupportedError`.

    `in_transaction()` follows the connection's own transaction, not the session's: true inside a transaction and
    inside a write's atomic block, which outside a transaction runs in a savepoint of its own, as in production.
    """

    abandons_on_loop = True
    """`SharedSession.unwind_async()` abandons the transaction on the event loop: `_abandon()` runs no statement."""

    conn: asyncpg.Connection
    profile: Any
    driver: Any
    _savepoints: list[str]
    _rollback_only: int | None
    _statement_failed: bool
    _usable: bool
    _closed: bool

    def __init__(self, *args: Any, shared: SharedTestConnection, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._shared = shared
        self._holds = 0
        self._cancel_waiting: Any = None
        self._current: Any = None
        self._transaction: str | None = None
        self._block: str | None = None
        self._failed = False
        self._overlap: TransactionOverlapError | None = None
        self._session_options: dict[str, Any] = {}
        self._local_options: dict[str, Any] = {}
        self._option_savepoints: list[tuple[str, dict[str, Any]]] = []
        self._attached = False

    def _attach(self) -> None:
        defaults = self.driver.connection_defaults(self.profile)
        self._session_options = dict(defaults)
        self._shared.add_defaults(defaults)
        self._shared.attach()
        self._attached = True

    @property
    def holds_session(self) -> bool:
        """Whether the running call holds the shared session now."""
        return self._shared.owner is self

    @property
    def session_holds(self) -> int:
        """How many times the connection has taken the shared session."""
        return self._holds

    def in_transaction(self) -> bool:
        return self._transaction is not None or self._block is not None

    # Holding the session

    @contextlib.asynccontextmanager
    async def _holding(self) -> AsyncIterator[None]:
        if self._closed:
            raise InterfaceError("asyncpg connection is closed")
        async with self._shared.holding(self):
            for sql in self._shared.take_recoveries():
                try:
                    await self._raw(sql)
                except Exception:
                    logger.warning("rolling back a savepoint another connection left failed: %s", sql, exc_info=True)
            yield

    async def _raw(self, sql: str) -> str:
        """Run ``sql`` to its end, also when the call is cancelled meanwhile; errors are mapped."""
        task = asyncio.ensure_future(self.conn.execute(sql))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({task})
            if not task.cancelled() and task.exception() is not None:
                self._usable = False
            raise
        except Exception as exc:
            mapped = self._mapped(exc)  # type: ignore[attr-defined]
            if mapped is exc:
                raise
            raise mapped from exc

    async def _undo(self, name: str) -> None:
        """Roll back to the savepoint ``name`` and release it; when the connection cannot, the next call does."""
        try:
            await self._raw(f"ROLLBACK TO SAVEPOINT {name}")
            await self._raw(f"RELEASE SAVEPOINT {name}")
        except BaseException:
            self._usable = False
            self._shared.recover_later(name)
            raise

    def _aborted(self) -> BaseException:
        cause = asyncpg.exceptions.InFailedSQLTransactionError(_ABORTED)
        error = self._mapped(cause)  # type: ignore[attr-defined]
        error.__cause__ = cause
        return error

    async def _session_failed(self) -> bool:
        """Whether the session is in a failed transaction: a savepoint cannot be created."""
        try:
            await self._raw("SAVEPOINT adorm_probe")
        except asyncio.CancelledError:
            raise
        except Exception:
            return True
        await self._raw("RELEASE SAVEPOINT adorm_probe")
        return False

    # Checks

    def _check_overlap(self) -> None:
        error = self._overlap
        if error is not None:
            raise TransactionOverlapError(str(error))

    def _innermost(self) -> bool:
        return self._shared.innermost(self)

    def _check_innermost(self, what: str) -> None:
        if self._transaction is not None and not self._innermost():
            raise TransactionOverlapError(
                f"{what} while a transaction that began inside it is open on the shared connection of Django's TestCase"
            )

    # Operations

    async def _execute(self, operation: Any) -> Any:
        async with self._holding():
            self._check_overlap()
            if self._transaction is not None:
                self._check_innermost("an operation of this transaction cannot run")
                if self._failed:
                    raise self._aborted()
                await self._apply_options()
                try:
                    return await super()._execute(operation)  # type: ignore[misc]
                except BaseException as exc:
                    await self._after_failure(exc)
                    raise
            self._shared.check_isolated("operation")
            await self._apply_options()
            retried = False
            while True:
                name = f"adorm_op_{next(_ids)}"
                await self._raw(f"SAVEPOINT {name}")
                try:
                    result = await super()._execute(operation)  # type: ignore[misc]
                except BaseException as exc:
                    self._block = None  # rolled back with the operation's savepoint
                    self._rollback_only = None
                    await self._undo(name)
                    if retried or not self._usable:
                        raise
                    if _cause(exc, asyncpg.InvalidSQLStatementNameError):
                        # Another client of the session deallocated asyncpg's prepared statements.
                        self.conn._drop_local_statement_cache()
                    elif not _cause(exc, asyncpg.InvalidCachedStatementError):
                        raise
                    retried = True
                    continue
                await self._raw(f"RELEASE SAVEPOINT {name}")
                return result

    async def _after_failure(self, exc: BaseException) -> None:
        """Bring the session back to a usable state after ``exc`` of an operation inside the transaction."""
        if isinstance(exc, asyncio.CancelledError) or self.is_cancellation(exc) or not self._usable:  # type: ignore[attr-defined]
            # As in production, the connection leaves the pool and its transaction is rolled back.
            self._usable = False
            name = self._transaction
            await self._shared.unwind_async(
                self, TransactionOverlapError("the transaction this one began inside ended with its slot")
            )
            if name is not None:
                await self._undo(name)
            return
        if self._statement_failed and await self._session_failed():
            target = self._savepoints[-1] if self._savepoints else self._transaction
            await self._raw(f"ROLLBACK TO SAVEPOINT {_quote(target, self._savepoints)}")
            self._failed = True
            self._shared.forget_options()

    # Transactions

    async def begin(self) -> None:
        async with self._holding():
            self._overlap = None
            if self._transaction is not None:
                raise TransactionManagementError("a transaction is already open on this connection")
            self._shared.check_isolated("transaction")
            name = f"adorm_tx_{next(_ids)}"
            await self._raw(f"SAVEPOINT {name}")
            self._transaction = name
            self._savepoints = []
            self._rollback_only = None
            self._failed = False
            self._local_options = {}
            self._option_savepoints = []
            self._shared.transactions.append(self)

    async def _end_check(self) -> None:
        """Raise `TransactionOverlapError` after rolling back, when a transaction begun inside this one is open."""
        if self._transaction is None or self._innermost():
            return
        name = self._transaction
        error = TransactionOverlapError(
            "a transaction that began inside this one on the shared connection of Django's TestCase is still open; "
            "both were rolled back"
        )
        await self._shared.unwind_async(self, error)
        await self._undo(name)
        raise error

    async def commit(self) -> None:
        async with self._holding():
            if self._overlap is not None:
                self._overlap, error = None, self._overlap
                raise TransactionOverlapError(str(error))
            await self._end_check()
            name = self._transaction
            try:
                if name is None:
                    raise TransactionManagementError("no transaction is open on this connection")
                if self._failed:
                    await self._undo(name)
                    raise TransactionManagementError("the transaction failed earlier, so it was rolled back")
                if self._rollback_only is not None:
                    await self._undo(name)
                    raise TransactionManagementError(
                        "a write failed partway through, so the transaction was rolled back"
                    )
                await self._raw(f"RELEASE SAVEPOINT {name}")
            finally:
                self._ended()

    async def rollback(self) -> None:
        async with self._holding():
            if self._overlap is not None:
                self._overlap = None  # rolled back already
                return
            await self._end_check()
            name = self._transaction
            try:
                if name is not None:
                    await self._undo(name)
            finally:
                self._ended()
                self._shared.forget_options()

    async def _begin_block(self) -> None:
        """The atomic block of a write outside a transaction: a savepoint in the operation's savepoint."""
        name = f"adorm_block_{next(_ids)}"
        await self._raw(f"SAVEPOINT {name}")
        self._block = name

    async def _commit_block(self) -> str:
        name, self._block = self._block, None
        await self._raw(f"RELEASE SAVEPOINT {name}")
        return "COMMIT"

    async def _rollback_block(self) -> None:
        name, self._block = self._block, None
        if name is not None:
            await self._undo(name)

    def _ended(self) -> None:
        if self in self._shared.transactions:
            self._shared.transactions.remove(self)
        self._transaction = None
        self._failed = False
        self._rollback_only = None
        self._savepoints = []
        self._local_options = {}
        self._option_savepoints = []

    def _abandon(self, error: TransactionOverlapError | None) -> None:
        """Forget the open transaction; ``error`` is raised by the next call. The savepoint is rolled back by the
        caller: with an enclosing savepoint, or by the connection that unwinds."""
        self._overlap = error
        self._transaction = None
        self._failed = False
        self._rollback_only = None
        self._savepoints = []
        self._local_options = {}
        self._option_savepoints = []

    def _check_savepoint_order(self) -> None:
        self._check_overlap()
        self._check_innermost("a savepoint of this transaction cannot be created or ended")

    async def _savepoint(self, name: str) -> None:
        async with self._holding():
            self._check_savepoint_order()
            if self._failed:
                raise self._aborted()
            await super()._savepoint(name)  # type: ignore[misc]
            self._option_savepoints.append((name, dict(self._local_options)))

    async def _release_savepoint(self, name: str) -> None:
        async with self._holding():
            self._check_savepoint_order()
            if self._failed:
                raise self._aborted()
            await super()._release_savepoint(name)  # type: ignore[misc]
            index = self._option_index(name)
            if index is not None:
                del self._option_savepoints[index:]

    async def _rollback_to_savepoint(self, name: str) -> None:
        async with self._holding():
            self._check_savepoint_order()
            try:
                await super()._rollback_to_savepoint(name)  # type: ignore[misc]
            finally:
                self._shared.forget_options()
            self._failed = False
            index = self._option_index(name)
            if index is not None:
                self._local_options = dict(self._option_savepoints[index][1])
                del self._option_savepoints[index + 1 :]

    def _option_index(self, name: str) -> int | None:
        return next((i for i, (saved, _) in enumerate(self._option_savepoints) if saved == name), None)

    # Connection options

    async def _set_options(self, options: dict[str, Any], local: bool) -> None:
        """Record the options; `_apply_options()` sets them before each operation. A value the database refuses
        raises here: the options are tried with ``SET LOCAL`` in a savepoint that is rolled back."""
        sql = set_options_sql(options, local)  # validates them
        if sql and any(value is not None for value in options.values()):
            async with self._holding():
                await self._run_in_savepoint(set_options_sql(options, local=True), keep=False)
        if local:
            self._local_options.update(options)
            return
        for name, value in options.items():
            if value is None:
                self._session_options.pop(name, None)
            else:
                self._session_options[name] = value

    def _options_in_effect(self) -> dict[str, Any]:
        options = dict(self._session_options)
        if self._transaction is not None:
            options.update(self._local_options)
        return {name: value for name, value in options.items() if value is not None}

    async def _apply_options(self) -> None:
        desired = self._options_in_effect()
        changes = self._shared.option_changes(desired)
        if changes:
            await self._run_in_savepoint(set_options_sql(changes, local=True))
            self._shared.options_applied(desired, changes)

    async def _run_in_savepoint(self, sql: str, *, keep: bool = True) -> None:
        await self._raw(f"SAVEPOINT {OPTIONS_SAVEPOINT}")
        try:
            await self._raw(sql)
        except BaseException:
            await self._undo(OPTIONS_SAVEPOINT)
            raise
        if not keep:
            await self._raw(f"ROLLBACK TO SAVEPOINT {OPTIONS_SAVEPOINT}")
        await self._raw(f"RELEASE SAVEPOINT {OPTIONS_SAVEPOINT}")

    # Notifications and hooks

    async def _listen(self, channel: str) -> None:  # noqa: ARG002 - the contract's signature
        raise NotSupportedError(NO_NOTIFICATIONS, driver=self.driver.name, unsupported=[NOTIFY])

    async def call_hook(self, hook: Callable[..., Any], *args: Any) -> Any:
        """`DriverConnection.call_hook()`; a statement the hook runs raises `NotSupportedError` afterwards: its effect
        on the session would reach every slot."""
        queries = self.conn._protocol.queries_count
        result = await super().call_hook(hook, *args)  # type: ignore[misc]
        if self.conn._protocol.queries_count != queries:
            raise NotSupportedError(
                f"a hook of profile {self.profile.name!r} ran SQL on the shared session of Django's TestCase, where "
                "its effect would reach every slot; return connection options from the hook or use TransactionTestCase",
                driver=self.driver.name,
            )
        return result

    # Closing

    async def close(self) -> None:
        if self._closed:
            return
        try:
            name = self._transaction
            if name is not None and self._shared.test.current() and self in self._shared.transactions:
                async with self._holding():
                    await self._shared.unwind_async(
                        self,
                        TransactionOverlapError(
                            "the transaction this one began inside ended with its slot; both were rolled back"
                        ),
                    )
                    if self._usable and not self.conn.is_closed():
                        await self._undo(name)
                    else:
                        self._shared.recover_later(name)
        except Exception:
            logger.exception("rolling back the transaction of a closed connection failed")
        finally:
            self._transaction = None
            if self._attached:
                self._attached = False
                self._shared.detach()
            await super().close()  # type: ignore[misc]


def _quote(name: str | None, logical: list[str]) -> str:
    """The SQL name of the savepoint ``name``: a savepoint of ``logical`` (created by `_savepoint()`) is quoted."""
    if name is None:
        raise TransactionManagementError("no transaction is open on this connection")
    if name in logical:
        return '"' + name.replace('"', '""') + '"'
    return name


@functools.cache
def shared_asyncpg_class(cls: type[AsyncpgConnection]) -> type[AsyncpgConnection]:
    """``cls``, an `AsyncpgConnection` class, with `SharedAsyncpgMixin`; one class per ``cls``."""
    if not (isinstance(cls, type) and issubclass(cls, AsyncpgConnection)):
        raise TypeError(f"a shared test connection extends an AsyncpgConnection class, not {cls!r}")
    return type(f"Shared{cls.__name__}", (SharedAsyncpgMixin, cls), {"__module__": cls.__module__})


async def shared_asyncpg_connection(
    driver: AsyncpgDriver, profile: Profile, emit: Emit, test: TestDatabase
) -> AsyncpgConnection:
    """A connection of `shared_asyncpg_class()` of ``driver.connection_class`` attached to the session of ``test``,
    a ``TestCase``'s test database, through the test proxy. Raises `NotSupportedError` for a profile with ``params``
    that differ from the wrapper's settings or a ``connect`` hook, and with `NOT_ROUTED` when the test's connection
    did not open through the proxy."""
    wrapper = test.wrapper
    if profile.connect is not None or any(wrapper.settings_dict.get(k) != v for k, v in profile.params.items()):
        raise NotSupportedError(
            f"profile {profile.name!r} sets params or a connect hook, which the shared connection of Django's "
            "TestCase cannot apply; use TransactionTestCase"
        )
    shared = shared_test_connection(test)
    raw = wrapper.connection
    proxy = proxy_at(getattr(getattr(raw, "info", None), "host", None))
    pid = backend_pid(wrapper)
    if proxy is None or not proxy.has_session(pid):
        raise NotSupportedError(NOT_ROUTED.format(alias=profile.alias), driver=driver.name)
    settings = _settings_dict(profile)
    conn = None
    try:
        conn = await asyncpg.connect(
            host=proxy.host,
            port=proxy.port,
            user=settings.get("USER") or None,
            database=settings.get("NAME") or None,
            server_settings={ATTACH_PARAMETER: str(pid)},
        )
        compiler = compiler_for(profile, conn)
    except BaseException as exc:
        if conn is not None:
            conn.terminate()
        mapped = map_django_error(exc)
        if mapped is exc:
            raise
        raise mapped from exc
    connection = shared_asyncpg_class(driver.connection_class)(driver, profile, emit, conn, compiler, shared=shared)
    connection._test = test
    connection._attach()  # type: ignore[attr-defined]
    return connection
