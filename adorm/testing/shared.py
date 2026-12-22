"""The database session of a ``TestCase`` test as the slots of every driver share it, independent of the driver.

`SharedSession` holds what the connections on one session coordinate: whose call runs (`SharedSession.hold()` for a
thread, `SharedSession.holding()` for an event loop), the open transactions as a stack of savepoints, the turns of the
flows (`adorm.executor.turns.TransactionTurns`), the connection options known to be set with ``SET LOCAL`` and the
savepoints a connection left to roll back. The drivers' adapters run the statements: `adorm.testing.django` on Django's
connection wrapper, `adorm.testing.asyncpg` on asyncpg connections attached to the session through
`adorm.testing.pgproxy`.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading

from collections.abc import AsyncIterator, Mapping
from typing import Any

from adorm.exceptions import OperationalError, TransactionOverlapError
from adorm.executor.turns import TransactionTurns

__all__ = ["QUERY_CANCELED", "SharedSession"]

QUERY_CANCELED = "57014"
"""The SQLSTATE of a call cancelled while it waited for the shared test connection, as of a cancelled statement."""


class SharedSession:
    """The database session of a ``TestCase`` test (``test``, an `adorm.testing.django.TestDatabase`) as the slots share
    it.

    One connection at a time runs a call on it: ``owner``. The transactions of the connections are savepoints in the
    test's transaction; ``transactions`` lists the connections with an open one, innermost last. ``defaults`` are the
    options a connection of the alias starts with (`Driver.connection_defaults()`, recorded by `add_defaults()`); the
    options set with ``SET LOCAL`` are tracked across connections (`option_changes()`, `options_applied()`), so a call
    sends only what differs from what the previous call left.

    ``turns`` are the `TransactionTurns` the router takes before it acquires a slot of an alias of this session: a
    transaction, or an operation outside a transaction, of a flow that does not run inside the open transaction waits
    until that transaction ends.

    ``recoveries`` are savepoints that a connection could not roll back itself (its connection broke while it held the
    session): the next call rolls back to each and releases it (`take_recoveries()`) before it runs.
    """

    def __init__(self, test: Any) -> None:
        self.test = test
        self.owner: Any = None
        self.transactions: list[Any] = []
        self.recoveries: list[str] = []
        self.defaults: dict[str, Any] = {}
        self._condition = threading.Condition()
        self._async_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None], Any]] = []
        self._options: dict[str, Any] | None = {}
        self._touched: set[str] = set()
        self._holding = threading.local()
        self.turns = TransactionTurns(
            f"the shared connection of Django's TestCase ({test.alias!r})",
            advice="a test that needs concurrent transactions uses TransactionTestCase",
        )

    # Holding the session

    def acquire(self, connection: Any) -> None:
        """Wait until no other connection runs a call, blocking the thread. Raises `OperationalError` with SQLSTATE
        `QUERY_CANCELED` when ``connection``'s running call is cancelled meanwhile (``connection._cancel_waiting``)."""
        with self._condition:
            while True:
                cancelled = connection._cancel_waiting
                if cancelled is not None and cancelled is connection._current:
                    connection._cancel_waiting = None
                    raise OperationalError(
                        "canceling statement due to user request while waiting for the shared test connection",
                        sqlstate=QUERY_CANCELED,
                    )
                if self.owner is None:
                    self._take(connection)
                    return
                self._condition.wait()

    async def acquire_async(self, connection: Any) -> None:
        """Wait until no other connection runs a call, on the event loop; cancelling the waiting task ends the wait."""
        loop = asyncio.get_running_loop()
        while True:
            with self._condition:
                if self.owner is None:
                    self._take(connection)
                    return
                waiter = loop.create_future()
                self._async_waiters.append((loop, waiter, connection))
            try:
                await waiter
            finally:
                with self._condition:
                    with contextlib.suppress(ValueError):
                        self._async_waiters.remove((loop, waiter, connection))

    def waiting(self, connection: Any) -> bool:
        """Whether ``connection`` waits on an event loop until the session is free (`acquire_async()`)."""
        return any(waiting is connection for _loop, _waiter, waiting in list(self._async_waiters))

    def _take(self, connection: Any) -> None:
        self.owner = connection
        if hasattr(connection, "_holds"):
            connection._holds += 1

    def release(self, connection: Any) -> None:
        with self._condition:
            if self.owner is not connection:
                return
            self.owner = None
            self._condition.notify_all()
            waiters, self._async_waiters = self._async_waiters, []
        for loop, waiter, _connection in waiters:
            with contextlib.suppress(RuntimeError):  # a closed loop
                loop.call_soon_threadsafe(_wake, waiter)

    def hold(self, connection: Any) -> _Hold:
        """``with shared.hold(connection):`` runs the block as ``connection``'s call (`acquire()`, `release()`)."""
        return _Hold(self, connection)

    @contextlib.asynccontextmanager
    async def holding(self, connection: Any) -> AsyncIterator[None]:
        """``async with shared.holding(connection):`` runs the block as ``connection``'s call (`acquire_async()`,
        `release()`); a block nested in one of the same connection does not wait."""
        if self.owner is connection:
            yield
            return
        await self.acquire_async(connection)
        try:
            yield
        finally:
            self.release(connection)

    def cancel(self, connection: Any, cancel: Any) -> None:
        """Cancel ``connection``'s running call: ``cancel()`` while it runs on the session, else end its wait."""
        with self._condition:
            if self.owner is connection:
                cancel()  # the owner cannot change meanwhile, so it cannot reach another connection's statement
            else:
                connection._cancel_waiting = connection._current
                self._condition.notify_all()

    # Connection options

    def option_changes(self, desired: Mapping[str, Any]) -> dict[str, Any]:
        """The options to set with ``SET LOCAL`` so that the session runs with ``desired`` (values other than ``None``),
        the others set before reset; only the differences from what is known to be set. Until `options_applied()`
        the options count as unknown."""
        current = self._options
        names = desired.keys() | (self._touched if current is None else current.keys())
        changes = {
            name: desired.get(name)
            for name in sorted(names)
            if current is None or current.get(name) != desired.get(name)
        }
        if changes:
            self._options = None
        else:
            self._options = dict(desired)
        return changes

    def options_applied(self, desired: Mapping[str, Any], changes: Mapping[str, Any]) -> None:
        """Record that ``changes`` of `option_changes()` ``desired`` are set."""
        self._touched |= changes.keys()
        self._options = dict(desired)

    def forget_options(self) -> None:
        """Treat the options as unknown, after a rollback to a savepoint may have undone a ``SET LOCAL``."""
        self._options = None

    def add_defaults(self, defaults: Mapping[str, Any]) -> None:
        """Record the options a connection of the alias starts with; until a ``SET LOCAL`` is sent they are the
        options known to be set."""
        with self._condition:
            self.defaults.update(defaults)
            if self.owner is None and not self._touched and self._options is not None:
                self._options = dict(self.defaults)

    # Recoveries

    def recover_later(self, savepoint: str) -> None:
        """Leave the rollback to ``savepoint`` and its release to the next call."""
        self.recoveries.append(savepoint)
        self.forget_options()

    def take_recoveries(self) -> list[str]:
        """The statements of the recoveries left (`recover_later()`), innermost first; they are no longer left."""
        savepoints, self.recoveries = self.recoveries, []
        statements = []
        for name in reversed(savepoints):
            statements += [f"ROLLBACK TO SAVEPOINT {name}", f"RELEASE SAVEPOINT {name}"]
        return statements

    # Transactions

    def overlapped(self) -> bool:
        """Whether a transaction is open that the caller's context is not inside."""
        enclosing = enclosing_connections()
        return any(other not in enclosing for other in self.transactions)

    def check_isolated(self, what: str) -> None:
        """Raise `TransactionOverlapError` while a transaction is open that the caller's context is not inside."""
        if self.overlapped():
            raise TransactionOverlapError(
                f"another transaction is open on the shared connection of Django's TestCase and this {what} does not "
                "run inside it; what overlaps a transaction without nesting in it is not isolated there: use "
                "TransactionTestCase"
            )

    def innermost(self, connection: Any) -> bool:
        """Whether ``connection``'s transaction is the innermost open one."""
        return bool(self.transactions) and self.transactions[-1] is connection

    def unwind(self, connection: Any, error: TransactionOverlapError | None) -> None:
        """Roll back ``connection``'s transaction and those opened after it; the later ones get ``error``."""
        index = self.transactions.index(connection)
        try:
            for other in reversed(self.transactions[index:]):
                other._abandon(None if other is connection else error)
        finally:
            del self.transactions[index:]
            self.forget_options()

    async def unwind_async(self, connection: Any, error: TransactionOverlapError | None) -> None:
        """`unwind()` from an event loop: the transactions of connections whose ``_abandon()`` runs Django code are
        abandoned on a thread of their own."""
        index = self.transactions.index(connection)
        try:
            for other in reversed(self.transactions[index:]):
                abandoned = None if other is connection else error
                if getattr(other, "abandons_on_loop", False):
                    other._abandon(abandoned)
                else:
                    await asyncio.to_thread(other._abandon, abandoned)
        finally:
            del self.transactions[index:]
            self.forget_options()


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


class _Hold:
    __slots__ = ("connection", "previous", "shared")

    def __init__(self, shared: SharedSession, connection: Any) -> None:
        self.shared = shared
        self.connection = connection
        self.previous = False

    def __enter__(self) -> None:
        self.shared.acquire(self.connection)
        holding = self.shared._holding
        self.previous = getattr(holding, "active", False)
        holding.active = True

    def __exit__(self, *exc_info: object) -> None:
        self.shared._holding.active = self.previous
        self.shared.release(self.connection)


def enclosing_connections() -> set[Any]:
    """The connections of the transactions active in the current context (of every session) whose leases are not
    released."""
    from adorm.executor.transactions import _active, Atomic

    found = set()
    for transaction in _active.get().values():
        lease = transaction.lease if isinstance(transaction, Atomic) else None
        if lease is not None and not lease.released:
            found.add(lease.slot.connection)
    return found
