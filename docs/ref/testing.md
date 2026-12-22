# Testing

`adorm.testing` holds helpers, defined in `adorm.testing.waits`, that wait until an operation has reached the
database or a request waits there for a lock. The test modes of the drivers let adorm run inside Django's `TestCase`
and `TransactionTestCase` without changes to the test classes:

| Module | Holds |
|---|---|
| `adorm.testing.shared` | [`SharedSession`](#adorm-testing-shared-sharedsession-test): the test's database session as the slots of every driver share it |
| `adorm.testing.django` | the test mode of the [Django driver](/topics/django-driver) and the lookup of the test's connection |
| `adorm.testing.asyncpg` | the test mode of the [native PostgreSQL driver](/topics/postgresql-driver) |
| `adorm.testing.pgproxy` | [`SessionProxy`](#adorm-testing-pgproxy-sessionproxy-server-host-server-port-none-batch-timeout-batch-timeout), the PostgreSQL protocol proxy the native driver's test mode attaches through |
| `adorm.testing.clone` | [`ClonedDatabaseTestCase`](#adorm-testing-clone-cloneddatabasetestcase): test classes on a clone of the test database |

The [testing topic](/topics/testing) shows them in use. `adorm.testing`, `adorm.testing.shared` and
`adorm.testing.pgproxy` import no ORM or database library; `adorm.testing.django` and `adorm.testing.clone` import
Django, `adorm.testing.asyncpg` Django and asyncpg.

```python
from adorm.testing import LockWait, running_operations, wait_for_lock, wait_for_operation
from adorm.testing.django import find_test_database, in_test_environment
```

## Waiting for the database

The helpers select operations by the task that sent them (`task`, the task that awaits the operation, also inside a
transaction) and by their session (`session`); without either, any operation of the running event loop counts. An
operation awaited through `asyncio.gather()`, a `TaskGroup` or, on Python 3.11, `asyncio.wait_for()` is sent by a
child task and matches only that task; `session` selects it. An operation runs from the moment its slot hands it to
the driver connection ([running requests](/ref/pool#running-requests)); `begin`, `commit` and savepoint calls do not
count, except in `wait_for_lock()`, which selects every request. On a connection that shares its database session
with others (the shared test connection of Django's `TestCase`), it has reached the database only once its call holds
that session
([`RunningRequest.in_session`](/ref/pool#adorm-executor-runningrequest)).

### `adorm.testing.running_operations(task=None, *, session=None)`

The [`RunningRequest`](/ref/pool#adorm-executor-runningrequest) of every selected operation whose driver connection call
runs now on a slot of the running event loop, in the order they started.

```python
assert running_operations(session=reports) == ()      # no report runs now
```

### `adorm.testing.wait_for_operation(task=None, *, session=None, timeout=10.0, interval=0.01)`

A coroutine: waits until a selected operation has been sent to the database (its driver connection call has started
and has its database session, `RunningRequest.reached_session`) and returns its `RunningRequest`; when one runs
already, the first such of `running_operations()`. A started operation that waits for a shared session is checked
every `interval` seconds; one that ends without it is not returned. An operation that starts and ends while the
helper waits is returned; `running` tells whether it runs. Raises `RuntimeError` when `task` finishes first (chained
to the task's exception when it raised one) and `TimeoutError` after `timeout` seconds. Works on every driver.

```python
task = asyncio.create_task(Member.objects.filter(pk=ann.pk).update(active=False))
running = await wait_for_operation(task)
running.operation          # Update(...)
task.cancel()              # cancelled once the update is in the database, not while it waits for a slot
```

### `adorm.testing.wait_for_lock(task=None, *, session=None, timeout=10.0, interval=0.01)`

A coroutine: waits until a selected request waits for a lock in the database
([`BackendActivity.waiting_for_lock`](/ref/drivers#adorm-drivers-backendactivity)) and returns the
[`LockWait`](#adorm-testing-lockwait). Every request of a slot counts, not only operations: a `commit` waits for the
locks a deferred constraint takes there, such as a Django foreign key's lock on the referenced row. `task` and
`session` select requests as they select operations. Each check reads the database sessions
([`backend_pid`](/ref/drivers#backend-pid)) of the selected requests that run then with their database session
(`RunningRequest.in_session`) through a
[`DatabaseMonitor`](/ref/drivers#adorm-drivers-databasemonitor) of their pool's driver, one per pool, opened on first
use and closed when the helper returns, raises or is cancelled. Checks repeat every `interval` seconds and whenever a
selected request starts. A wait is not reported when, during the read, its request ended or its connection
released or took its shared session again.

| Raises | When |
|---|---|
| `NotSupportedError` | the driver of a selected request does not report its connections' sessions (`backend_pid` is `None`) or cannot open a monitor ([`Driver.open_monitor()`](/ref/drivers#async-open-monitor-profile)) |
| `RuntimeError` | `task` finishes first, for example because it did not wait at all; chained to the task's exception when it raised one |
| `TimeoutError` | no selected request waited for a lock within `timeout` seconds |

The Django driver on PostgreSQL and the native PostgreSQL driver report sessions and monitor them on a connection of
their own (`pg_stat_activity`), also inside Django's `TestCase`, where the monitor's connection is not the test's. On
other databases the Django driver opens no monitor, and `wait_for_lock()` raises `NotSupportedError`.

```python
async with adorm.atomic():
    await Account.objects.select_for_update().get(pk=1)              # holds the row lock
    task = asyncio.create_task(transfer(1, 2, 100), context=contextvars.Context())
    wait = await wait_for_lock(task)
    wait.operation        # the transfer's select_for_update() read of account 1
    wait.blocking_pids    # (pid of this transaction's session,)
```

```python
task = asyncio.create_task(join(club_id, member_id))   # inserts a membership in an atomic() block
wait = await wait_for_lock(task)                        # the club row is locked by another transaction
wait.request.method   # "commit": the deferred foreign key checks the club at commit
wait.operation        # None
```

### `adorm.testing.LockWait`

A frozen dataclass: a request waiting for a lock.

| Member | Value |
|---|---|
| `running` | the request's [`RunningRequest`](/ref/pool#adorm-executor-runningrequest) |
| `activity` | its session's [`BackendActivity`](/ref/drivers#adorm-drivers-backendactivity) as the monitor read it |
| `request` | `running.request`: the [`Request`](/ref/pool#adorm-executor-request-method-args-request-id-options-none) that waits; `request.method` is `"execute"` for an operation, else the transaction call, such as `"commit"` |
| `operation` | `running.operation`: the operation of an `execute` request, `None` for the other methods |
| `blocking_pids` | `activity.blocking_pids`: the sessions holding the locks it waits for |

## Finding the test's connection

### `adorm.testing.django.in_test_environment()`

Whether Django's test environment is set up: `django.test.utils.setup_test_environment()` has run and
`teardown_test_environment()` has not. Django's test runner, its parallel workers and pytest-django set it up. Outside
it the drivers do not look for a test connection.

```python
assert in_test_environment()      # inside `manage.py test` or pytest with pytest-django
```

### `adorm.testing.django.open_testcase_atomics(wrapper)`

The atomic blocks that Django's `TestCase` entered on the connection wrapper `wrapper` (those marked
`_from_testcase`), outermost first: the class's block and the test's. Atomic blocks of the code under test are left out.

### `adorm.testing.django.TestDatabase`

A frozen dataclass: the test's connection wrapper of a Django alias and the `TestCase` atomic blocks open on it when it
was found.

| Attribute | Value |
|---|---|
| `alias` | the Django database alias |
| `wrapper` | Django's connection wrapper of the thread that runs the test |
| `atomics` | the `TestCase` atomic blocks open on `wrapper` ([`open_testcase_atomics()`](#adorm-testing-django-open-testcase-atomics-wrapper)), empty outside a `TestCase` |
| `in_test_case` | whether `atomics` is not empty: the slots share `wrapper` |

`current()` returns whether `wrapper`'s `TestCase` atomic blocks are those in `atomics` (none, for a wrapper found
outside a `TestCase`). It is false after the `TestCase` test that found it and, for one found outside a `TestCase`,
while a `TestCase` transaction is open. A connection opened in a Django test reports itself unusable (`is_usable()`)
while `current()` is false; a pool that outlives a `TestCase` test opens new connections in the next test.

### `adorm.testing.django.find_test_database(alias)`

A coroutine: the [`TestDatabase`](#adorm-testing-django-testdatabase) of `alias`; `None` outside Django's test
environment and for an alias without a `DATABASES` entry. The wrapper is that of the thread that runs the test:

- under Django's async test methods (asgiref's `async_to_sync()`) the thread that waits for the event loop, reached
  with `sync_to_async(thread_sensitive=True)`;
- otherwise (pytest-asyncio) the event loop's own thread, read as Django's thread-local wrapper.

The `TestDatabase` found is kept per event loop while it is [`current()`](#adorm-testing-django-testdatabase).

```python
test = await find_test_database("default")
if test is not None and test.in_test_case:
    ...   # inside a TestCase: the slots share test.wrapper
```

## The shared connection

### `adorm.testing.shared.SharedSession(test)`

The database session of a `TestCase` test as the slots of every driver share it, independent of the driver; `test`
is the [`TestDatabase`](#adorm-testing-django-testdatabase). [`SharedTestConnection`](#adorm-testing-django-sharedtestconnection-test)
extends it with the statements on Django's wrapper; the native driver's connections
([`SharedAsyncpgMixin`](#adorm-testing-asyncpg-sharedasyncpgmixin)) run theirs on their own asyncpg connections.

| Member | Does |
|---|---|
| `acquire(connection)`, `release(connection)`, `hold(connection)`, `cancel(connection, cancel)` | as described for `SharedTestConnection` below |
| `async acquire_async(connection)` | waits on the event loop until no other connection runs a call, then holds the session; cancelling the waiting task ends the wait |
| `holding(connection)` | an `async with` block between `acquire_async()` and `release()`; a block nested in one of the same connection does not wait |
| `waiting(connection)` | whether `connection` waits in `acquire_async()` |
| `option_changes(desired)`, `options_applied(desired, changes)` | the options to set with `SET LOCAL` so that the session runs with `desired` (and the others reset), and recording that they are set |
| `recover_later(savepoint)`, `take_recoveries()` | a savepoint a connection could not roll back (its call was cancelled, its connection broke) is left to the next call, which runs `ROLLBACK TO SAVEPOINT` and `RELEASE SAVEPOINT` for it, innermost first, before its own statements |
| `async unwind_async(connection, error)` | `unwind()` from an event loop; the transactions of the Django driver's connections are abandoned on a thread of their own |
| `innermost(connection)` | whether `connection`'s transaction is the innermost open one |

### `adorm.testing.shared.QUERY_CANCELED`

`"57014"`, also [`adorm.testing.django.QUERY_CANCELED`](#adorm-testing-django-query-canceled).

### `adorm.testing.django.SharedTestConnection(test)`

The test connection of a `TestCase` as the slots of every pool share it, one per test
([`shared_test_connection()`](#adorm-testing-django-shared-test-connection-test)); a
[`SharedSession`](#adorm-testing-shared-sharedsession-test) that runs its statements on Django's wrapper.

| Member | Does |
|---|---|
| `test`, `wrapper` | the [`TestDatabase`](#adorm-testing-django-testdatabase) and its wrapper |
| `owner` | the connection whose call holds the shared connection, `None` when free |
| `defaults` | the options a connection of the alias starts with ([`Driver.connection_defaults()`](/ref/drivers#connection-defaults-profile), such as the `role` of `OPTIONS["assume_role"]`) |
| `add_defaults(defaults)` | adds the connecting connection's `connection_defaults()` to `defaults`; until a `SET LOCAL` is sent they are the options known to be set |
| `transactions` | the connections with an open transaction, innermost last |
| `turns` | the [`TransactionTurns`](/ref/pool#adorm-executor-turns-transactionturns-name-advice) of the shared connection ([`shared_transaction_turns()`](#adorm-testing-django-shared-transaction-turns-alias)): the router has a transaction, or an operation outside a transaction, of a flow that is not inside the open transaction wait until it ends |
| `acquire(connection)` / `release(connection)` | wait until no other connection runs a call, then hold it (counted in the connection's `session_holds`); give it up. A call cancelled while it waits raises `OperationalError` with SQLSTATE [`QUERY_CANCELED`](#adorm-testing-django-query-canceled), which the connection's `is_cancellation()` accepts on every database, so the threaded bridge reports it as a cancellation |
| `hold(connection)` | a `with` block between `acquire()` and `release()` |
| `cancel(connection, cancel)` | cancels `connection`'s running call: `cancel()` (the driver's statement cancel) while it holds the shared connection, else it ends its wait. The owner does not change meanwhile; a cancel never reaches another connection's statement |
| `apply_options(desired)` | sets the connection options `desired` with `SET LOCAL` and resets the others set before (`SET LOCAL … TO DEFAULT`), in a savepoint of its own (`run_in_savepoint()`); only differences from what is known to be set are sent |
| `run_recoveries()` | runs the statements of `take_recoveries()` on the wrapper; Django code's statements and the Django driver's calls run it after they take the session |
| `run_in_savepoint(sql, *, keep=True)` | runs `sql` in the savepoint [`OPTIONS_SAVEPOINT`](#adorm-testing-django-options-savepoint) on the wrapper, on a cursor that Django does not log, so these statements stay out of the test's query log (`assertNumQueries()`, `CaptureQueriesContext`): a statement the database refuses rolls back only that savepoint and raises; without `keep` the savepoint is rolled back after a statement that succeeds too |
| `forget_options()` | treats the options as unknown, after a rollback to a savepoint may have undone a `SET LOCAL`; the next `apply_options()` sets every option it ever set |
| `unwind(connection, error)` | rolls back `connection`'s transaction and those opened after it; the later ones raise `error` on their next call |
| `watch_backend()` | adds a notice handler to the test's psycopg 3 connection, once per DB-API connection, that emits each notice as [`NOTICE`](/ref/events#adorm-events-notice) from the connection that holds the shared connection (`owner`); on SQLite instead a progress handler that stops the statements of the owner's cancelled call |
| `overlapped()` | whether a transaction is open that the caller's context is not inside (no `atomic()` block of it is active there) |
| `check_isolated(what)` | raises [`TransactionOverlapError`](/ref/exceptions#adorm-transactionoverlaperror) while a transaction is open that the caller's context is not inside (no `atomic()` block of it is active there) |
| `attach()` / `detach()` | count the connections that use the shared connection. The first `attach()` installs an execute wrapper, the wrapper's outermost, that stays until the test ends ([`end()`](#adorm-testing-django-sharedtestconnection-test)). It makes each statement that another thread runs through the wrapper (Django ORM code of the test or of the code under test) hold the shared connection, run with `defaults` as their connection options and pass `check_isolated()` first; the options are set right before the statement (`apply_options()`), so after the last `detach()` the test's next statement runs with `defaults`. A statement in a failed transaction (only a rollback runs there) runs without setting options; after it, and after any rollback, the options count as unknown (`forget_options()`). While `overlapped()`, the statement's thread first waits for a shared turn ([`TransactionTurns.take_blocking()`](/ref/pool#take-blocking-what-timeout-none)) and holds it until the statement ends; a statement that cannot wait (no event loop has taken a turn, or it runs on that loop's thread) raises `TransactionOverlapError` |
| `end()` | removes the execute wrapper of `attach()`; [`shared_test_connection()`](#adorm-testing-django-shared-test-connection-test) calls it when the next test gets its shared connection, and the execute wrapper removes itself at a statement after the test while no connection is attached |

### `adorm.testing.django.shared_test_connection(test)`

The [`SharedTestConnection`](#adorm-testing-django-sharedtestconnection-test) of `test.wrapper` for the current test:
the same object while the wrapper's `TestCase` atomic blocks are those of `test`, a new one for the next test.

### `adorm.testing.django.shared_transaction_turns(alias)`

A coroutine: the [`turns`](#adorm-testing-django-sharedtestconnection-test) of the shared connection of the Django
alias `alias` inside a `TestCase` ([`find_test_database()`](#adorm-testing-django-find-test-database-alias)); `None`
outside Django's test environment, outside a `TestCase` and for an alias without a `DATABASES` entry.
[`DjangoDriver.transaction_turns()`](/ref/drivers#async-transaction-turns-profile) returns it for the profile's
alias.

```python
turns = await shared_transaction_turns("default")
async with adorm.atomic():
    await Member.objects.create(name="ann")
    task = asyncio.create_task(other_flow(), context=contextvars.Context())
    while not turns.waiting:                 # other_flow() waits for this transaction
        await asyncio.sleep(0.01)
```

### `adorm.testing.django.SharedConnectionMixin`

Makes a [`DjangoConnection`](/ref/drivers#adorm-drivers-django-djangoconnection) class use the shared connection of a
`TestCase`; [`shared_connection_class()`](#adorm-testing-django-shared-connection-class-cls) puts it in front of the driver's
`connection_class`. Created with `(driver, profile, emit, shared)`.

| Call | Does |
|---|---|
| every call but `connect_sync()` | holds the shared connection ([`hold()`](#adorm-testing-django-sharedtestconnection-test)) while it runs; `execute_sync()` first applies the connection's options ([`apply_options()`](#adorm-testing-django-sharedtestconnection-test)), those an `on_acquire` hook returned included |
| `connect_sync()` | takes the test's wrapper: Django's `inc_thread_sharing()` and `connections[alias] = wrapper` on the slot's thread, starts with the driver's `connection_defaults()` as its session options, [`add_defaults()`](#adorm-testing-django-sharedtestconnection-test) them and [`attach()`](#adorm-testing-django-sharedtestconnection-test)es. A profile with a `connect` hook or `params` that differ from the wrapper's settings raises `NotSupportedError` |
| a profile hook | a statement the hook runs through the wrapper raises `NotSupportedError`: its effect on the session would reach every slot. A statement another thread runs meanwhile is not the hook's |
| `begin_sync()` | enters `transaction.atomic(using=alias)`, a savepoint of the test's transaction. Raises [`TransactionOverlapError`](/ref/exceptions#adorm-transactionoverlaperror) while a transaction of another connection is open that the caller's context is not inside; through the router it waits for that transaction first ([`turns`](#adorm-testing-django-sharedtestconnection-test)) |
| `execute_sync(operation)` | outside a transaction: raises `TransactionOverlapError` as `begin_sync()` does, else runs the operation in a savepoint of its own; when the database ended the test's transaction meanwhile (SQLite), raises `OperationalError` [`TESTCASE_TRANSACTION_ENDED`](#adorm-testing-django-testcase-transaction-ended). Inside a transaction: raises `TransactionOverlapError` while a transaction begun inside this one is open; a failure that leaves the transaction failed rolls back to its innermost savepoint at once; after Django marked it for rollback, further operations raise `TransactionManagementError` until a rollback |
| `savepoint_sync()`, `release_savepoint_sync()`, `rollback_to_savepoint_sync()` | as `DjangoConnection`; raise `TransactionOverlapError` while a transaction begun inside this one is open |
| `commit_sync()`, `rollback_sync()` | leave the savepoint. Django's `on_commit()` callbacks registered inside the transaction stay on the wrapper after the commit, as after Django's nested `atomic()`: they run only when the test runs them (`captureOnCommitCallbacks(execute=True)`). While a transaction begun inside this one is open, both transactions roll back and `TransactionOverlapError` is raised; the inner one raises it on its next call (its rollback then does nothing) |
| `set_options_sync(options, local)` | tries the options with `SET LOCAL` in a savepoint that is rolled back ([`run_in_savepoint()`](#adorm-testing-django-sharedtestconnection-test)), so a value the database refuses raises here, then records them: the connection's own and, with `local`, the transaction's (restored by a rollback to a savepoint, dropped at the end of the transaction) |
| `cancel_sync()` | [`SharedTestConnection.cancel()`](#adorm-testing-django-sharedtestconnection-test). On SQLite a running `INSERT`, `UPDATE`, `DELETE` or `REPLACE` is not interrupted, nor stopped by the progress handler: SQLite would roll back the test's whole transaction. It finishes, and the call's later statements but `ROLLBACK` and `RELEASE SAVEPOINT` are refused |
| `listen_sync(channel)` | raises `NotSupportedError` with [`NO_NOTIFICATIONS`](#adorm-testing-django-no-notifications): notifications arrive when a transaction commits, which the test's transaction never does; `DjangoDriver.check_listen()` refuses [`adorm.listen()`](/ref/events#adorm-listen-channels-session-none) inside a `TestCase` before a slot is taken |
| `close_sync()` | rolls back an open transaction while the test runs, together with the transactions begun inside it, which raise `TransactionOverlapError` on their next call; restores the thread's previous wrapper, calls `dec_thread_sharing()` and [`detach()`](#adorm-testing-django-sharedtestconnection-test)es; the test's connection stays open |
| `holds_session` | whether the running call holds the shared connection now (`SharedTestConnection.owner` is this connection) |
| `session_holds` | how many times the connection has taken the shared connection |

The connection that holds the shared connection emits the notices of its statements
([`watch_backend()`](#adorm-testing-django-sharedtestconnection-test)).

### `adorm.testing.django.NO_NOTIFICATIONS`

The message of the `NotSupportedError` raised for listening inside a `TestCase`: it names `TransactionTestCase`, whose
transactions commit.

### `adorm.testing.django.shared_connection_class(cls)`

`cls`, a `DjangoConnection` class, with [`SharedConnectionMixin`](#adorm-testing-django-sharedconnectionmixin) in front;
one class per `cls`. Anything else raises `TypeError`.

```python
class AuditedConnection(DjangoConnection):
    ...

shared_connection_class(AuditedConnection)    # what a TestCase's slots of a driver with that class use
```

### `adorm.testing.django.django_connection(driver, profile, emit)`

A coroutine: the new, unstarted connection [`DjangoDriver.open_connection()`](/ref/drivers#adorm-drivers-django-djangodriver)
starts: inside a `TestCase` of `shared_connection_class(driver.connection_class)`, sharing the test's connection; in
another Django test a `driver.connection_class` connection that becomes unusable once a `TestCase` transaction is open
on the test's connection; outside Django's test environment the driver's plain connection.

### `adorm.testing.django.TESTCASE_TRANSACTION_ENDED`

The message of the `OperationalError` an operation outside a transaction raises when the database ended the test's
transaction (SQLite after an interrupted write): the test and the following tests of its class cannot run queries.

### `adorm.testing.django.QUERY_CANCELED`

`"57014"`: the SQLSTATE of a call cancelled while it waited for the shared connection, the same as PostgreSQL's for a
cancelled statement.

### `adorm.testing.django.OPTIONS_SAVEPOINT`

`"adorm_options"`: the savepoint the `SET LOCAL` statements of the connection options run in on the shared
connection, with either driver.

## The native PostgreSQL driver

`adorm.testing.asyncpg` is the test mode of [`AsyncpgDriver`](/ref/drivers#adorm-drivers-asyncpg-asyncpgdriver).
Inside a `TestCase` its connections are asyncpg connections attached through the process's
[`SessionProxy`](#adorm-testing-pgproxy-sessionproxy-server-host-server-port-none-batch-timeout-batch-timeout)
to the session of the test's Django connection.

### `adorm.testing.asyncpg.route_test_connection(wrapper)`

Reconnects Django's connection wrapper `wrapper`, just connected, through the process's proxy
([`session_proxy()`](#adorm-testing-pgproxy-session-proxy-server-host-server-port)) in Django's test environment when
[`routes_alias()`](#adorm-testing-asyncpg-routes-alias-alias) its alias. Django's `connect()` runs again with `HOST`
and `PORT` of the proxy, in a copy of `wrapper.settings_dict` that the wrapper uses only while it connects, and the
direct connection is closed; the alias's `DATABASES` entry, which the wrappers of every thread share, and clones of it
(parallel workers, `_nodb_cursor()`) keep the server's address. Only a wrapper whose
`settings_dict` is the alias's `DATABASES` entry is routed, not one with settings of its own (the Django driver's slots
outside a `TestCase`, `_nodb_cursor()`) or with `get_new_connection()` replaced on the instance (a hook that opens
the connection would run twice). When the reconnect fails, a warning is logged and the wrapper keeps its direct
connection; the native driver's slots of a `TestCase` then raise `NotSupportedError` with
[`NOT_ROUTED`](#adorm-testing-asyncpg-not-routed). A connection with
`OPTIONS["pool"]`, an `sslmode` that requires SSL, of another backend than PostgreSQL or already through the proxy is
left as it is. `adorm.drivers.asyncpg.driver` connects it to Django's `connection_created` signal
(`dispatch_uid="adorm.drivers.asyncpg.route_test_connection"`).

### `adorm.testing.asyncpg.routes_alias(alias)`

Whether Django's connections of `alias` pass through the proxy: `share_test_sessions()` named it, or a registered
profile of that alias ([`adorm.settings.profiles`](/ref/settings#adorm-settings-profiles)) uses `AsyncpgDriver` (a
driver given by import path is imported; one that cannot be imported does not count).

### `adorm.testing.asyncpg.share_test_sessions(*aliases)`

Routes Django's connections of `aliases` through the proxy also without a registered profile of the native driver, as
for pools built from profiles directly. Takes effect for connections Django opens afterwards: call it before the
first test, as in a `conftest.py`.

```python
# conftest.py
from adorm.testing.asyncpg import share_test_sessions

share_test_sessions("default")
```

### `adorm.testing.asyncpg.shared_asyncpg_connection(driver, profile, emit, test)`

A coroutine: the connection `AsyncpgDriver.open_connection()` returns inside a `TestCase`, of
`shared_asyncpg_class(driver.connection_class)`, attached to the session of `test` (a
[`TestDatabase`](#adorm-testing-django-testdatabase)) through the proxy with the startup parameter
[`ATTACH_PARAMETER`](#adorm-testing-pgproxy-attach-parameter) and the `USER` and `NAME` of the profile's `DATABASES`
entry. Raises `NotSupportedError` for a profile with `params` that differ from the wrapper's settings or a `connect`
hook, and with [`NOT_ROUTED`](#adorm-testing-asyncpg-not-routed) when the test's connection did not open through the
proxy.

### `adorm.testing.asyncpg.NOT_ROUTED`

The message of that `NotSupportedError`, with the alias: it names `share_test_sessions()` and the `DATABASES` options
that keep a connection off the proxy.

### `adorm.testing.asyncpg.shared_asyncpg_class(cls)`

`cls`, an [`AsyncpgConnection`](/ref/drivers#adorm-drivers-asyncpg-asyncpgconnection) class, with
[`SharedAsyncpgMixin`](#adorm-testing-asyncpg-sharedasyncpgmixin) in front; one class per `cls`. Anything else raises
`TypeError`.

### `adorm.testing.asyncpg.SharedAsyncpgMixin`

Makes an `AsyncpgConnection` class use the session of a `TestCase`. Every call holds the session
([`holding()`](#adorm-testing-shared-sharedsession-test)) while it runs and first runs the recoveries other connections
left.

| Call | Does |
|---|---|
| `begin()` | `SAVEPOINT adorm_tx_<n>`, a savepoint of the test's transaction. Raises [`TransactionOverlapError`](/ref/exceptions#adorm-transactionoverlaperror) while a transaction of another connection is open that the caller's context is not inside; through the router it waits for that transaction first |
| `execute(operation)` | outside a transaction: raises `TransactionOverlapError` as `begin()` does, else runs the operation in `SAVEPOINT adorm_op_<n>`, rolled back when it fails; an operation whose cached statement the database invalidated (`InvalidCachedStatementError`) runs once more. Inside a transaction: raises `TransactionOverlapError` while a transaction begun inside this one is open; a statement that leaves the session's transaction failed rolls back to the transaction's innermost savepoint at once, and until a rollback the transaction's operations, savepoints and releases raise `InternalError` with SQLSTATE `25P02`. The connection options in effect are set with `SET LOCAL` first ([`option_changes()`](#adorm-testing-shared-sharedsession-test)) |
| `commit()`, `rollback()` | `RELEASE SAVEPOINT` or `ROLLBACK TO SAVEPOINT` and `RELEASE SAVEPOINT` of the transaction's savepoint; a commit of a failed or rollback-only transaction rolls back and raises `TransactionManagementError`. While a transaction begun inside this one is open, both roll back and `TransactionOverlapError` is raised |
| `savepoint(name)`, `release_savepoint(name)`, `rollback_to_savepoint(name)` | as `AsyncpgConnection`; raise `TransactionOverlapError` while a transaction begun inside this one is open |
| `set_options(options, local)` | tries the options with `SET LOCAL` in the savepoint `OPTIONS_SAVEPOINT`, rolled back, so a value the database refuses raises here, then records them |
| `cancel()`, cancelling the awaiting task | cancels the running statement in the database (the proxy passes the cancel request of the connection that holds the session) or ends the wait for the session; the operation's savepoint, or the transaction, rolls back and the connection becomes unusable |
| `listen()` | raises `NotSupportedError` with [`NO_NOTIFICATIONS`](#adorm-testing-django-no-notifications) |
| `call_hook(hook, ...)` | a statement the hook runs on `conn` raises `NotSupportedError`: its effect on the session would reach every slot |
| `close()` | rolls back an open transaction while the test runs, with those begun inside it, which raise `TransactionOverlapError` on their next call; closes the asyncpg connection, the session stays open |
| `in_transaction()` | as in production: true inside the connection's own transaction and inside the atomic block of a write (`update_or_create()`, a write of several statements), which outside a transaction is a savepoint in the operation's savepoint; the test's transaction does not count |
| `holds_session`, `session_holds` | as on [`SharedConnectionMixin`](#adorm-testing-django-sharedconnectionmixin) |

## The test proxy

`adorm.testing.pgproxy` is a PostgreSQL protocol (version 3) proxy on which several client connections share one
server session.

### `adorm.testing.pgproxy.SessionProxy(server_host="", server_port=None, *, batch_timeout=BATCH_TIMEOUT)`

A proxy to the PostgreSQL server at `server_host` (a host name, an IP address or the directory of the server's Unix
socket; empty for the local socket in `/run/postgresql`, `/var/run/postgresql` or `/tmp`) and `server_port`
(default `5432`). `start()` starts its thread and returns once it listens on a Unix socket in a new private temporary
directory, `host`, with port `port` (`5432`); `close()` stops it, ends every session and removes the directory. The
directory's name carries the process id (`adorm-pgproxy-pid<pid>-…`); `start()` first removes the current user's
directories of processes that no longer exist, left by a process that ended without `close()` (`SIGKILL`,
`os._exit()`), and the current user's `adorm-pgproxy-*` directories without a process id that are older than 60
seconds and whose socket refuses connections.
`has_session(pid)` tells whether a session of the server process `pid` is open on it. `batch_timeout` (seconds,
`None` for no limit) bounds a wait for a turn held by an open batch ([`TurnHeldError`](#adorm-testing-pgproxy-turnhelderror)).

| Client | Gets |
|---|---|
| without `ATTACH_PARAMETER` (the owner) | a server connection of its own; its startup and authentication pass through unchanged, and the session ends when it disconnects |
| with `ATTACH_PARAMETER=<pid>` | the session of that server process without authenticating: the session's current `ParameterStatus` values, a `BackendKeyData` with the real process id and a secret key of its own, the session's transaction status. An unknown process id is refused with SQLSTATE `08004` |

- The clients take turns. A turn starts with a client's first message and ends with the `ReadyForQuery` that answers
  its last `Sync`, `Query` or `FunctionCall`; `Parse`, `Bind`, `Describe`, `Execute` and `Close` sent without a `Sync`
  (asyncpg's `Parse` and `Describe` while it prepares a statement) keep the turn until the `Sync` follows. A
  `Flush` takes no turn: outside the client's turn it is passed on at once, as psycopg's pipeline mode sends one after
  its `Sync`.
- Within a turn every server message goes to the client that holds it, `COPY` in both directions included.
  `ParameterStatus` also goes to every other client; `NoticeResponse` and `NotificationResponse` outside a turn go to
  every client.
- A `CancelRequest` with a client's key cancels the running statement only while that client holds the turn.
- A client that disconnects during its turn has the turn closed: a running statement is cancelled (also one an
  `Execute` without a `Sync` started), a `COPY FROM STDIN` fails, an open batch ends with a `Sync`; the replies are
  discarded. A `Terminate` of an attached client ends
  only its connection.
- SSL and GSSAPI encryption requests are refused (`N`); the socket is local.

### `adorm.testing.pgproxy.BATCH_TIMEOUT`

`30.0`: the seconds a client waits for a turn whose holder keeps an open batch (`Parse`, `Bind`, `Describe`,
`Execute` or `Close` sent without a `Sync`) with no message in either direction, while no `ReadyForQuery` is owed and
every `Execute` of the batch has completed (`CommandComplete`, `EmptyQueryResponse`, `PortalSuspended` or
`ErrorResponse`). A statement that runs, also one an `Execute` with a `Flush` and no `Sync` started (psycopg's
pipeline mode), does not count. Such a batch is left by a client call that failed or was cancelled between its
messages, as asyncpg after an argument it cannot encode, and would otherwise keep every other client waiting.

### `adorm.testing.pgproxy.TurnHeldError`

Raised in the proxy for a client whose wait passed `batch_timeout`: the proxy logs it (logger
`adorm.testing.pgproxy`), sends the waiting client a `FATAL` error with SQLSTATE `55P03` whose message names the client
that holds the turn (owner or attached, with its `application_name`) and the backend, and ends the waiting client's
connection. The holder keeps its turn.

### `adorm.testing.pgproxy.ATTACH_PARAMETER`

`"adorm.attach"`: the startup parameter of a client that attaches to an open session, the session's server process
id. The proxy removes it; the server never sees it.

### `adorm.testing.pgproxy.session_proxy(server_host, server_port)`

The running `SessionProxy` of this process to that server, started on the first call; one per server and process. A
process forked from one with proxies (a parallel test worker) starts its own. The proxies close when the process
exits.

### `adorm.testing.pgproxy.proxy_at(host)`

The running `SessionProxy` of this process whose socket directory is `host`, else `None`.

## Cloned test databases

### `adorm.testing.clone.ClonedDatabaseTestCase`

A Django `TransactionTestCase` whose class runs on clones of the test databases of its `databases`
([`cloned_databases()`](#adorm-testing-clone-cloned-databases-aliases)): transactions commit and run concurrently,
isolated as in production, and the tables are not emptied after each test, so the tests of a class see each other's
data. Fixtures load before each test. PostgreSQL only.

### `adorm.testing.clone.cloned_databases(aliases)`

A context manager: runs the block on clones of the test databases of `aliases` and yields `{alias: clone name}`. Each
clone is created with `CREATE DATABASE <test database>_clone_<random> TEMPLATE <test database>` after Django's
connections of the running thread to the template are closed, and every alias on that database (test mirrors included)
names the clone in its `NAME` inside the block. PostgreSQL refuses a template another session is connected to; such a
session (a connection of another thread closing) is waited for up to 5 s, then the `OperationalError` is raised.
Afterwards the connections of the running thread to the clones are closed, the names restored and the clones dropped
(`DROP DATABASE … WITH (FORCE)`; when the role may not end a session there, such as a monitoring agent's, the drop
without `FORCE` is retried for up to 5 s). Another backend raises `NotImplementedError`.

```python
with cloned_databases(["default"]) as clones:
    ...   # connections["default"] and new adorm slots use clones["default"]
```
