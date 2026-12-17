"""`adorm.tenancy.SchemaTenancy` on the PostgreSQL drivers: a slot takes the search path of each session it serves,
`use_in_transaction()` writes several tenant schemas in one transaction, and `for_each()` runs the other tenants when
one fails. The guide's paths are in `tests.conformance.test_recipe_schema_per_tenant`."""

from __future__ import annotations

import pytest

import adorm

from adorm.tenancy import SchemaTenancy, TenantError
from tests.clubmodels.clubs import Member
from tests.conformance.test_recipe_schema_per_tenant import first_names, tenant_schemas  # noqa: F401 - fixtures

pytestmark = pytest.mark.django_db(transaction=True)


class RollbackError(Exception):
    pass


@pytest.fixture
def tenancy():
    return SchemaTenancy(session_prefix="org:")


def route(make_router, tenancy, **pool):
    hooks = {"on_acquire": tenancy.on_acquire, "check_operation": tenancy.check_operation}
    return make_router(profile=hooks, acquire_timeout=5, **pool).pools[0]


async def test_one_slot_serves_tenants_and_other_sessions_each_with_its_search_path(
    tenancy,
    tenant_schemas,  # noqa: F811 - the imported fixture
    make_router,
):
    route(make_router, tenancy, max_connections=1)
    public = await first_names(Member.objects)
    assert public
    assert public not in tenant_schemas.values()
    for _ in range(2):
        for schema, names in tenant_schemas.items():
            assert await first_names(tenancy.session(schema).bind(Member)) == names
        assert await first_names(Member.objects) == public


async def test_use_in_transaction_writes_several_schemas_in_one_transaction(
    tenancy,
    tenant_schemas,  # noqa: F811 - the imported fixture
    make_router,
):
    route(make_router, tenancy, max_connections=2)
    public = await first_names(Member.objects)

    async def rename_and_roll_back():
        async with adorm.atomic():
            for schema in tenant_schemas:
                with tenancy.use_in_transaction(schema):
                    await Member.objects.update(first_name="Renamed")
                    assert set(await first_names(Member.objects)) == {"Renamed"}
                    assert await first_names(tenancy.session("tenant_a").bind(Member)) == ["Ana"]
            assert await first_names(Member.objects) == public
            raise RollbackError

    with pytest.raises(RollbackError):
        await rename_and_roll_back()
    for schema, names in tenant_schemas.items():
        assert await first_names(tenancy.session(schema).bind(Member)) == names
    async with adorm.atomic():
        with tenancy.use_in_transaction("tenant_b"):
            await Member.objects.filter(first_name="Bor").update(first_name="Borut")
    assert await first_names(tenancy.session("tenant_b").bind(Member)) == ["Borut", "Cene"]


async def test_for_each_runs_the_other_tenants_when_one_fails(
    tenant_schemas,  # noqa: F811 - the imported fixture
    make_router,
):
    tenancy = SchemaTenancy(session_prefix="org:", shared_schemas=())
    route(make_router, tenancy, max_connections=2)
    counted = {}

    async def count(schema):
        counted[schema] = await Member.objects.count()
        return counted[schema]

    assert await tenancy.for_each(tenant_schemas, count, concurrency=2) == {"tenant_a": 1, "tenant_b": 2}
    counted.clear()
    with pytest.raises(ExceptionGroup) as raised:
        await tenancy.for_each(["tenant_a", "no_such_tenant", "tenant_b"], count, concurrency=1)
    assert counted == {"tenant_a": 1, "tenant_b": 2}
    (error,) = raised.value.exceptions
    assert isinstance(error, TenantError)
    assert error.schema == "no_such_tenant"
    assert isinstance(error.error, adorm.ProgrammingError)
