# Schema per tenant

This guide runs each tenant's queries in that tenant's PostgreSQL schema, as
[django-tenants](https://django-tenants.readthedocs.io/) lays out the database: a schema per tenant with the
tenant's tables and `public` with the shared ones. [`SchemaTenancy`](/ref/tenancy) names a tenant's
[session](/topics/sessions) after its schema, sets the `search_path` [connection option](/topics/options) of the
session's slots and refuses operations on tenant tables without a tenant. The [Django driver](/topics/django-driver) on
PostgreSQL and the [native PostgreSQL driver](/topics/postgresql-driver) support it.

## Setting up

The tenant models are the apps in django-tenants' `TENANT_APPS` that are not in `SHARED_APPS`. A function of the
model label reads them once the app registry is ready:

```python
import functools

from django.apps import apps
from django.conf import settings

from adorm.tenancy import SchemaTenancy


@functools.cache
def tenant_apps():
    shared = set(settings.SHARED_APPS)
    return frozenset(
        config.label
        for config in apps.get_app_configs()
        if config.name in settings.TENANT_APPS and config.name not in shared
    )


tenancy = SchemaTenancy(
    profile="default",
    session_prefix="tenant:",
    tenant_models=lambda label: label.partition(".")[0] in tenant_apps(),
)
```

A fixed list of model and app labels works too: `SchemaTenancy(tenant_models=["clubs", "billing.Invoice"])`.

The profile takes the tenancy's hooks:

```python
adorm.configure(
    profiles={
        "default": {
            "driver": "adorm.drivers.asyncpg.AsyncpgDriver",
            "on_acquire": tenancy.on_acquire,
            "check_operation": tenancy.check_operation,
        },
    },
)
```

In Django's `ADORM` setting the hooks are dotted paths of module-level names (`on_acquire = tenancy.on_acquire` in
`myapp/tenants.py`, then `"on_acquire": "myapp.tenants.on_acquire"`).

## Tenant sessions

`tenancy.session(schema)` is the session `("default", "tenant:" + schema)`. Its slots run with the search path
`schema, public`; every other session keeps the profile's search path. Sessions of different tenants share the
profile's pool, and a slot that served one tenant serves the next with that tenant's path.

```python
await tenancy.session(tenant.schema_name).bind(Member).count()

with tenancy.use(tenant.schema_name):
    await Member.objects.count()
    async with adorm.atomic():
        await Member.objects.filter(level="beginner").update(level="master")
```

`tenancy.use()` makes the tenant's session the current session for the block, e.g. per request in a middleware.
`tenancy.current_schema()` returns the tenant schema of the current session, `None` without one. A transaction belongs
to its session: `use()` inside an `atomic()` block of another session raises `TenancyError`, because the operations
of the block would leave the transaction.

## Several tenants in one transaction

`use_in_transaction()` keeps the current session and its transaction and switches that session's search path with
`SET LOCAL`; other sessions keep theirs, and `use()` of the same session inside the block switches back to its own
schema. `check_operation` allows tenant models in the block. Writes in several tenant schemas so commit or roll back together:

```python
async with adorm.atomic():
    for schema in (source.schema_name, target.schema_name):
        with tenancy.use_in_transaction(schema):
            await Member.objects.filter(email=email).update(email=new_email)
```

Outside an active transaction it raises `TenancyError`.

## Every tenant

`for_each()` runs a coroutine function per tenant schema, each in a task of its own under `use()`, at most
`concurrency` at a time, and returns the results by schema:

```python
counts = await tenancy.for_each(schemas, lambda schema: Member.objects.count(), concurrency=4)
```

A failing tenant does not stop the others. Once all have run, `for_each()` raises an `ExceptionGroup` with a
`TenantError` per failed schema (`schema`, `error`); the results of the others are lost with it. An exception class
in `abort_on` (e.g. Celery's `SoftTimeLimitExceeded`) and cancellation stop every tenant and propagate.

## Refusing tenant tables without a tenant

Without a tenant the search path is the profile's, and a query of a tenant model reads `public`, which has no such
table or a stale one. `tenancy.check_operation` refuses those operations before they reach the database and raises
`TenancyError`. [`operation.unqualified_models`](/ref/operations#unqualified-models) names the tables an operation
reads or writes through the search path, cascades of a delete included; `None` means adorm cannot know them, and the
hook refuses those too. Shared models run in any session. Tables the operation qualifies with a schema of its own
([reading across tenants](#reading-across-tenants)) are not in it.

```python
await Tag.objects.count()              # a shared model
await Member.objects.count()           # TenancyError: needs a tenant
```

The awaited call raises `TenancyError` itself; inside an `atomic()` block the block stays usable. Entering `atomic()`,
savepoints, commit, rollback, `listen()` and the pool's start-up schema check are not operations the hook sees.

## Content types

When `django.contrib.contenttypes` is in each tenant's schema (django-tenants' `TENANT_APPS`, needed when
`django.contrib.auth` is there), the content type ids differ between tenants. The profile's
`content_types_key=tenancy.content_types_key` gives each tenant schema a
[content type cache](/ref/models#adorm-contenttypes) of its own. With `django.contrib.contenttypes` in `public` only,
every tenant reads the same ids and the profile needs no key.

## Reading across tenants

A shared model can read the rows a tenant model holds for it in every tenant's schema: a person's enrolments in each
organisation they belong to. The organisations of a person come from shared tables (`PersonOrganisation`, with the
organisation's `schema_name`); the enrolments live in one table per organisation's schema. The relation is declared on
the shared Django model with [`TenantRelation`](/ref/tenant-relations#adorm-contrib-django-tenantrelation-to-field-schema-tenant-models-none-session-none),
which adds no column and no migration:

```python
from django.db import models

from adorm.contrib.django import TenantRelation


class Person(models.Model):
    name = models.CharField(max_length=100)
    enrolments = TenantRelation(
        "tenancy.Enrolment",
        field="person",
        schema="organisations__organisation__schema_name",
        tenant_models=["tenancy.Team", "tenancy.Enrolment"],
    )
```

`field` is the enrolment's foreign key to the person, `schema` the path from a person to the schema names of their
organisations, and `tenant_models` the models whose tables each tenant schema holds (an app label stands for all its
models). `adorm generate` emits the relation on the generated model, and `adorm generate --check` keeps it current:

```text
class Person(Model):
    ...
    enrolments = TenantRelation(
        "tenancy.Enrolment",
        column="person_id",
        schema="organisations__organisation__schema_name",
        models=("tenancy.Enrolment", "tenancy.Team"),
    )
```

On an instance the relation reads the rows of every schema the person belongs to, as one statement; filters, the
ordering, the slice, counts and aggregates apply to all of them together:

```python
person = await Person.objects.get(name="Ana")
recent = [enrolment async for enrolment in person.enrolments.filter(role="coach").order_by("-joined")[:10]]
enrolments = await person.enrolments.count()
fees = await person.enrolments.aggregate(Sum("fee"), coaches=Count("id", filter=Q(role="coach")))
teams = [name async for name in person.enrolments.order_by("team__name").values_list("team__name", flat=True)]
people = [await enrolment.person async for enrolment in person.enrolments.select_related("person")]
```

A join to a tenant model (`team`) reads the same schema's table; a join to a shared model (`person`) reads `public`.
Each enrolment remembers its schema: `save()`, `delete()`, `refresh_from_db()` and `await enrolment.team` work in that
schema's tables on any session, and enrolments with the same primary key in two schemas are different instances.
Writes through the relation itself (`create()`, `update()`, `delete()`) raise `NotSupportedError`.

```python
enrolment = await person.enrolments.order_by("joined").first()
enrolment.fee = 0
await enrolment.save()                 # an UPDATE of the enrolment's schema's table
team = await enrolment.team            # the team in the same schema
```

A read runs two operations: a `Select` of the person's schema names from the shared tables, then the union of the
schemas' rows (`SELECT ... FROM "org_a"."tenancy_enrolment" ... UNION ALL SELECT ... FROM "org_b"."tenancy_enrolment"
...`). A person without organisations runs the first one only. Both go through `check_operation`: the first reads
shared tables, and the second names the schema of every tenant table it reads, in
[`operation.schemas`](/ref/operations#schemas), so its `unqualified_models` hold only the shared models it joins.
`tenancy.check_operation` lets both run without a tenant and still refuses `Enrolment.objects.count()` and the save of
an enrolment read without a schema. A hook that allows only some schemas compares `operation.schemas` with them.

The declaration's argument `session="myapp.tenants.session_for_schema"` names a function that gives each enrolment
its [tenant's session](#tenant-sessions), for the operations that run through the search path afterwards:

```python
def session_for_schema(schema, executor):
    return tenancy.session(schema)
```

Limits:

- One statement reads every schema: its parameters repeat in each branch (asyncpg sends at most 32767 per statement,
  more raises `NotSupportedError`), and the native PostgreSQL driver caches one prepared statement per combination of
  schemas.
- A schema in the listing that does not exist raises the database's error (`ProgrammingError`); no schema is skipped.
- Shared tables are read through the search path, so a tenant's own table of the same name, found first on its search
  path, is read instead.
- The listing and the union are two statements: outside a transaction they can see different states of the shared
  tables. Inside `atomic()` they share the transaction.
- Raw SQL (signal receivers' `cursor.execute()`) is not qualified.
- On SQLite the tenants are databases attached to every connection (`ATTACH DATABASE ... AS org_a` in a
  `connection_created` receiver; at most 10 by default, 125 at most)
  and a compound statement has at most 500 parts; foreign keys cannot cross databases.

## What the application ensures

adorm sets the search path on its own slots only:

- Django's connections are not adorm's. The django-tenants database backend sets `search_path` from the connection's
  tenant before every cursor, so on the Django driver it overrides the option. A profile of the Django driver uses a
  `DATABASES` alias whose `ENGINE` is `django.db.backends.postgresql` (the same database), or the application keeps
  the backend from setting it.
- A tenant session runs with its own search path only: `check_operation` refuses its operations when a
  `connection_options(search_path=...)` block or the session's options set another one, except inside `use()`, which
  sets the tenant's path over them.
- PostgreSQL skips a schema of the search path that does not exist: the session of a schema that does not exist reads
  the tables of the shared schemas.
- A transaction runs with its session's search path, or a `use_in_transaction()` block's. Code that needs another
  schema at the same time outside the transaction uses the tenant's session, which takes a slot of its own.
- asyncpg caches prepared statements per connection, and PostgreSQL plans a cached statement again when the search
  path changes. When tenants' tables differ (a migration applied to some tenants only), a cached statement whose
  result columns change raises asyncpg's `InvalidCachedStatementError`. The profile's `connect` hook can open
  connections with `statement_cache_size=0`.
