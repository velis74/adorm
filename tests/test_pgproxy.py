"""The test proxy (`adorm.testing.pgproxy`) between asyncpg clients and the PostgreSQL server: one client owns a
session, others attach to it and take turns."""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import shutil
import struct
import tempfile
import time

from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest

from adorm.testing.pgproxy import ATTACH_PARAMETER, SessionProxy

asyncpg = pytest.importorskip("asyncpg")


@pytest.fixture
async def proxy(test_database_url):
    if not test_database_url.startswith("postgres"):
        pytest.skip("needs PostgreSQL")
    url = urlsplit(test_database_url)
    started = SessionProxy(url.hostname or "", url.port).start()
    started.url = url
    try:
        yield started
    finally:
        started.close()


def credentials(proxy):
    return {
        "user": unquote(proxy.url.username or ""),
        "database": unquote(proxy.url.path.lstrip("/")),
    }


async def own(proxy):
    """A client that owns a session: it authenticates with the server through the proxy."""
    return await asyncpg.connect(
        host=proxy.host, port=proxy.port, password=unquote(proxy.url.password or ""), **credentials(proxy)
    )


async def attach(proxy, owner, **kwargs):
    """A client attached to ``owner``'s session, without a password."""
    return await asyncpg.connect(
        host=proxy.host,
        port=proxy.port,
        server_settings={ATTACH_PARAMETER: str(owner.get_server_pid())},
        **credentials(proxy),
        **kwargs,
    )


@contextlib.asynccontextmanager
async def session(proxy, attached=2):
    owner = await own(proxy)
    clients = [await attach(proxy, owner) for _ in range(attached)]
    try:
        yield owner, *clients
    finally:
        for client in clients:
            await client.close()
        await owner.close()


async def send_cancel(proxy, client):
    """A ``CancelRequest`` with ``client``'s key, as a client sends it while it waits for its statement."""
    secret = client._protocol.backend_secret
    key = secret if isinstance(secret, bytes) else struct.pack("!i", secret)
    reader, writer = await asyncio.open_unix_connection(os.path.join(proxy.host, f".s.PGSQL.{proxy.port}"))
    writer.write(struct.pack("!III", 12 + len(key), 80877102, client.get_server_pid()) + key)
    await writer.drain()
    await reader.read()
    writer.close()


async def test_attached_clients_share_the_owners_session(proxy):
    async with session(proxy) as (owner, first, second):
        assert {client.get_server_pid() for client in (owner, first, second)} == {owner.get_server_pid()}
        # Replayed at attachment: the session's parameters.
        assert first.get_server_version() == owner.get_server_version()
        assert first.get_settings().server_encoding == owner.get_settings().server_encoding
        await owner.execute("BEGIN; CREATE TEMP TABLE shared_rows (n int); INSERT INTO shared_rows VALUES (1)")
        assert await first.fetchval("SELECT count(*) FROM shared_rows") == 1
        await second.execute("INSERT INTO shared_rows VALUES (2)")
        assert await owner.fetchval("SELECT sum(n) FROM shared_rows") == 3
        # An attached client that ends its connection leaves the session open.
        await second.close()
        assert await owner.fetchval("SELECT sum(n) FROM shared_rows") == 3
        await owner.execute("ROLLBACK")


async def test_clients_take_turns_with_their_prepared_statements(proxy):
    async with session(proxy, attached=3) as clients:

        async def run(client, n):
            # asyncpg prepares with Parse, Describe and Flush, then binds and executes with a Sync.
            results = []
            for i in range(30):
                results.append(await client.fetchval("SELECT $1::int * 1000 + $2::int", n, i))
            return results

        results = await asyncio.gather(*(run(client, n) for n, client in enumerate(clients)))
        assert results == [[n * 1000 + i for i in range(30)] for n in range(4)]


async def test_a_turn_lasts_until_its_statement_answers(proxy):
    async with session(proxy) as (owner, first, _second):
        await owner.execute("CREATE TEMP TABLE turn_log (at timestamptz DEFAULT clock_timestamp(), who text)")
        slow = asyncio.create_task(first.execute("SELECT pg_sleep(0.3); INSERT INTO turn_log (who) VALUES ('slow')"))
        await asyncio.sleep(0.05)
        await owner.execute("INSERT INTO turn_log (who) VALUES ('owner')")
        await slow
        assert await owner.fetch("SELECT who FROM turn_log ORDER BY at") == [("slow",), ("owner",)]


async def test_a_cancel_request_cancels_the_statement_of_the_client_that_holds_the_turn(proxy):
    async with session(proxy) as (_owner, first, second):
        for _ in range(3):
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await first.fetchval("SELECT pg_sleep(10)", timeout=0.2)
            assert time.monotonic() - started < 5
            # The session goes on: the next statements of both clients run.
            assert await first.fetchval("SELECT 1") == 1
            assert await second.fetchval("SELECT 2") == 2


async def test_a_cancel_request_of_a_client_without_the_turn_is_ignored(proxy):
    async with session(proxy) as (owner, first, second):
        sleeping = asyncio.create_task(first.fetchval("SELECT 7 FROM pg_sleep(0.5)"))
        await asyncio.sleep(0.1)
        await send_cancel(proxy, second)
        await send_cancel(proxy, owner)
        assert await sleeping == 7


async def test_a_client_that_disconnects_during_its_turn_has_the_turn_closed(proxy):
    async with session(proxy) as (owner, first, _second):
        running = asyncio.create_task(first.fetchval("SELECT pg_sleep(10)"))
        await asyncio.sleep(0.1)
        first.terminate()
        with contextlib.suppress(Exception):
            await running
        started = time.monotonic()
        assert await owner.fetchval("SELECT 1") == 1
        assert time.monotonic() - started < 5


async def test_a_client_that_disconnects_during_copy_from_stdin_has_the_copy_failed(proxy):
    async with session(proxy) as (owner, first, _second):
        await owner.execute("CREATE TEMP TABLE copied (n int)")
        stalled = asyncio.Event()

        async def rows():
            yield b"1\n"
            stalled.set()
            await asyncio.sleep(30)
            yield b"2\n"

        copying = asyncio.create_task(first.copy_to_table("copied", source=rows()))
        await stalled.wait()
        await asyncio.sleep(0.05)
        first.terminate()
        with contextlib.suppress(BaseException):
            await copying
        assert await owner.fetchval("SELECT count(*) FROM copied") == 0


async def test_copy_runs_on_an_attached_client(proxy):
    async with session(proxy) as (owner, first, _second):
        await owner.execute("CREATE TEMP TABLE copied (n int, name text)")
        await first.copy_records_to_table("copied", records=[(n, f"row-{n}") for n in range(500)])
        assert await owner.fetchval("SELECT count(*) FROM copied") == 500
        out = []

        async def sink(chunk):
            out.append(chunk)

        await first.copy_from_query("SELECT n FROM copied WHERE n < 3 ORDER BY n", output=sink)
        assert b"".join(out) == b"0\n1\n2\n"


async def test_a_parameter_change_reaches_every_client(proxy):
    async with session(proxy) as (owner, first, second):
        await owner.execute("SET application_name = 'changed by the owner'")
        await first.fetchval("SELECT 1")
        assert first.get_settings().application_name == "changed by the owner"
        assert second.get_settings().application_name == "changed by the owner"
        late = await attach(proxy, owner)
        try:
            assert late.get_settings().application_name == "changed by the owner"
        finally:
            await late.close()


async def test_notices_reach_the_client_that_holds_the_turn(proxy):
    async with session(proxy) as (owner, first, second):
        seen = {client: [] for client in (owner, first, second)}
        for client in seen:
            client.add_log_listener(lambda _conn, message, client=client: seen[client].append(message.message))
        await first.execute("DO $$ BEGIN RAISE NOTICE 'for the first'; END $$")
        await asyncio.sleep(0.05)
        assert seen == {owner: [], first: ["for the first"], second: []}


async def test_attaching_to_an_unknown_session_is_refused(proxy):
    with pytest.raises(asyncpg.PostgresError, match="no session of backend 1 to attach to"):
        await asyncpg.connect(
            host=proxy.host, port=proxy.port, server_settings={ATTACH_PARAMETER: "1"}, **credentials(proxy)
        )


async def test_encryption_requests_are_refused(proxy):
    reader, writer = await asyncio.open_unix_connection(os.path.join(proxy.host, f".s.PGSQL.{proxy.port}"))
    try:
        for code in (80877103, 80877104):
            writer.write(struct.pack("!II", 8, code))
            await writer.drain()
            assert await reader.readexactly(1) == b"N"
    finally:
        writer.close()
    with pytest.raises((ConnectionError, OSError, asyncpg.PostgresError)):
        await asyncpg.connect(host=proxy.host, port=proxy.port, ssl="require", **credentials(proxy))


async def test_the_owner_authenticates_with_the_server(proxy):
    with pytest.raises(asyncpg.InvalidPasswordError):
        await asyncpg.connect(host=proxy.host, port=proxy.port, password="wrong", **credentials(proxy))  # noqa: S106
    owner = await own(proxy)
    try:
        assert proxy.has_session(owner.get_server_pid())
    finally:
        await owner.close()
    for _ in range(50):
        if not proxy.has_session(owner.get_server_pid()):
            break
        await asyncio.sleep(0.01)
    assert not proxy.has_session(owner.get_server_pid())


class FakeServerProxy(SessionProxy):
    """A proxy whose server listens on the Unix socket ``path``."""

    def __init__(self, path):
        super().__init__()
        self.path = path

    async def open_server(self):
        return await asyncio.open_unix_connection(self.path)


async def test_an_owner_that_leaves_before_ready_for_query_leaves_no_session(short_tempdir):
    owner_gone, server_closed = asyncio.Event(), asyncio.Event()

    async def server(reader, writer):
        await reader.readexactly(struct.unpack("!I", await reader.readexactly(4))[0] - 4)  # the startup message
        writer.write(message(b"R", struct.pack("!I", 0)) + message(b"K", struct.pack("!I", 4242) + b"key!"))
        await writer.drain()
        await owner_gone.wait()
        writer.write(message(b"Z", b"I"))
        await writer.drain()
        await reader.read()  # until the proxy closes the session
        server_closed.set()

    path = os.path.join(short_tempdir, "server")
    fake = await asyncio.start_unix_server(server, path=path)
    proxy = FakeServerProxy(path).start()
    try:
        reader, writer = await asyncio.open_unix_connection(os.path.join(proxy.host, f".s.PGSQL.{proxy.port}"))
        body = b"user\x00u\x00database\x00d\x00\x00"
        writer.write(struct.pack("!II", len(body) + 8, 196608) + body)
        await reader.readexactly(9 + 13)  # AuthenticationOk and BackendKeyData
        writer.close()
        await writer.wait_closed()
        owner_gone.set()  # ReadyForQuery reaches the proxy after the owner left
        async with asyncio.timeout(5):
            await server_closed.wait()
        assert not proxy.has_session(4242)
    finally:
        proxy.close()
        fake.close()


async def connect_psycopg(proxy):
    """A psycopg 3 client that owns a session on the proxy."""
    psycopg = pytest.importorskip("psycopg")
    return await psycopg.AsyncConnection.connect(
        host=proxy.host,
        port=proxy.port,
        user=credentials(proxy)["user"],
        dbname=credentials(proxy)["database"],
        password=unquote(proxy.url.password or ""),
        autocommit=True,
    )


async def test_psycopgs_pipeline_ends_its_turn(proxy):
    owner = await connect_psycopg(proxy)
    attached = await attach(proxy, SimpleNamespace(get_server_pid=lambda: owner.info.backend_pid))
    try:
        await owner.execute("CREATE TEMP TABLE piped (n int)")
        for i in range(3):
            # executemany() runs in pipeline mode: Sync, then Flush.
            async with owner.cursor() as cursor:
                await cursor.executemany("INSERT INTO piped VALUES (%s)", [(n,) for n in range(10)])
            async with owner.pipeline():
                await owner.execute("INSERT INTO piped VALUES (%s)", (100,))
                await owner.execute("INSERT INTO piped VALUES (%s)", (101,))
            async with asyncio.timeout(5):
                assert await attached.fetchval("SELECT count(*) FROM piped") == 12 * (i + 1)
        # The pipeline runs while the attached client takes turns with it.
        async with asyncio.timeout(5):

            async def pipeline():
                async with owner.cursor() as cursor:
                    await cursor.executemany("INSERT INTO piped VALUES (%s)", [(n,) for n in range(50)])

            async def reads():
                return [await attached.fetchval("SELECT 1") for _ in range(20)]

            _, counts = await asyncio.gather(pipeline(), reads())
            assert counts == [1] * 20
            assert await attached.fetchval("SELECT count(*) FROM piped") == 86
    finally:
        await attached.close()
        await owner.close()


@contextlib.asynccontextmanager
async def raw_attached(proxy, owner):
    """A protocol-level client attached to ``owner``'s session: yields its writer once the session is ready."""
    reader, writer = await asyncio.open_unix_connection(os.path.join(proxy.host, f".s.PGSQL.{proxy.port}"))
    parameters = {**credentials(proxy), ATTACH_PARAMETER: str(owner.get_server_pid())}
    body = struct.pack("!I", 196608) + b"".join(f"{k}\0{v}\0".encode() for k, v in parameters.items()) + b"\0"
    writer.write(struct.pack("!I", len(body) + 4) + body)
    while True:
        kind = await reader.readexactly(1)
        length = struct.unpack("!I", await reader.readexactly(4))[0]
        await reader.readexactly(length - 4)
        if kind == b"Z":
            break
    try:
        yield writer
    finally:
        writer.close()


def message(kind, body=b""):
    return kind + struct.pack("!I", len(body) + 4) + body


def execute_without_sync(sql):
    """``Parse``, ``Bind`` and ``Execute`` of ``sql`` in the unnamed statement and portal, then ``Flush``."""
    return (
        message(b"P", b"\0" + sql.encode() + b"\0" + struct.pack("!H", 0))
        + message(b"B", b"\0\0" + struct.pack("!HHH", 0, 0, 0))
        + message(b"E", b"\0" + struct.pack("!I", 0))
        + message(b"H")
    )


async def test_a_statement_of_a_batch_a_client_leaves_without_a_sync_is_cancelled(proxy):
    async with session(proxy, attached=0) as (owner,):
        async with raw_attached(proxy, owner) as writer:
            writer.write(execute_without_sync("SELECT pg_sleep(10)"))
            await writer.drain()
            await asyncio.sleep(0.2)
        started = time.monotonic()
        async with asyncio.timeout(8):
            assert await owner.fetchval("SELECT 1") == 1
        assert time.monotonic() - started < 3


async def test_a_turn_held_by_an_abandoned_batch_ends_the_waiting_clients_connection(proxy, caplog):
    impatient = SessionProxy(proxy.server_host, proxy.server_port, batch_timeout=0.5).start()
    impatient.url = proxy.url
    try:
        async with session(impatient, attached=0) as (owner,), raw_attached(impatient, owner) as writer:
            # As asyncpg after an argument it cannot encode: the statement is prepared, no Sync follows.
            writer.write(execute_without_sync("SELECT 1"))
            await writer.drain()
            started = time.monotonic()
            with pytest.raises(asyncpg.PostgresError, match="an attached client of backend .* has held the session"):
                async with asyncio.timeout(10):
                    await owner.fetchval("SELECT 2")
            assert 0.5 <= time.monotonic() - started < 5
            assert "has held the session's turn for 0.5 s" in caplog.text
    finally:
        impatient.close()


async def test_a_batch_that_keeps_exchanging_messages_holds_its_turn(proxy):
    impatient = SessionProxy(proxy.server_host, proxy.server_port, batch_timeout=0.5).start()
    impatient.url = proxy.url
    try:
        async with session(impatient) as (owner, first, _second):
            # An asyncpg prepare (Parse, Describe, Flush) answered at once, then its Bind, Execute and Sync.
            for _ in range(20):
                assert await first.fetchval("SELECT $1::int", 7) == 7
            # A statement that runs longer than the limit while a Sync is owed.
            slow = asyncio.create_task(first.fetchval("SELECT 3 FROM pg_sleep(1)"))
            await asyncio.sleep(0.1)
            assert await owner.fetchval("SELECT 4") == 4
            assert await slow == 3
    finally:
        impatient.close()


@pytest.fixture
def short_tempdir(monkeypatch):
    """A temporary directory short enough for a Unix socket path, made the default of `tempfile`."""
    directory = tempfile.mkdtemp(prefix="ap-", dir="/tmp")  # noqa: S108 - the socket path limit is 107 bytes
    monkeypatch.setattr(tempfile, "tempdir", directory)
    yield pathlib.Path(directory)
    shutil.rmtree(directory, ignore_errors=True)


def test_starting_removes_the_directories_of_proxies_whose_process_ended(short_tempdir, test_database_url):
    tmp_path = short_tempdir
    dead = tmp_path / "adorm-pgproxy-pid999999999-abc"
    alive = tmp_path / f"adorm-pgproxy-pid{os.getppid()}-abc"
    without_pid = tmp_path / "adorm-pgproxy-x1y2z3"
    for directory in (dead, alive, without_pid):
        directory.mkdir()
    os.utime(without_pid, (0, 0))  # no process id, no socket, older than a start
    url = urlsplit(test_database_url)
    started = SessionProxy(url.hostname or "", url.port).start()
    try:
        assert not dead.exists()
        assert not without_pid.exists()
        assert alive.exists()
        assert os.path.basename(started.host).startswith(f"adorm-pgproxy-pid{os.getpid()}-")
        # A running proxy's directory, with or without a process id in its name, is kept.
        SessionProxy(url.hostname or "", url.port).start().close()
        assert os.path.isdir(started.host)
    finally:
        started.close()


@pytest.fixture
def impatient(proxy):
    """A proxy to the same server whose ``batch_timeout`` is 0.5 s."""
    started = SessionProxy(proxy.server_host, proxy.server_port, batch_timeout=0.5).start()
    started.url = proxy.url
    yield started
    started.close()


async def test_a_statement_of_a_batch_without_a_sync_runs_past_the_batch_timeout(impatient):
    owner = await connect_psycopg(impatient)
    attached = await attach(impatient, SimpleNamespace(get_server_pid=lambda: owner.info.backend_pid))
    try:

        async def pipeline():
            # fetchone() in pipeline mode sends Execute and Flush; the Sync follows when the block ends.
            async with owner.pipeline():
                cursor = await owner.execute("SELECT 7 FROM pg_sleep(1.5)")
                return await cursor.fetchone()

        async def wait_then_read():
            await asyncio.sleep(0.3)
            return await attached.fetchval("SELECT 5")

        async with asyncio.timeout(10):
            assert await asyncio.gather(pipeline(), wait_then_read()) == [(7,), 5]
    finally:
        await attached.close()
        await owner.close()


async def test_an_abandoned_parse_ends_the_waiting_clients_connection(impatient):
    async with session(impatient, attached=0) as (owner,), raw_attached(impatient, owner) as writer:
        writer.write(message(b"P", b"\0SELECT 1\0" + struct.pack("!H", 0)))
        await writer.drain()
        with pytest.raises(asyncpg.PostgresError, match="has held the session's turn"):
            async with asyncio.timeout(10):
                await owner.fetchval("SELECT 2")


async def test_a_client_that_began_waiting_while_a_reply_was_owed_gets_the_batch_timeout(impatient):
    async with session(impatient, attached=0) as (owner,), raw_attached(impatient, owner) as writer:
        # A query, then a Parse without a Sync: the turn stays with the batch after the query's ReadyForQuery.
        writer.write(message(b"Q", b"SELECT pg_sleep(0.3)\0") + message(b"P", b"\0SELECT 1\0" + struct.pack("!H", 0)))
        await writer.drain()
        await asyncio.sleep(0.05)
        with pytest.raises(asyncpg.PostgresError, match="has held the session's turn"):
            async with asyncio.timeout(10):
                await owner.fetchval("SELECT 2")
