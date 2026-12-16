"""`adorm.tenancy.SchemaTenancy` without a database: tenant sessions, the current tenant schema, the refusals of a
tenant change in a transaction, the profile hooks and `for_each()`. The search path on real slots is in
`tests.conformance.test_tenancy`."""

import asyncio

from types import SimpleNamespace

import pytest

import adorm

from adorm.executor import bind_transaction
from adorm.executor.options import option_overrides
from adorm.tenancy import SchemaTenancy, TenancyError, TenantError


class FakeTransaction:
    async def execute(self, operation):
        raise AssertionError(f"unexpected {operation}")


def operation(*labels, kind="select"):
    return SimpleNamespace(kind=kind, unqualified_models=None if labels == (None,) else frozenset(labels))


@pytest.fixture
def tenancy():
    return SchemaTenancy(tenant_models=["clubs", "billing.Invoice"])


def test_a_tenant_session_is_named_after_its_schema(tenancy):
    session = tenancy.session("org_a")
    assert session.key == ("default", "tenant:org_a")
    assert tenancy.session_schema(session) == "org_a"
    assert tenancy.session_schema(adorm.create_session()) is None
    assert tenancy.session_schema(adorm.create_session("reports", "tenant:org_a")) is None
    for bad in ("", 'org"a', None):
        with pytest.raises(ValueError, match="schema name"):
            tenancy.session(bad)


def test_the_constructor_refuses_empty_names_and_strings():
    with pytest.raises(ValueError, match="session_prefix"):
        SchemaTenancy(session_prefix="")
    with pytest.raises(ValueError, match="profile"):
        SchemaTenancy(profile="")
    with pytest.raises(TypeError, match="tenant_models"):
        SchemaTenancy(tenant_models="clubs")
    with pytest.raises(TypeError, match="shared_schemas"):
        SchemaTenancy(shared_schemas="public")
    with pytest.raises(ValueError, match="schema name"):
        SchemaTenancy(shared_schemas=['pub"lic'])


def test_on_acquire_gives_a_tenant_session_its_search_path():
    tenancy = SchemaTenancy(shared_schemas=("shared", "public"))
    assert tenancy.on_acquire(None, None, tenancy.session("org_a")) == {"search_path": ("org_a", "shared", "public")}
    assert tenancy.on_acquire(None, None, adorm.create_session()) is None


def test_use_makes_the_tenant_session_current(tenancy):
    assert tenancy.current_schema() is None
    with tenancy.use("org_a") as session:
        assert adorm.current_session() is session
        assert tenancy.current_schema() == "org_a"
        with tenancy.use("org_b"):
            assert tenancy.current_schema() == "org_b"
    assert tenancy.current_schema() is None


def test_use_refuses_to_leave_an_active_transaction(tenancy):
    default = adorm.current_session()
    with bind_transaction(default, FakeTransaction()):
        with pytest.raises(TenancyError, match="active transaction"):
            with tenancy.use("org_a"):
                pass
    tenant = tenancy.session("org_a")
    with tenant.activate(), bind_transaction(tenant, FakeTransaction()):
        with tenancy.use("org_a") as session:
            assert session is tenant
        with pytest.raises(TenancyError):
            with tenancy.use("org_b"):
                pass
        with tenancy.use_in_transaction("org_b"), tenancy.use("org_a"):
            assert tenancy.current_schema() == "org_a"
            assert option_overrides(tenant)["search_path"] == ("org_a", "public")
            tenancy.check_operation(operation("clubs.Member"), tenant)


def test_use_in_transaction_needs_one_and_scopes_its_session(tenancy):
    with pytest.raises(TenancyError, match="needs an active transaction"):
        with tenancy.use_in_transaction("org_a"):
            pass
    default = adorm.current_session()
    with bind_transaction(default, FakeTransaction()):
        with tenancy.use_in_transaction("org_a"):
            assert tenancy.current_schema() == "org_a"
            assert tenancy.current_schema(adorm.create_session("default", "other")) is None
            tenancy.check_operation(operation("clubs.Member"), default)
            assert option_overrides(default)["search_path"] == ("org_a", "public")
            org_b = tenancy.session("org_b")
            assert "search_path" not in option_overrides(org_b)
            assert tenancy.current_schema(org_b) == "org_b"
            tenancy.check_operation(operation("clubs.Member"), org_b)
        assert tenancy.current_schema() is None


def test_a_tenant_session_runs_only_with_its_own_search_path(tenancy):
    org_a = tenancy.session("org_a")
    with adorm.connection_options(search_path=("reports", "public")):
        with pytest.raises(TenancyError, match="search path"):
            tenancy.check_operation(operation("clubs.Member"), org_a)
        with tenancy.use("org_a"):
            assert option_overrides(org_a)["search_path"] == ("org_a", "public")
            tenancy.check_operation(operation("clubs.Member"), org_a)
    with adorm.connection_options(search_path=None), pytest.raises(TenancyError, match="search path"):
        tenancy.check_operation(operation("activities.Tag"), org_a)


def test_check_operation_refuses_tenant_tables_without_a_tenant(tenancy):
    default = adorm.create_session()
    for labels in [("clubs.Member",), ("activities.Tag", "CLUBS.Club"), ("billing.Invoice_lines",), (None,)]:
        with pytest.raises(TenancyError, match="needs a tenant"):
            tenancy.check_operation(operation(*labels), default)
    for labels in [("activities.Tag",), ("billing.Payment",), ("billing.Invoicer",), ()]:
        tenancy.check_operation(operation(*labels), default)
    tenancy.check_operation(operation("clubs.Member"), tenancy.session("org_a"))


def test_tenant_models_as_a_function_sees_every_label():
    seen = []

    def tenant_models(label):
        seen.append(label)
        return label == "clubs.Member_tags"

    tenancy = SchemaTenancy(tenant_models=tenant_models)
    with pytest.raises(TenancyError, match="clubs.Member_tags"):
        tenancy.check_operation(operation("clubs.Member", "clubs.Member_tags"), adorm.create_session())
    assert sorted(seen) == ["clubs.Member", "clubs.Member_tags"]


def test_content_types_key_is_the_current_schema(tenancy):
    assert tenancy.content_types_key(None, tenancy.session("org_a")) == "org_a"
    assert tenancy.content_types_key(None, adorm.create_session()) is None


async def test_for_each_runs_every_schema_in_its_session_within_the_concurrency(tenancy):
    running, peak = 0, 0

    async def fn(_schema):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return adorm.current_session().session_name

    results = await tenancy.for_each(["c", "a", "b", "a", "d"], fn, concurrency=2)
    assert results == {"c": "tenant:c", "a": "tenant:a", "b": "tenant:b", "d": "tenant:d"}
    assert list(results) == ["c", "a", "b", "d"]
    assert peak == 2
    assert await tenancy.for_each([], fn) == {}


async def test_for_each_runs_the_others_when_one_fails(tenancy):
    done = []

    async def fn(schema):
        if schema in ("b", "d"):
            raise KeyError(schema)
        await asyncio.sleep(0)
        done.append(schema)

    with pytest.raises(ExceptionGroup) as raised:
        await tenancy.for_each(["d", "a", "b", "c"], fn, concurrency=1)
    assert sorted(done) == ["a", "c"]
    errors = raised.value.exceptions
    assert [(type(e), e.schema, type(e.error)) for e in errors] == [
        (TenantError, "d", KeyError),
        (TenantError, "b", KeyError),
    ]
    assert errors[0].__cause__ is errors[0].error


async def test_for_each_stops_every_schema_on_abort_on_and_cancellation(tenancy):
    class AbortError(Exception):
        pass

    started = []

    async def fn(schema):
        started.append(schema)
        if schema == "a":
            raise AbortError
        await asyncio.sleep(10)

    with pytest.raises(AbortError):
        await asyncio.wait_for(tenancy.for_each(["a", "b", "c"], fn, concurrency=2, abort_on=(AbortError,)), 5)
    assert "c" not in started

    started.clear()
    task = asyncio.create_task(tenancy.for_each(["x", "y"], fn))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started == ["x", "y"]


async def test_for_each_refuses_before_running(tenancy):
    async def fn(schema):
        raise AssertionError(schema)

    with pytest.raises(ValueError, match="concurrency"):
        await tenancy.for_each(["a"], fn, concurrency=0)
    with pytest.raises(ValueError, match="schema name"):
        await tenancy.for_each(["a", ""], fn)
    with pytest.raises(TypeError):
        await tenancy.for_each("ab", fn)
    with bind_transaction(adorm.current_session(), FakeTransaction()):
        with pytest.raises(TenancyError, match="active transaction"):
            await tenancy.for_each(["a"], fn)
