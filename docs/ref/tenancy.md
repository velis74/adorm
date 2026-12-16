# Schema tenancy

Tenant schemas on a connection profile, importable from `adorm.tenancy`. The
[schema-per-tenant how-to](/howto/schema-per-tenant) shows them in an application.

```python
from adorm.tenancy import SchemaTenancy, TenancyError, TenantError
```

## Tenant schemas

### `adorm.tenancy.SchemaTenancy(*, profile="default", session_prefix="tenant:", tenant_models=(), shared_schemas=("public",))`

Tenant schemas on the connection profile `profile`. The session of the tenant schema `s` is
`(profile, session_prefix + s)`; its slots run with the search path `s` followed by `shared_schemas`. Other sessions
keep the profile's search path.

`tenant_models` names the models whose tables each tenant schema holds:

- an iterable of model labels (`"app_label.Model"`, its automatic many-to-many through tables `app_label.Model_field`
  included) and app labels (all models of the app), compared case-insensitively;
- or a function `tenant_models(label) -> bool`, called with every label an operation reads or writes through the search
  path, through tables included.

Models it does not name are shared. An empty `profile` or `session_prefix`, or a shared schema that is not a schema
name ([`TenantSchema`](./query#adorm-tenantschema-schema-models)), raises `ValueError`; a string for `tenant_models` or
`shared_schemas` raises `TypeError`.

| Member | Meaning |
|---|---|
| `profile` | the connection profile name |
| `session_prefix` | the prefix of a tenant session's name |
| `shared_schemas` | the schemas after the tenant schema in the search path, a tuple |

#### `session(schema)`

The session `(profile, session_prefix + schema)`. A `schema` that is not a schema name raises `ValueError`.

#### `session_schema(session)`

The tenant schema of `session`, `None` for a session that is not a tenant's (another profile, a name without the
prefix).

#### `current_schema(session=None)`

The tenant schema the operations of `session` (default: the [current session](./sessions#adorm-current-session)) read
through the search path: that of an enclosing `use_in_transaction()` block for the session, else
`session_schema(session)`; `None` without one.

#### `use(schema)`

A synchronous `with` block in which the session of `schema` is the current session
([`Session.activate()`](./sessions#activate)); `as` binds the session. The session's operations in the block run with
the search path `schema` followed by `shared_schemas`
([`session_connection_options()`](./options#adorm-executor-options-session-connection-options-session-options)), also
inside a `connection_options()` block that sets `search_path` and inside a `use_in_transaction()` block of the same
session, whose transaction they then continue in `schema`. When the current session is another session with an active
transaction, it raises `TenancyError`: the operations of the block would run outside that transaction.

```python
with tenancy.use("org_a"):
    await Member.objects.count()
```

#### `use_in_transaction(schema)`

A synchronous `with` block in which the current session's operations run in `schema` inside its active transaction:
the session stays the current session, its search path is `schema` followed by `shared_schemas` (a block of
[`session_connection_options()`](./options#adorm-executor-options-session-connection-options-session-options) for the
session, sent as `SET LOCAL`; other sessions' operations in the block keep their search paths), and `check_operation`
allows tenant models. Blocks of several schemas run in one transaction. Without an active transaction of the current
session it raises `TenancyError`; a `schema` that is not a schema name raises `ValueError`.

```python
async with adorm.atomic():
    with tenancy.use_in_transaction("org_a"):
        await Member.objects.filter(pk=1).update(level="master")
    with tenancy.use_in_transaction("org_b"):
        await Member.objects.filter(pk=7).delete()
```

#### `on_acquire(connection, profile, session)`

The profile's `on_acquire` hook ([Settings](./settings)): `{"search_path": (schema, *shared_schemas)}` for a tenant's
session, `None` for another session.

#### `check_operation(operation, session)`

The profile's `check_operation` hook. When `current_schema(session)` is `None`, it raises `TenancyError` for an
operation whose [`unqualified_models`](./operations#unqualified-models) hold a tenant model, or are `None`. Operations
on shared models and tables qualified with a schema (`TenantSchema`) run. With a tenant schema it raises `TenancyError`
when the session's options or a block set a `search_path` for the session
([`option_overrides()`](./options#adorm-executor-options-option-overrides-session)) other than that schema followed by
`shared_schemas`, e.g. a tenant session's operation outside `use()` in an application's
`connection_options(search_path=...)` block.

#### `content_types_key(profile, session)`

The profile's `content_types_key` hook: `current_schema(session)`, so each tenant schema has a
[content type cache](./models#adorm-contenttypes) of its own.

#### `for_each(schemas, fn, *, concurrency=4, abort_on=())`

A coroutine: awaits `fn(schema)` for every schema of `schemas` (a duplicate once), each in a task of its own inside
`use(schema)`, at most `concurrency` at a time, and returns `{schema: result}` in the order of `schemas`.

An `Exception` that `fn` raises for one schema does not stop the others. Once every schema has run, `for_each()` raises
an `ExceptionGroup` holding a `TenantError` for each failed schema, in the order of `schemas`. An exception of a class
in `abort_on`, or a `BaseException` that is not an `Exception` (cancellation), cancels the schemas still running or
waiting and propagates.

Before any `fn` runs it raises `TenancyError` when the current session has an active transaction, `ValueError` for a
`concurrency` below 1 or a schema that is not a schema name, and `TypeError` for a string `schemas`.

```python
try:
    counts = await tenancy.for_each(["org_a", "org_b"], lambda schema: Member.objects.count())
except* TenantError as group:
    for error in group.exceptions:
        logger.error("tenant %s failed", error.schema, exc_info=error.error)
```

## Errors

### `adorm.tenancy.TenancyError`

A subclass of [`ProgrammingError`](./exceptions): an operation on a tenant table without a tenant schema, or a change
of tenant that the active transaction forbids.

### `adorm.tenancy.TenantError(schema, error)`

The exception `error` that `fn` raised for the tenant schema `schema` in `for_each()`, also its `__cause__`. Attributes
`schema` and `error`.
