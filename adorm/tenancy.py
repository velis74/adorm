"""Schema per tenant: each tenant's tables in a PostgreSQL schema of its own, the shared tables in ``public``.

`SchemaTenancy` names a tenant's session after its schema, gives the session's slots the tenant's search path through
the profile's ``on_acquire`` hook and refuses operations on tenant tables without a tenant through its
``check_operation`` hook.
"""

from __future__ import annotations

import asyncio

from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TYPE_CHECKING, TypeVar

from adorm.exceptions import ProgrammingError
from adorm.executor.options import option_overrides, SEARCH_PATH_OPTION, session_connection_options
from adorm.executor.sessions import create_session, current_session, Session
from adorm.executor.transactions import active_transaction
from adorm.query.query import check_schema_name

if TYPE_CHECKING:
    from adorm.operations import Operation

__all__ = ["SchemaTenancy", "TenancyError", "TenantError"]

T = TypeVar("T")

_in_transaction: ContextVar[tuple[tuple[str, str], str] | None] = ContextVar(
    "adorm_tenant_in_transaction", default=None
)


class TenancyError(ProgrammingError):
    """An operation on a tenant table without a tenant schema, or a change of tenant the active transaction forbids."""


class TenantError(Exception):
    """The exception ``error`` that ``fn`` raised for the tenant schema ``schema`` in `SchemaTenancy.for_each()`; it is
    also the ``__cause__``."""

    def __init__(self, schema: str, error: BaseException) -> None:
        super().__init__(f"tenant {schema!r}: {type(error).__name__}: {error}")
        self.schema = schema
        self.error = error
        self.__cause__ = error


class SchemaTenancy:
    """Tenant schemas on the connection profile ``profile``.

    The session of the tenant schema ``s`` is ``(profile, session_prefix + s)``; its slots run with the search path
    ``s`` followed by ``shared_schemas``. Other sessions keep the profile's search path. ``tenant_models`` names the
    models whose tables each tenant schema holds: model labels (``"app_label.Model"``, its automatic many-to-many
    through tables included) and app labels (all models of the app), compared case-insensitively, or a function
    ``tenant_models(label) -> bool`` that receives every label an operation reads through the search path. Models it
    does not name are shared.

    The profile takes the hooks `on_acquire` and `check_operation` (and `content_types_key` when each tenant schema
    has its own content types). Raises ``ValueError`` for an empty ``profile`` or ``session_prefix`` or a shared schema
    that is not a schema name.
    """

    def __init__(
        self,
        *,
        profile: str = "default",
        session_prefix: str = "tenant:",
        tenant_models: Iterable[str] | Callable[[str], bool] = (),
        shared_schemas: Iterable[str] = ("public",),
    ) -> None:
        if not isinstance(profile, str) or not profile:
            raise ValueError(f"profile is a non-empty string, not {profile!r}")
        if not isinstance(session_prefix, str) or not session_prefix:
            raise ValueError(f"session_prefix is a non-empty string, not {session_prefix!r}")
        if isinstance(shared_schemas, str):
            raise TypeError("shared_schemas is an iterable of schema names, not a string")
        self.profile = profile
        self.session_prefix = session_prefix
        self.shared_schemas = tuple(check_schema_name(schema) for schema in shared_schemas)
        if callable(tenant_models):
            self._is_tenant_label = tenant_models
        elif isinstance(tenant_models, str):
            raise TypeError("tenant_models is an iterable of model and app labels or a function, not a string")
        else:
            labels = frozenset(label.lower() for label in tenant_models)
            self._is_tenant_label = lambda label: _named(label.lower(), labels)

    # Sessions

    def session(self, schema: str) -> Session:
        """The session of the tenant schema ``schema``; raises ``ValueError`` when ``schema`` is not a schema name."""
        return create_session(self.profile, self.session_prefix + check_schema_name(schema))

    def session_schema(self, session: Session) -> str | None:
        """The tenant schema of ``session``; ``None`` for a session that is not a tenant's."""
        if session.using != self.profile or not session.session_name.startswith(self.session_prefix):
            return None
        return session.session_name.removeprefix(self.session_prefix) or None

    def current_schema(self, session: Session | None = None) -> str | None:
        """The tenant schema operations of ``session`` (default: the current session) read through the search path:
        that of a `use_in_transaction()` block for the session, else the session's own; ``None`` without one."""
        session = current_session() if session is None else session
        scoped = _in_transaction.get()
        if scoped is not None and scoped[0] == session.key:
            return scoped[1]
        return self.session_schema(session)

    @contextmanager
    def use(self, schema: str) -> Iterator[Session]:
        """Make the session of ``schema`` the current session for the ``with`` block (a synchronous ``with``); its
        operations in the block run with the search path ``schema`` followed by the shared schemas, also inside a
        `use_in_transaction()` block of that session or a `connection_options()` block. Raises `TenancyError` when the
        current session is another one and has an active transaction: that transaction's operations would leave
        it."""
        session = self.session(schema)
        current = current_session()
        if current is not session and active_transaction(current) is not None:
            raise TenancyError(
                f"session {current.key} has an active transaction; tenant {schema!r} needs its own session"
            )
        scoped = _in_transaction.get()
        token = _in_transaction.set(None) if scoped is not None and scoped[0] == session.key else None
        try:
            with session.activate(), session_connection_options(session, search_path=self._search_path(schema)):
                yield session
        finally:
            if token is not None:
                _in_transaction.reset(token)

    @contextmanager
    def use_in_transaction(self, schema: str) -> Iterator[None]:
        """Run the current session's operations of the ``with`` block in ``schema`` inside its active transaction: the
        session stays, its search path is ``schema`` followed by the shared schemas (``SET LOCAL``; other sessions
        keep theirs), and `check_operation` allows tenant models. Blocks of several schemas are so part of one
        transaction. Raises `TenancyError` without an active transaction and ``ValueError`` when ``schema`` is not a
        schema name."""
        check_schema_name(schema)
        current = current_session()
        if active_transaction(current) is None:
            raise TenancyError(f"use_in_transaction({schema!r}) needs an active transaction of session {current.key}")
        token = _in_transaction.set((current.key, schema))
        try:
            with session_connection_options(current, search_path=self._search_path(schema)):
                yield
        finally:
            _in_transaction.reset(token)

    def _search_path(self, schema: str) -> tuple[str, ...]:
        return (schema, *self.shared_schemas)

    # Profile hooks

    def on_acquire(self, connection: Any, profile: Any, session: Session) -> Mapping[str, Any] | None:  # noqa: ARG002 - the hook's signature
        """The profile's ``on_acquire`` hook: the search path of a tenant's session, ``None`` for another session."""
        schema = self.session_schema(session)
        return None if schema is None else {SEARCH_PATH_OPTION: self._search_path(schema)}

    def content_types_key(self, profile: Any, session: Session) -> Hashable:  # noqa: ARG002 - the hook's signature
        """The profile's ``content_types_key`` hook: `current_schema()` of ``session``."""
        return self.current_schema(session)

    def check_operation(self, operation: Operation, session: Session) -> None:
        """The profile's ``check_operation`` hook: without a tenant schema (`current_schema()`) it raises `TenancyError`
        for an operation that reads or writes a tenant model's table through the search path, or whose tables adorm
        cannot know (`Operation.unqualified_models` is ``None``). With one it raises `TenancyError` when the session's
        options or a block set a search path for ``session`` (`option_overrides()`) other than that schema followed
        by the shared schemas."""
        schema = self.current_schema(session)
        if schema is not None:
            overrides = option_overrides(session)
            if SEARCH_PATH_OPTION in overrides and overrides[SEARCH_PATH_OPTION] != self._search_path(schema):
                raise TenancyError(
                    f"{operation.kind} of tenant {schema!r} would run with the search path "
                    f"{overrides[SEARCH_PATH_OPTION]!r}"
                )
            return
        labels = operation.unqualified_models
        if labels is None:
            raise TenancyError(f"{operation.kind} of session {session.key} needs a tenant: its tables are unknown")
        tenant = sorted(label for label in labels if self._is_tenant_label(label))
        if tenant:
            raise TenancyError(
                f"{operation.kind} of {', '.join(tenant)} needs a tenant; session {session.key} has none"
            )

    # Every tenant

    async def for_each(
        self,
        schemas: Iterable[str],
        fn: Callable[[str], Awaitable[T]],
        *,
        concurrency: int = 4,
        abort_on: tuple[type[BaseException], ...] = (),
    ) -> dict[str, T]:
        """Await ``fn(schema)`` for every schema of ``schemas`` (duplicates once), each in a task of its own under
        `use()`, at most ``concurrency`` at a time; return the results by schema, in the order of ``schemas``.

        An exception ``fn`` raises for one schema does not stop the others: once all have run, an ``ExceptionGroup`` of
        a `TenantError` per failed schema, in the order of ``schemas``, is raised. An exception of ``abort_on`` or one
        that is not an ``Exception`` (cancellation) cancels the remaining schemas and propagates. Raises `TenancyError`
        when the current session has an active transaction, ``ValueError`` for ``concurrency`` below 1 or a schema
        that is not a schema name, before any ``fn`` runs."""
        if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
            raise ValueError(f"concurrency is an integer of at least 1, not {concurrency!r}")
        current = current_session()
        if active_transaction(current) is not None:
            raise TenancyError(f"for_each() in an active transaction of session {current.key}")
        if isinstance(schemas, str):
            raise TypeError("schemas is an iterable of schema names, not a string")
        ordered = [check_schema_name(schema) for schema in dict.fromkeys(schemas)]
        results: dict[str, T] = {}
        errors: dict[str, TenantError] = {}
        semaphore = asyncio.Semaphore(concurrency)
        aborted = False

        async def run(schema: str) -> None:
            nonlocal aborted
            async with semaphore:
                if aborted:  # a waiting task can take the semaphore before the abort cancels it
                    return
                try:
                    with self.use(schema):
                        results[schema] = await fn(schema)
                except abort_on:
                    aborted = True
                    raise
                except Exception as exc:
                    errors[schema] = TenantError(schema, exc)
                except BaseException:
                    aborted = True
                    raise

        tasks = [asyncio.create_task(run(schema)) for schema in ordered]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if errors:
            raise ExceptionGroup(
                f"for_each(): {len(errors)} of {len(ordered)} tenants failed",
                [errors[schema] for schema in ordered if schema in errors],
            )
        return {schema: results[schema] for schema in ordered}

    def __repr__(self) -> str:
        return f"SchemaTenancy(profile={self.profile!r}, session_prefix={self.session_prefix!r})"


def _named(label: str, labels: frozenset[str]) -> bool:
    """Whether ``labels`` (lower-case model and app labels) names the model ``label`` (lower-case), its app, or, for
    an automatic many-to-many through table ``app.model_field``, the model that declares the field."""
    app, _, model = label.partition(".")
    if label in labels or app in labels:
        return True
    owner, sep, _ = model.partition("_")
    return bool(sep) and f"{app}.{owner}" in labels
