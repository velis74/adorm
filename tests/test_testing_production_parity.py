"""Test mode matches production: the same scenarios inside Django's ``TestCase`` (slots on the test's session,
transactions as savepoints) and inside ``TransactionTestCase`` (slots with connections of their own), on both bundled
drivers, give the same results.

The failures that matter: the transaction state a slot reports inside a write's atomic block, inside `atomic()` and
outside both (``select_for_update()`` refused or allowed), nested blocks, and ``on_commit()`` callbacks."""

from datetime import date

import pytest

from django.test import TestCase, TransactionTestCase

import adorm

from adorm import ConnectionProfile, DataError, TransactionManagementError
from adorm.drivers.asyncpg import AsyncpgDriver
from adorm.drivers.django import DjangoDriver
from adorm.executor import Pool, Router, set_runner
from tests.generated.library import Edition, Tag


class Scenarios:
    """Each scenario returns what it observed; the subclasses run it under both test classes."""

    driver_class: type

    async def run_scenario(self, scenario, max_connections=2):
        driver = self.driver_class()
        pool = Pool(driver, ConnectionProfile("default", driver), max_connections=max_connections, acquire_timeout=5)
        router = Router([pool])
        previous = set_runner(router)
        try:
            return await scenario()
        finally:
            set_runner(previous)
            await router.close()

    async def test_update_or_create_outside_a_transaction(self):
        async def scenario():
            first, created = await Tag.objects.update_or_create(name="aa", defaults={"name": "aa"})
            second, updated_created = await Tag.objects.update_or_create(name="aa", defaults={"name": "bb"})
            return created, updated_created, second.pk == first.pk, (await Tag.objects.get(pk=first.pk)).name

        assert await self.run_scenario(scenario) == (True, False, True, "bb")

    async def test_update_or_create_inside_atomic(self):
        async def scenario():
            async with adorm.atomic():
                _, created = await Tag.objects.update_or_create(name="aa", defaults={"name": "aa"})
                _, again = await Tag.objects.update_or_create(name="aa", defaults={"name": "aa"})
            return created, again, await Tag.objects.filter(name="aa").count()

        assert await self.run_scenario(scenario) == (True, False, 1)

    async def test_a_write_that_fails_partway_leaves_the_slot_usable(self):
        async def scenario():
            await Edition.objects.create(isbn="9780000000104", title="E", pages=3, released=date(2020, 1, 1))
            with pytest.raises(DataError):  # the parent's row is updated, then the edition's number overflows
                await Edition.objects.update_or_create(isbn="9780000000104", defaults={"title": "x", "number": 40000})
            counts = [await Tag.objects.count() for _ in range(3)]
            return counts, (await Edition.objects.get(isbn="9780000000104")).title

        assert await self.run_scenario(scenario, max_connections=1) == ([0, 0, 0], "E")

    async def test_get_or_create_outside_a_transaction(self):
        async def scenario():
            first, created = await Tag.objects.get_or_create(name="aa")
            second, again = await Tag.objects.get_or_create(name="aa")
            return created, again, first.pk == second.pk, await Tag.objects.count()

        assert await self.run_scenario(scenario) == (True, False, True, 1)

    async def test_select_for_update_inside_atomic(self):
        async def scenario():
            tag = await Tag.objects.create(name="aa")
            async with adorm.atomic():
                locked = await Tag.objects.select_for_update().get(pk=tag.pk)
                locked.name = "bb"
                await locked.save()
            return (await Tag.objects.get(pk=tag.pk)).name

        assert await self.run_scenario(scenario) == "bb"

    async def test_select_for_update_outside_atomic_is_refused(self):
        async def scenario():
            await Tag.objects.create(name="aa")
            with pytest.raises(TransactionManagementError, match="outside of a transaction"):
                await Tag.objects.select_for_update().get(name="aa")
            return await Tag.objects.count()

        assert await self.run_scenario(scenario) == 1

    async def test_nested_atomic(self):
        async def scenario():
            async with adorm.atomic():
                await Tag.objects.create(name="outer")
                with pytest.raises(KeyError):
                    async with adorm.atomic():
                        await Tag.objects.create(name="inner")
                        await Tag.objects.select_for_update().get(name="inner")
                        raise KeyError
                async with adorm.atomic():
                    _, created = await Tag.objects.update_or_create(name="kept", defaults={"name": "kept"})
                    await Tag.objects.select_for_update().get(name="outer")
            return created, sorted([tag.name async for tag in Tag.objects.all()])

        assert await self.run_scenario(scenario) == (True, ["kept", "outer"])

    async def test_on_commit_inside_atomic(self):
        async def scenario():
            ran = []
            async with adorm.atomic():
                await Tag.objects.create(name="aa")
                await adorm.on_commit(lambda: ran.append("outer"))
                with pytest.raises(KeyError):
                    async with adorm.atomic():
                        await adorm.on_commit(lambda: ran.append("rolled back"))
                        raise KeyError
                async with adorm.atomic():
                    await adorm.on_commit(lambda: ran.append("inner"))
                await Tag.objects.update_or_create(name="aa", defaults={"name": "bb"})
                seen_inside = list(ran)
            with pytest.raises(KeyError):
                async with adorm.atomic():
                    await adorm.on_commit(lambda: ran.append("failed"))
                    raise KeyError
            await adorm.on_commit(lambda: ran.append("outside"))
            return seen_inside, ran

        assert await self.run_scenario(scenario) == ([], ["outer", "inner", "outside"])


class AsyncpgTestCaseScenarios(Scenarios, TestCase):
    driver_class = AsyncpgDriver


class AsyncpgProductionScenarios(Scenarios, TransactionTestCase):
    driver_class = AsyncpgDriver


class DjangoTestCaseScenarios(Scenarios, TestCase):
    driver_class = DjangoDriver


class DjangoProductionScenarios(Scenarios, TransactionTestCase):
    driver_class = DjangoDriver
