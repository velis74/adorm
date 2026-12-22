"""Test classes on a clone of the test database (`adorm.testing.clone`)."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from asgiref.sync import async_to_sync
from django.db import connections

import adorm

from adorm.drivers.asyncpg import AsyncpgDriver
from adorm.testing import wait_for_lock
from adorm.testing.clone import cloned_databases, ClonedDatabaseTestCase
from tests.test_testing_django import committed_names, executor, tag_names, tags

pytestmark = pytest.mark.skipif(
    connections.settings["default"]["ENGINE"] != "django.db.backends.postgresql", reason="needs PostgreSQL"
)


async def database_names():
    entry = connections.settings["default"]
    conn = await asyncpg.connect(
        host=entry["HOST"] or None,
        port=int(entry["PORT"] or 5432),
        user=entry["USER"] or None,
        password=entry["PASSWORD"] or None,
        database="postgres",
    )
    try:
        return {row["datname"] for row in await conn.fetch("SELECT datname FROM pg_database")}
    finally:
        await conn.close()


class ClonedDatabaseTests(ClonedDatabaseTestCase):
    async def test_concurrent_transactions_are_isolated_and_commit(self):
        first, second = adorm.create_session("default", "first"), adorm.create_session("default", "second")
        async with executor(driver=AsyncpgDriver()):
            entered, finish = asyncio.Event(), asyncio.Event()

            async def hold():
                async with first.atomic():
                    await tags(first).create(name="first")
                    entered.set()
                    await finish.wait()

            task = asyncio.create_task(hold())
            await entered.wait()
            async with second.atomic():
                assert await tags(second).filter(name="first").count() == 0
                await tags(second).create(name="second")
            finish.set()
            await task
            assert "first" in await tag_names()
        assert {"first", "second"} <= set(await committed_names())

    async def test_a_flow_waiting_for_a_row_lock_is_cancelled(self):
        holder, renamer = adorm.create_session("default", "holder"), adorm.create_session("default", "renamer")
        async with executor(driver=AsyncpgDriver()):
            tag = await tags().create(name="locked")
            holding, release = asyncio.Event(), asyncio.Event()

            async def hold():
                async with holder.atomic():
                    await tags(holder).select_for_update().get(pk=tag.pk)
                    holding.set()
                    await release.wait()

            async def rename():
                async with renamer.atomic():
                    row = await tags(renamer).select_for_update().get(pk=tag.pk)
                    row.name = "renamed"
                    await row.save()

            task = asyncio.create_task(hold())
            await holding.wait()
            waiting = asyncio.create_task(rename())
            await wait_for_lock(waiting)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            release.set()
            await task
            assert (await tags().get(pk=tag.pk)).name == "locked"

    async def test_the_class_runs_on_a_clone(self):
        name = connections.settings["default"]["NAME"]
        assert "_clone_" in name
        assert name in await database_names()
        async with executor(driver=AsyncpgDriver()):
            await tags().create(name="kept")
        assert "kept" in await committed_names()


@pytest.mark.django_db(transaction=True)
def test_a_clone_is_dropped_and_the_test_database_left_unchanged():
    async def write():
        async with executor(driver=AsyncpgDriver()):
            await tags().create(name="in-the-clone")
        return await committed_names()

    template = connections.settings["default"]["NAME"]
    with cloned_databases(["default", "second"]) as clones:
        assert list(clones) == ["default"]
        clone = clones["default"]
        assert connections.settings["default"]["NAME"] == clone
        assert connections.settings["second"]["NAME"] == clone
        assert async_to_sync(write)() == ["in-the-clone"]
    assert connections.settings["default"]["NAME"] == template
    assert clone not in async_to_sync(database_names)()
    assert async_to_sync(committed_names)() == []
