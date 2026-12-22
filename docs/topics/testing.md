# Testing

Code that uses adorm is tested with Django's test classes unchanged. While Django's test environment is set up
(Django's test runner, its parallel workers, pytest-django), the [Django driver](/topics/django-driver) and the
[native PostgreSQL driver](/topics/postgresql-driver) look up the test's database connection whenever a slot opens a
connection:

| Test | Slots |
|---|---|
| `TestCase` (pytest-django's `django_db`) | share the test's database session: they see the test's data, and everything they write is rolled back with the test |
| `TransactionTestCase` (`django_db(transaction=True)`) | open connections of their own to the process's test database, as in production |

No setting, base class or test runner is needed; the parts are in [`adorm.testing`](/ref/testing). The native
driver shares the session through a local proxy ([below](#the-native-postgresql-driver-in-a-testcase)).

## Inside a `TestCase`

The pool works as configured, with several slots, and every slot's connection is the test's connection. A slot holds
it for one call at a time (an operation, a `BEGIN`, a `COMMIT`); flows take turns on it. Concurrent operations work,
and `setUpTestData()`, the test and adorm's writes see the same data:

```python
import asyncio

from asgiref.sync import sync_to_async
from django.test import TestCase

import adorm
from club import models as orm
from club.adorm_models import Member


class MemberTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        orm.Member.objects.create(name="Ann")

    async def test_rename(self):
        member = await Member.objects.get(name="Ann")      # the row setUpTestData() created
        member.name = "Anna"
        await member.save()
        # Django's ORM on the test's thread sees the change; the test's rollback removes it.
        assert (await sync_to_async(orm.Member.objects.get)(pk=member.pk)).name == "Anna"
        assert await Member.objects.filter(name="Anna").count() == 1

    async def test_concurrent_reads(self):
        counts = await asyncio.gather(*(Member.objects.count() for _ in range(10)))   # several slots
        assert counts == [1] * 10
```

An operation outside a transaction runs in a savepoint of its own, so a failing one (an `IntegrityError`, for
example) leaves the test's transaction usable.

Django ORM code of the test or of the code under test uses the same connection from its own thread
(`sync_to_async()`):

- Each statement holds the connection while it runs, as an adorm call does, without adorm's connection options.
- While an adorm transaction is open, a Django statement outside the transaction's context waits until it ends, as an
  adorm operation outside a transaction does ([below](#transactions-in-a-testcase)); one inside it joins the
  transaction's savepoint and is rolled back with it.
- A Django `atomic()` block spans several statements, and adorm calls can run between them. Run such a block while no
  adorm operation of the test is running.

## Transactions in a `TestCase`

An `atomic()` block is a savepoint in the test's transaction. Its commit makes its writes visible to the rest of the
test, its rollback undoes them, and the end of the test undoes everything. adorm's `on_commit()` callbacks run after
its commit. Django's `on_commit()` callbacks (registered by a `save()` override or a signal receiver) stay with the
test's transaction, like those of Django's nested `atomic()` blocks, and `captureOnCommitCallbacks()` sees them:

```python
def test_welcome_mail(self):
    with self.captureOnCommitCallbacks(execute=True) as callbacks:
        async_to_sync(signup)("ann")      # creates the member in an adorm transaction; a receiver calls on_commit()
    assert len(callbacks) == 1
    assert len(mail.outbox) == 1
```

```python
async def test_transfer(self):
    with self.assertRaises(InsufficientFunds):
        async with adorm.atomic():
            await debit(account, 100)
            await credit(other, 100)
            raise InsufficientFunds
    assert (await Account.objects.get(pk=account.pk)).balance == account.balance     # rolled back
```

One connection cannot isolate transactions, so a transaction runs alone. While one is open, a transaction or an
operation outside a transaction that another flow starts waits until it ends, then runs. Flows that wait start in the
order they came; consecutive waiting operations outside a transaction run together. Two flows that race run one after
the other:

```python
async def signup(name):
    async with adorm.atomic():
        if not await Member.objects.filter(name=name).exists():
            await Member.objects.create(name=name)


async def test_two_signups(self):
    await asyncio.gather(signup("ann"), signup("ann"))      # the second transaction begins after the first commits
    assert await Member.objects.filter(name="ann").count() == 1
```

Work inside the open transaction's context nests in it and runs at once, including tasks created inside the block
and transactions of other sessions:

```python
async with adorm.atomic():                               # session ("default", "default")
    await Member.objects.create(name="Bob")
    audit = adorm.create_session(session_name="audit")
    async with audit.atomic():                           # nested in the open transaction
        await audit.bind(AuditEntry).create(action="created Bob")
    await asyncio.gather(notify(1), notify(2))           # tasks inherit the transaction's context
```

- Nested work belongs to the outer transaction's savepoint and rolls back with it, also the work of another session,
  which production commits on its own connection.
- A task created inside the block that outlives it is outside the transaction once it has ended: its operations of
  other sessions wait for an open transaction like any other flow, also one that was waiting for a slot when the block
  ended; those of the ended transaction's session raise `TransactionClosed`.
- While a transaction begun inside it is open, an operation of the outer transaction raises
  `TransactionOverlapError`: it would run inside the inner transaction's savepoint.
- A transaction that ends, or whose slot closes, while a transaction begun inside it is open (a task that outlives
  the block) rolls back both and raises `TransactionOverlapError`; the inner transaction raises it on its next
  operation.

### Waits that cannot end

A wait for an open transaction raises
[`DeadlockError`](/ref/exceptions#adorm-deadlockerror-message-none-held-sessions-session-none-timeout-none) when it
cannot end:

| The open transaction | Raised |
|---|---|
| awaits the waiting flow's task, directly, through another task or through `asyncio.gather()`, `asyncio.wait_for()`, `asyncio.shield()` or `asyncio.wait()` | at once |
| stays open longer than the acquisition timeout (the `acquire_timeout` [connection option](/topics/options) in effect) | at the timeout |
| waits for a Django statement that waits for it, or for a turn of another alias, or for a slot that the waiting flow holds | at the timeout |

```python
async with adorm.atomic():
    await Member.objects.create(name="Cid")
    task = asyncio.create_task(report(), context=contextvars.Context())   # not inside the transaction
    with self.assertRaises(adorm.DeadlockError):
        await task                                       # its first operation waits for this transaction
```

The wait counts as a wait for a slot: an enclosing [`adorm.timeout()`](/topics/options#adorm-timeout) ends it with
`OperationTimeout` in the phase `"waiting_for_slot"`, and cancelling the flow ends it without running anything.

A test that needs isolated concurrent transactions (two flows racing for a row, a lock that one flow waits for while
the other holds it) uses `TransactionTestCase`.

## Failures and cancellation

A failed operation leaves PostgreSQL's transaction failed, which on the shared connection would fail every flow. The
slot rolls the failed transaction back to its innermost savepoint at once. The adorm transaction refuses further
operations until it, or that savepoint, is rolled back, as in production.

- Cancelling a flow while its operation runs cancels the statement on the test's connection and rolls back to the
  operation's savepoint.
- Cancelling it while it waits for its turn ends the wait; nothing runs.

The other flows continue in both cases. A slot that aborts an abandoned transaction
([`commit_timeout`](/topics/pool#slot-lifecycle)) rolls back its savepoint and frees the connection for the next
transaction.

## Connection options and profile hooks

[Connection options](/topics/options) are per slot: a slot's options are set with `SET LOCAL` before each of its
operations, and the options another slot set return to those the connection starts with (the `role` of
`OPTIONS["assume_role"]`, [`Driver.connection_defaults()`](/ref/drivers#connection-defaults-profile)); Django code of
the test runs with these, also after the last slot has closed. They do not leak between flows or out of a
transaction. The options an `on_acquire` hook returns, such as a `role` or a custom option for row-level security, are
applied the same way, so a profile with such a hook runs under `TestCase` as in production. Each `SET LOCAL` runs in a
savepoint of its own: a value the database refuses (a role that does not exist) fails the acquisition or the request
that sets it, as on a connection of its own, and the test's transaction stays usable.

```python
with adorm.connection_options(statement_timeout=2):
    await Member.objects.count()          # runs with a 2 s limit
await Member.objects.count()              # runs without one, on whichever slot


def on_acquire(connection, profile, session):
    return {"app.user_id": str(current_user.get().pk)}     # SET LOCAL "app"."user_id" = '…' before each operation
```

A statement a profile hook runs on the test's connection raises `NotSupportedError`: its effect on the session would
reach every slot. These profiles cannot share the test's connection either:

- a profile with `params` that differ from the alias's `DATABASES` entry;
- a profile with a `connect` hook.

The first operation of such a profile raises `NotSupportedError`; test such profiles with `TransactionTestCase`.

## Inside a `TransactionTestCase`

The slots open connections of their own to the process's test database. Transactions are isolated from each other
and commit; the test case empties the tables afterwards.

```python
from django.test import TransactionTestCase


class RaceTests(TransactionTestCase):
    async def test_one_of_two_signups_wins(self):
        results = await asyncio.gather(signup("ann"), signup("ann"), return_exceptions=True)
        assert sum(isinstance(r, adorm.IntegrityError) for r in results) == 1
```

The test case's `flush` deletes the content type rows and Django's `post_migrate` creates them again with other ids.
Both drivers clear [`adorm.content_types`](/ref/models#adorm-contenttypes) on that signal, so a content type id read in
one test is not used in the next.

## The native PostgreSQL driver in a `TestCase`

Inside a `TestCase` the native driver's slots use the test's database session as the Django driver's slots use the
test's connection: everything in the sections above applies to both drivers, and slots of both drivers share one
session. Each slot has an asyncpg connection of its own, attached through a local proxy to the session of Django's
connection; the slots and Django ORM code take turns on that session, and the proxy passes each turn's messages
between the session and the client that holds it.

In Django's test environment, Django opens its connections of an alias through the proxy when a profile of that alias
uses the native driver ([registered profiles](/ref/settings#run-time-profiles), also those that name the driver by
import path). Nothing else changes for Django: its connection authenticates with the server as before and runs the
same statements. The proxy runs on a thread of its own and listens on a Unix socket in a private temporary
directory; each test process (each parallel worker) has its own.

The proxy cannot be used, and an operation inside a `TestCase` raises `NotSupportedError`, for:

- an alias whose `DATABASES` entry has `OPTIONS["pool"]` (psycopg's pool) or an `sslmode` that requires SSL;
- an alias whose profiles of the native driver are created after Django connected (a pool built from a profile that
  is not registered): [`share_test_sessions(alias)`](/ref/testing#adorm-testing-asyncpg-share-test-sessions-aliases)
  before the first test routes it.

What differs from a connection of its own:

| | In a `TestCase` |
|---|---|
| `atomic()` | a savepoint of the test's transaction (`adorm_tx_<n>`); nested blocks are savepoints inside it |
| an operation outside a transaction | runs in a savepoint of its own (`adorm_op_<n>`), so a failure leaves the test's transaction usable |
| a cached statement the database invalidated (`InvalidCachedStatementError` after DDL in the test, such as `ALTER TABLE`) | outside a transaction the operation runs once more with a new statement, as asyncpg does on its own; inside a transaction it fails and the transaction rolls back, as in production |
| a prepared statement another client of the session deallocated (`InvalidSQLStatementNameError` after `DEALLOCATE ALL`) | outside a transaction the operation runs once more with the connection's statement cache emptied; inside a transaction it fails and the transaction rolls back |
| connection options | `SET LOCAL` before each operation, as for the Django driver |
| a statement that fails inside a transaction | rolls back to the transaction's innermost savepoint at once; further operations of the transaction raise until it, or that savepoint, is rolled back |
| a cancelled statement | is cancelled in the database; its operation's savepoint, or its transaction, rolls back and the slot leaves the pool, as in production |
| `adorm.listen()`, SQL a profile hook runs | raise `NotSupportedError`, as for the Django driver |

The slots and Django's connection share one session, so session state one of them changes applies to all of them: a
`SET` without `LOCAL` or a `RESET` (until the test's transaction rolls back), `DEALLOCATE ALL` (every client's prepared
statements), temporary tables and session advisory locks. A setting for one slot is a connection option, applied with
`SET LOCAL` to its operations only.

## Concurrent transactions on a cloned database

`TransactionTestCase` empties every table after each test. A test class of
[`ClonedDatabaseTestCase`](/ref/testing#adorm-testing-clone-cloneddatabasetestcase) instead runs on a database created
from the test database as a template (`CREATE DATABASE … TEMPLATE`) and dropped after the class. Its transactions
commit and run concurrently, isolated as in production, with either driver: races, row locks and cancelling a
statement that waits for a lock. Creating and dropping a clone of a small database takes a few tenths of a second, so
the class suits the few tests that need real concurrency.

```python
from adorm.testing.clone import ClonedDatabaseTestCase


class TransferRaceTests(ClonedDatabaseTestCase):
    async def test_one_of_two_transfers_waits_for_the_row_lock(self):
        holding, release = asyncio.Event(), asyncio.Event()
        ...
```

- The tests of a class share its clone and see each other's committed data; tables are not emptied between them.
- The clone holds what the test database holds when the class starts: migrations and data a `TransactionTestCase`
  left behind, but not `setUpTestData()` (a `TestCase` hook); fixtures load before each test.
- PostgreSQL only. Every alias on the cloned database (test mirrors included) uses the clone within the class.

## Waiting until an operation is in the database

[`adorm.testing`](/ref/testing#waiting-for-the-database) waits until a flow's operation has reached the database, or
waits there for a lock another flow holds. A race or cancellation test uses it before it releases the lock, cancels
the flow or starts a competitor:

| Helper | Returns once |
|---|---|
| `wait_for_operation(task)` | an operation of `task` has been sent to the database: its slot handed it to the driver connection and it has its database session |
| `wait_for_lock(task)` | a request of `task` waits for a lock in the database: an operation, or a `commit` checking a deferred constraint; the result names the request and the sessions that hold the lock |
| `running_operations(task)` | at once: the operations of `task` running now |

- `task` is the task that awaits the operation, also inside a transaction. `session=` selects by session instead;
  without either, any operation counts.
- An operation awaited through `asyncio.gather()`, a `TaskGroup` or, on Python 3.11, `asyncio.wait_for()` runs in a
  child task and does not match the flow's task: select it with `session=`.
- Both waits raise `RuntimeError` when the task finishes first, so a flow that did not block fails the test at once,
  and `TimeoutError` after `timeout` seconds (default 10).

```python
from adorm.testing import wait_for_lock


class RaceTests(TransactionTestCase):
    async def test_a_rename_waits_for_the_row_lock_and_wins_afterwards(self):
        holding, release = asyncio.Event(), asyncio.Event()

        async def hold():
            async with adorm.atomic():
                await Tag.objects.select_for_update().get(pk=tag.pk)
                holding.set()
                await release.wait()

        holder = asyncio.create_task(hold())
        await holding.wait()
        rename = asyncio.create_task(update_tag(tag.pk, name="renamed"))
        wait = await wait_for_lock(rename)         # the rename's select_for_update() waits for the holder
        assert wait.blocking_pids                  # the holder's database session
        release.set()
        await holder
        assert (await rename).name == "renamed"

    async def test_cancelling_a_flow_that_waits_for_a_lock_rolls_it_back(self):
        ...
        rename = asyncio.create_task(update_tag(tag.pk, name="renamed"))
        await wait_for_lock(rename)
        rename.cancel()                             # cancels the waiting statement; the transaction rolls back
        with self.assertRaises(asyncio.CancelledError):
            await rename
```

`wait_for_lock()` reads the database sessions of the selected requests through the driver's monitor connection
([`Driver.open_monitor()`](/ref/drivers#async-open-monitor-profile)), opened for the wait and closed afterwards. The
Django and native PostgreSQL drivers read `pg_stat_activity`.

- In a `TestCase` the slots' statements share the test's connection; a statement there waits for a lock held by a
  connection the test opened itself.
- A statement waiting for the shared connection while another slot's statement holds it has not reached the database;
  neither helper reports it until it holds the connection.
- `wait_for_operation()` needs no database access and works on every driver.

## pytest

pytest-django sets up Django's test environment, so the same applies:

```python
import pytest


@pytest.mark.django_db                    # a TestCase: slots share the test's connection
async def test_rename(member):
    member.name = "Anna"
    await member.save()


@pytest.mark.django_db(transaction=True)  # a TransactionTestCase: connections of their own
async def test_race():
    ...
```

With pytest-asyncio the event loop runs on the test's thread; with Django's async test methods it runs on its own
thread while the test's thread waits. adorm finds the test's connection in both cases, also with the `direct` Django
driver ([`find_test_database()`](/ref/testing#adorm-testing-django-find-test-database-alias)).

## Parallel runs and pools across tests

`manage.py test --parallel` gives each worker its own clone of the test database; the worker's slots use it. Each
worker process runs its own proxy for the native driver (pytest-xdist workers too).

A pool belongs to its event loop. Django's async test methods and pytest-asyncio's default function-scoped loop give
each test a loop, and the default router's pools close with it. When a pool outlives its test (a session-scoped loop):

- a slot opened in a `TestCase` test reports itself unusable once that test has ended, and the next request opens a
  slot for the current test;
- a slot opened outside a `TestCase` (in a `TransactionTestCase`) stays usable in later tests of that kind and reports
  itself unusable while a `TestCase` test runs.
