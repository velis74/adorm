"""A local PostgreSQL protocol proxy on which several client connections share one server session.

`SessionProxy` listens on a Unix socket in a private directory of its own and runs its event loop on a thread of its
own. A client that connects without the startup parameter `ATTACH_PARAMETER` *owns* a session: the proxy opens a
server connection for it and passes its startup and authentication through unchanged; the session ends when the owner
disconnects. A client whose startup carries ``adorm.attach=<pid>`` *attaches* to the session of that backend process
without authenticating: it receives the session's current ``ParameterStatus`` values, a ``BackendKeyData`` with the
real process id and a secret key of its own, and the session's transaction status.

The clients of a session take turns. A turn starts with a client's first message and ends with the ``ReadyForQuery``
that answers its last ``Sync``, ``Query`` or ``FunctionCall``; extended-protocol messages sent without a ``Sync``
(``Parse``, ``Bind``, ``Describe``, ``Execute``, ``Close``, as asyncpg's ``Parse`` and ``Describe`` when it prepares
a statement) keep the turn until the ``Sync`` follows. A ``Flush`` opens no turn of its own: outside the
client's turn it is passed on at once (psycopg's pipeline mode sends one after its ``Sync``). Messages of other clients
wait meanwhile; a turn held by an open batch with no statement running and no message in either direction for
`BATCH_TIMEOUT` seconds ends the waiting client's connection with `TurnHeldError`. Within a turn every server message
goes to the client that holds it, ``COPY`` included; ``ParameterStatus`` also goes to every other client, and
``NoticeResponse`` and ``NotificationResponse`` outside a turn go to all clients. A ``Terminate`` of an attached client
ends only its connection.

A ``CancelRequest`` with a client's key cancels the server's running statement only while that client holds the turn;
the next turn starts once the server has taken the request. A client that disconnects during its turn has the turn
closed for it: a running statement is cancelled (also one an ``Execute`` without a ``Sync`` started), a ``COPY FROM
STDIN`` fails, a ``Sync`` ends an open batch, and the replies are discarded. SSL and GSSAPI encryption requests are
refused: the socket is local.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import logging
import os
import secrets
import shutil
import socket
import struct
import tempfile
import threading
import time

from collections import deque

__all__ = ["ATTACH_PARAMETER", "BATCH_TIMEOUT", "SessionProxy", "TurnHeldError", "proxy_at", "session_proxy"]

logger = logging.getLogger("adorm.testing.pgproxy")

ATTACH_PARAMETER = "adorm.attach"
"""The startup parameter of a client that attaches to an open session: the session's backend process id. The proxy
removes it; the server never sees it."""

BATCH_TIMEOUT = 30.0
"""Seconds a client waits for a turn whose holder keeps an open batch (extended-protocol messages without a ``Sync``,
no reply owed, every ``Execute`` completed) without a message in either direction before the proxy ends the waiting
client's connection."""

_SSL_REQUEST = 80877103
_GSSENC_REQUEST = 80877104
_CANCEL_REQUEST = 80877102
_SOCKET_PORT = 5432
# Authentication requests the client answers with one message: cleartext, MD5, GSS, GSS continue, SASL, SASL continue.
_AUTH_ANSWERED = frozenset({3, 5, 7, 9, 10, 11})
# Extended-protocol messages that leave the client's batch open until a Sync. A Flush opens none: psycopg's pipeline
# mode sends one after its Sync.
_BATCHED = frozenset(b"PBDEC")
# Messages the server answers with a ReadyForQuery: Sync, Query, FunctionCall.
_SYNCING = frozenset(b"SQF")
# Server messages that complete an Execute: CommandComplete, EmptyQueryResponse, PortalSuspended, ErrorResponse.
_COMPLETING = frozenset(b"CIsE")
_SYNC = b"S\x00\x00\x00\x04"
_COPY_FAIL = b"f" + struct.pack("!I", 4 + len(b"client disconnected\x00")) + b"client disconnected\x00"


_DIRECTORY_PREFIX = "adorm-pgproxy-"
_LEGACY_GRACE = 60.0  # seconds: a directory without a process id this new may belong to a proxy still starting


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _accepts_connections(directory: str) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(os.path.join(directory, f".s.PGSQL.{_SOCKET_PORT}"))
        except OSError:
            return False
    return True


def _remove_stale_directories() -> None:
    """Remove the socket directories of proxies of the current user whose process ended without closing them
    (``SIGKILL``, ``os._exit()``): those named after a process that no longer exists, and those without a process id
    older than 60 seconds whose socket refuses connections."""
    try:
        entries = list(os.scandir(tempfile.gettempdir()))
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(_DIRECTORY_PREFIX):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.st_uid != os.getuid():
            continue
        tag = entry.name[len(_DIRECTORY_PREFIX) :].split("-", 1)[0]
        if tag.startswith("pid") and tag[3:].isdigit():
            if _process_exists(int(tag[3:])):
                continue
        elif time.time() - stat.st_mtime < _LEGACY_GRACE or _accepts_connections(entry.path):
            continue
        shutil.rmtree(entry.path, ignore_errors=True)


def _message(kind: bytes, body: bytes = b"") -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


async def _read_message(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """One protocol message: its type byte and the whole message, header included."""
    header = await reader.readexactly(5)
    length = struct.unpack_from("!I", header, 1)[0]
    return header[0], header + await reader.readexactly(length - 4)


def _error(sqlstate: str, message: str) -> bytes:
    fields = b"SFATAL\x00VFATAL\x00C" + sqlstate.encode() + b"\x00M" + message.encode() + b"\x00\x00"
    return _message(b"E", fields)


def _startup_parameters(body: bytes) -> dict[str, str]:
    parts = body.split(b"\x00")
    return {parts[i].decode(): parts[i + 1].decode() for i in range(0, len(parts) - 1, 2) if parts[i]}


def _startup_packet(code: int, parameters: dict[str, str]) -> bytes:
    body = b"".join(name.encode() + b"\x00" + value.encode() + b"\x00" for name, value in parameters.items()) + b"\x00"
    return struct.pack("!II", len(body) + 8, code) + body


class TurnHeldError(Exception):
    """A client waited for a turn that another client holds with an open batch past ``SessionProxy.batch_timeout``.
    The proxy logs it, sends the waiting client a ``FATAL`` error with SQLSTATE ``55P03`` and ends its connection."""


class _Client:
    __slots__ = ("active", "application", "batch", "gone", "key", "owner", "writer")

    def __init__(self, writer: asyncio.StreamWriter, key: bytes, owner: bool, application: str = "") -> None:
        self.writer = writer
        self.key = key
        self.owner = owner
        self.application = application
        self.batch = False  # extended-protocol messages sent since the last Sync
        self.gone = False
        self.active = 0.0  # event loop time of the last message to or from the client in its turn

    def __str__(self) -> str:
        kind = "the owner" if self.owner else "an attached client"
        return f"{kind} (application_name {self.application!r})" if self.application else kind

    def send(self, data: bytes) -> None:
        if not self.gone and not self.writer.is_closing():
            self.writer.write(data)


class _Session:
    """One server session and the clients that share it."""

    def __init__(self, proxy: SessionProxy, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.proxy = proxy
        self.reader = reader
        self.writer = writer
        self.pid = 0
        self.key = b""
        self.parameters: dict[bytes, bytes] = {}
        self.status = b"I"
        self.clients: list[_Client] = []
        self.holder: _Client | None = None
        self.owed = 0  # ReadyForQuery messages the server still owes the holder
        self.running = 0  # the holder's Execute messages the server has not completed
        self.copy_in = False
        self.cancelling: asyncio.Future[None] | None = None
        self._waiters: deque[asyncio.Future[None]] = deque()
        self.closed = False

    # Turns

    async def take(self, client: _Client) -> None:
        """Wait for ``client``'s turn. Raises `TurnHeldError` once the holder has kept an open batch (no ``Sync``,
        no reply owed, every ``Execute`` completed) without a message in either direction for the proxy's
        ``batch_timeout``."""
        loop = asyncio.get_running_loop()
        while self.holder is not client and (self.holder is not None or self.cancelling is not None):
            if self.closed:
                raise ConnectionResetError("the session ended")
            left = self._batch_time_left(loop)
            if left is not None and left <= 0:
                raise TurnHeldError(
                    f"{self.holder} of backend {self.pid} has held the session's turn for "
                    f"{self.proxy.batch_timeout:g} s with an open batch (Parse, Bind, Describe, Execute or Close and "
                    "no Sync), no statement running and no message in either direction, as after a client call that "
                    "failed or was cancelled between them; the adorm test proxy ended this connection instead of "
                    "waiting"
                )
            waiter = loop.create_future()
            self._waiters.append(waiter)
            try:
                if left is None:
                    await waiter
                else:
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(left):
                            await waiter
            finally:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(waiter)
        if self.closed:
            raise ConnectionResetError("the session ended")
        self.holder = client
        client.active = loop.time()

    def _batch_time_left(self, loop: asyncio.AbstractEventLoop) -> float | None:
        """Seconds until the holder's open batch counts as abandoned; ``None`` when the turn is not held by one."""
        holder, timeout = self.holder, self.proxy.batch_timeout
        if holder is None or timeout is None or not holder.batch or self.owed > 0 or self.running > 0:
            return None
        if self.cancelling is not None:
            return None
        return holder.active + timeout - loop.time()

    def _wake(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)

    def end_turn(self) -> None:
        self.holder = None
        self.owed = 0
        self.running = 0
        self.copy_in = False
        self._wake()

    # Server messages

    async def pump(self) -> None:
        """Route the server's messages until the server connection ends."""
        try:
            while True:
                kind, data = await _read_message(self.reader)
                holder = self.holder
                if kind == ord("S"):
                    name = data[5:].split(b"\x00", 1)[0]
                    self.parameters[name] = data
                    for client in self.clients:
                        if client is not holder:
                            client.send(data)
                elif kind == ord("Z"):
                    self.status = data[5:6]
                elif kind == ord("G"):
                    self.copy_in = True
                if holder is None:
                    if kind in (ord("N"), ord("A")):
                        for client in self.clients:
                            client.send(data)
                    elif kind != ord("S"):
                        logger.warning("dropped a server message %r outside a turn", chr(kind))
                    continue
                holder.active = asyncio.get_running_loop().time()
                if kind == ord("S"):
                    holder.send(data)
                    continue
                holder.send(data)
                if kind in _COMPLETING and self.running > 0:
                    # An error ends every Execute of the batch: the server skips the rest until the Sync.
                    self.running = 0 if kind == ord("E") else self.running - 1
                    if self.running == 0:
                        self._wake()  # waiters start the clock of an idle batch
                if kind == ord("Z"):
                    self.copy_in = False
                    self.owed -= 1
                    if not holder.gone:
                        with contextlib.suppress(ConnectionError):
                            await holder.writer.drain()
                    if self.owed <= 0 and (holder.gone or not holder.batch):
                        self.end_turn()
                    elif self.owed <= 0:
                        self._wake()  # the holder's next batch is open: waiters start its clock
                elif not holder.gone and holder.writer.transport.get_write_buffer_size() > 1 << 16:
                    with contextlib.suppress(ConnectionError):
                        await holder.writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.close()

    # Client messages

    async def serve(self, client: _Client, reader: asyncio.StreamReader) -> None:
        """Forward ``client``'s messages in its turns until it terminates or disconnects."""
        try:
            while True:
                kind, data = await _read_message(reader)
                if kind == ord("X"):
                    if client.owner:
                        self.writer.write(data)
                    return
                if kind == ord("H") and self.holder is not client:
                    # Outside the client's turn a Flush only asks the server to send its pending output.
                    self.writer.write(data)
                    await self.writer.drain()
                    continue
                await self.take(client)
                client.active = asyncio.get_running_loop().time()
                self.writer.write(data)
                if kind in _SYNCING:
                    self.owed += 1
                    client.batch = False
                elif kind in _BATCHED:
                    client.batch = True
                    if kind == ord("E"):
                        self.running += 1
                if kind in _SYNCING or kind == ord("H"):
                    await self.writer.drain()
        except TurnHeldError as exc:
            logger.error("%s", exc)
            client.send(_error("55P03", str(exc)))
            with contextlib.suppress(ConnectionError):
                await client.writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            await self.leave(client)

    async def leave(self, client: _Client) -> None:
        """Remove ``client``; the owner's leaving ends the session, and a turn ``client`` holds is closed."""
        client.gone = True
        if client in self.clients:
            self.clients.remove(client)
        if client.owner:
            self.close()
            return
        if self.holder is not client or self.closed:
            return
        try:
            if self.owed > 0 or client.batch:
                # A statement may run: one answered by a Sync or one an Execute sent without a Sync started.
                await self.cancel()
            if self.copy_in:
                self.writer.write(_COPY_FAIL)
            if client.batch:
                client.batch = False
                self.writer.write(_SYNC)
                self.owed += 1
            await self.writer.drain()
        except ConnectionError:
            self.close()
            return
        if self.owed <= 0 and self.holder is client:
            self.end_turn()

    def client_by_key(self, key: bytes) -> _Client | None:
        return next((client for client in self.clients if client.key == key), None)

    async def cancel(self) -> None:
        """Send the server a cancel request for this session; the next turn waits until the server has taken it."""
        if self.cancelling is not None:
            await asyncio.shield(self.cancelling)
            return
        done = self.cancelling = asyncio.get_running_loop().create_future()
        try:
            reader, writer = await self.proxy.open_server()
            try:
                writer.write(struct.pack("!III", 12 + len(self.key), _CANCEL_REQUEST, self.pid) + self.key)
                await writer.drain()
                await reader.read()
            finally:
                writer.close()
        except OSError:
            logger.warning("the cancel request of backend %s did not reach the server", self.pid)
        finally:
            self.cancelling = None
            done.set_result(None)
            self._wake()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.proxy._sessions.pop(self.pid, None)
        self.writer.close()
        for client in list(self.clients):
            client.writer.close()
        self.clients.clear()
        self.holder = None
        self._wake()


class SessionProxy:
    """A proxy to the PostgreSQL server at ``server_host`` and ``server_port`` on which clients share sessions.

    ``server_host`` is a host name, an IP address or the directory of the server's Unix socket (an absolute path);
    empty means the Unix socket in ``/run/postgresql``, ``/var/run/postgresql`` or ``/tmp``, the first that exists, as
    libpq looks for it. Clients connect to `host` (a directory: the Unix socket's) and `port`. `start()` starts the
    proxy's thread; `close()` stops it and ends every session. ``batch_timeout`` (`BATCH_TIMEOUT`; ``None`` for no
    limit) bounds how long a client waits for a turn held by an open batch (`TurnHeldError`).
    """

    def __init__(
        self,
        server_host: str = "",
        server_port: int | str | None = None,
        *,
        batch_timeout: float | None = BATCH_TIMEOUT,
    ) -> None:
        self.server_host = server_host or ""
        self.batch_timeout = batch_timeout
        self.server_port = int(server_port or 5432)
        self.host = ""
        self.port = _SOCKET_PORT
        self._sessions: dict[int, _Session] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"<SessionProxy {self.host!r} to {self.server_host or 'the local socket'}:{self.server_port}>"

    @property
    def running(self) -> bool:
        """Whether the proxy accepts connections."""
        return self._server is not None and self._loop is not None and not self._loop.is_closed()

    def has_session(self, pid: int | None) -> bool:
        """Whether a session of the server process ``pid`` is open on the proxy. Callable from any thread."""
        return pid is not None and pid in self._sessions

    def start(self) -> SessionProxy:
        """Start listening; returns once the socket accepts connections. A second call does nothing."""
        with self._lock:
            if self._thread is not None:
                return self
            _remove_stale_directories()
            self.host = tempfile.mkdtemp(prefix=f"{_DIRECTORY_PREFIX}pid{os.getpid()}-")
            ready = threading.Event()
            failed: list[BaseException] = []
            self._thread = threading.Thread(target=self._run, args=(ready, failed), name="adorm-pgproxy", daemon=True)
            self._thread.start()
            ready.wait()
            if failed:
                self._thread = None
                shutil.rmtree(self.host, ignore_errors=True)
                raise failed[0]
            return self

    def _run(self, ready: threading.Event, failed: list[BaseException]) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            path = os.path.join(self.host, f".s.PGSQL.{self.port}")
            self._server = loop.run_until_complete(asyncio.start_unix_server(self._accept, path=path))
        except BaseException as exc:  # noqa: BLE001 - reported to start()
            failed.append(exc)
            ready.set()
            loop.close()
            return
        ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def close(self) -> None:
        """Stop listening, end every session and remove the socket's directory."""
        with self._lock:
            loop, thread = self._loop, self._thread
            if thread is None or loop is None:
                return
            self._thread = None

            async def stop() -> None:
                if self._server is not None:
                    self._server.close()
                for session in list(self._sessions.values()):
                    session.close()
                await asyncio.sleep(0)
                loop.stop()

            if not loop.is_closed():
                asyncio.run_coroutine_threadsafe(stop(), loop)
                thread.join(5)
            self._server = None
            shutil.rmtree(self.host, ignore_errors=True)

    async def open_server(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """A new connection to the server."""
        host = self.server_host
        if not host:
            host = next(
                (d for d in ("/run/postgresql", "/var/run/postgresql", "/tmp") if os.path.isdir(d)),  # noqa: S108
                "/tmp",  # noqa: S108 - libpq's default socket directory
            )
        if host.startswith("/"):
            return await asyncio.open_unix_connection(os.path.join(host, f".s.PGSQL.{self.server_port}"))
        return await asyncio.open_connection(host, self.server_port)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                length = struct.unpack("!I", await reader.readexactly(4))[0]
                body = await reader.readexactly(length - 4)
                code = struct.unpack_from("!I", body)[0]
                if code in (_SSL_REQUEST, _GSSENC_REQUEST):
                    writer.write(b"N")
                    await writer.drain()
                    continue
                break
            if code == _CANCEL_REQUEST:
                await self._cancel(body[4:])
                return
            parameters = _startup_parameters(body[4:])
            attach = parameters.pop(ATTACH_PARAMETER, None)
            application = parameters.get("application_name", "")
            if attach is None:
                await self._own(reader, writer, _startup_packet(code, parameters), application)
            else:
                await self._attach(reader, writer, attach, application)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception:
            logger.exception("serving a client of %r failed", self)
        finally:
            writer.close()

    async def _own(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, startup: bytes, application: str
    ) -> None:
        try:
            server_reader, server_writer = await self.open_server()
        except OSError as exc:
            writer.write(_error("08001", f"the adorm test proxy could not reach the server: {exc}"))
            await writer.drain()
            return
        session = _Session(self, server_reader, server_writer)
        try:
            server_writer.write(startup)
            await server_writer.drain()
            while True:
                kind, data = await _read_message(server_reader)
                if kind != ord("Z"):
                    writer.write(data)  # ReadyForQuery follows the session's registration
                if kind == ord("S"):
                    session.parameters[data[5:].split(b"\x00", 1)[0]] = data
                elif kind == ord("K"):
                    session.pid = struct.unpack_from("!I", data, 5)[0]
                    session.key = data[9:]
                elif kind == ord("E"):
                    await writer.drain()
                    session.close()
                    return
                elif kind == ord("Z"):
                    session.status = data[5:6]
                    break
                elif kind == ord("R") and struct.unpack_from("!I", data, 5)[0] in _AUTH_ANSWERED:
                    await writer.drain()
                    _kind, answer = await _read_message(reader)
                    server_writer.write(answer)
                    await server_writer.drain()
        except BaseException:
            session.close()
            raise
        owner = _Client(writer, session.key, owner=True, application=application)
        session.clients.append(owner)
        self._sessions[session.pid] = session
        pump = None
        try:
            writer.write(data)
            await writer.drain()
            pump = asyncio.create_task(session.pump())
            await session.serve(owner, reader)
        finally:
            session.close()
            if pump is not None:
                await pump

    async def _attach(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, attach: str, application: str
    ) -> None:
        try:
            session = self._sessions[int(attach)]
        except (KeyError, ValueError):
            writer.write(_error("08004", f"the adorm test proxy has no session of backend {attach} to attach to"))
            await writer.drain()
            return
        key = secrets.token_bytes(len(session.key) or 4)
        while key == session.key or session.client_by_key(key) is not None:
            key = secrets.token_bytes(len(key))
        client = _Client(writer, key, owner=False, application=application)
        writer.write(
            _message(b"R", struct.pack("!I", 0))
            + b"".join(session.parameters.values())
            + _message(b"K", struct.pack("!I", session.pid) + key)
            + _message(b"Z", session.status)
        )
        await writer.drain()
        session.clients.append(client)
        await session.serve(client, reader)

    async def _cancel(self, body: bytes) -> None:
        pid = struct.unpack_from("!I", body)[0]
        key = body[4:]
        session = self._sessions.get(pid)
        if session is None:
            return
        client = session.client_by_key(key)
        if client is not None and session.holder is client:
            await session.cancel()


_proxies: dict[tuple[str, int], SessionProxy] = {}
_proxies_lock = threading.Lock()
_pid = os.getpid()


def session_proxy(server_host: str, server_port: int | str | None) -> SessionProxy:
    """The running `SessionProxy` of this process to the server at ``server_host`` and ``server_port``; started on the
    first call. A process forked from one with proxies starts proxies of its own."""
    global _pid
    key = (server_host or "", int(server_port or 5432))
    with _proxies_lock:
        if os.getpid() != _pid:
            _pid = os.getpid()
            _proxies.clear()
        proxy = _proxies.get(key)
        if proxy is None or not proxy.running:
            proxy = _proxies[key] = SessionProxy(*key).start()
        return proxy


def proxy_at(host: str | None) -> SessionProxy | None:
    """The running `SessionProxy` of this process whose socket directory is ``host``, if any."""
    with _proxies_lock:
        if os.getpid() != _pid:
            return None
        return next((proxy for proxy in _proxies.values() if proxy.host == host and proxy.running), None)


@atexit.register
def _close_proxies() -> None:
    if os.getpid() != _pid:
        return
    for proxy in list(_proxies.values()):
        with contextlib.suppress(Exception):
            proxy.close()
    _proxies.clear()
