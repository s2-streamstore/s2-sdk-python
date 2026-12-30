import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Self
from urllib.parse import quote

from google.protobuf.message import DecodeError

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk import _types as types
from s2_sdk._append_session import AppendSession
from s2_sdk._batching import validate_batching, validate_fencing_token
from s2_sdk._client import ConnectionPool, HttpClient, Response
from s2_sdk._exceptions import (
    ProtocolError,
    ServerError,
    ValidationError,
    fallible,
    read_only,
)
from s2_sdk._mappers import (
    access_token_info_from_json,
    access_token_info_to_json,
    append_input_to_proto,
    basin_config_from_json,
    basin_config_to_json,
    basin_info_from_json,
    basin_reconfiguration_to_json,
    ensured_basin_info_from_json_and_headers,
    ensured_stream_info_from_json_and_headers,
    location_info_from_json,
    metric_set_from_json,
    network_policy_info_from_json,
    network_policy_to_json,
    read_batch_from_proto,
    read_params,
    stream_config_from_json,
    stream_config_header,
    stream_config_to_json,
    stream_info_from_json,
    stream_reconfiguration_to_json,
    tail_from_json,
    validated_append_ack,
)
from s2_sdk._producer import Producer
from s2_sdk._read_session import ReadBatchSession, ReadSession
from s2_sdk._retrier import (
    Retrier,
    definite_retry_on,
    http_retry_on,
    is_safe_to_retry_unary,
)
from s2_sdk._timing import AppendTimer, notify_callback, seq_num_ranges
from s2_sdk._types import (
    _S2_ENCRYPTION_KEY_HEADER,
    _S2_STREAM_CONFIG_HEADER,
    ONE_MIB,
    UNSET,
    Compression,
    Endpoints,
    ReadTimingEvent,
    Retry,
    Timeout,
    Timing,
    _UnsetType,
)
from s2_sdk._validators import (
    encryption_key_header,
    validate_access_token,
    validate_access_token_id,
    validate_append_input_and_meter,
    validate_basin,
    validate_compression,
    validate_endpoints,
    validate_location,
    validate_max_unacked,
    validate_read_retry_policy,
    validate_retry,
    validate_stream,
    validate_timeout,
    validate_timing,
)


class S2:
    """Client for S2, an API for unlimited, durable, real-time streams.

    Works with both the `cloud <https://s2.dev/docs/intro>`_ and
    `open source, self-hosted <https://s2.dev/docs/s2-lite>`_ versions.

    Args:
        access_token: Access token for authenticating with S2.
        endpoints: S2 endpoints. If ``None``, defaults to public cloud
            endpoints. See :class:`Endpoints`.
        timeout: Timeout configuration. If ``None``, default values are
            used. See :class:`Timeout`.
        retry: Retry configuration. If ``None``, default values are
            used. See :class:`Retry`.
        compression: Compression algorithm for requests and responses.
            Defaults to ``NONE``. See :class:`Compression`.
        timing: Optional timing callback configuration. See :class:`Timing`.

    Tip:
        Use as an async context manager to ensure connections are closed::

            async with S2(token) as s2:
                ...

    Warning:
        If not using a context manager, call :meth:`close` when done.
    """

    __slots__ = (
        "_account_client",
        "_auth_header",
        "_basin_clients",
        "_compression",
        "_endpoints",
        "_pool",
        "_request_timeout",
        "_retry",
        "_timing",
        "_retrier",
        "_definite_retrier",
    )

    @fallible
    def __init__(
        self,
        access_token: str,
        *,
        endpoints: Endpoints | None = None,
        timeout: Timeout | None = None,
        retry: Retry | None = None,
        compression: Compression = Compression.NONE,
        timing: Timing | None = None,
    ) -> None:
        if endpoints is None:
            endpoints = Endpoints.default()
        if timeout is None:
            timeout = Timeout()
        if retry is None:
            retry = Retry()
        if timing is None:
            timing = Timing()
        access_token = validate_access_token(access_token)
        validate_endpoints(endpoints)
        validate_timeout(timeout)
        validate_retry(retry)
        validate_compression(compression)
        validate_timing(timing)
        retry = replace(retry)
        timing = replace(timing)
        self._endpoints = endpoints
        self._retry = retry
        self._compression = compression
        self._timing = timing
        self._auth_header = ("authorization", f"Bearer {access_token}")
        self._pool = ConnectionPool(
            connect_timeout=timeout.connection.total_seconds(),
        )
        self._request_timeout = timeout.request.total_seconds()
        self._account_client = HttpClient(
            pool=self._pool,
            base_url=endpoints._account_url(),
            request_timeout=self._request_timeout,
            headers={self._auth_header[0]: self._auth_header[1]},
            compression=compression,
        )
        self._basin_clients: dict[str, HttpClient] = {}
        self._retrier = Retrier(
            should_retry_on=http_retry_on,
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=self._pool,
        )
        self._definite_retrier = Retrier(
            should_retry_on=definite_retry_on,
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=self._pool,
        )

    @classmethod
    @fallible
    def from_env(
        cls,
        *,
        timeout: Timeout | None = None,
        retry: Retry | None = None,
        compression: Compression = Compression.NONE,
        timing: Timing | None = None,
    ) -> Self:
        """Construct a client from the environment.

        Reads the access token from ``S2_ACCESS_TOKEN``, and the endpoints from
        ``S2_ACCOUNT_ENDPOINT`` and ``S2_BASIN_ENDPOINT``. The endpoint variables
        must be set together; when neither is set, the public cloud endpoints
        are used. An empty endpoint variable counts as unset.
        """
        access_token = os.getenv("S2_ACCESS_TOKEN")
        if access_token is None:
            raise ValidationError("S2_ACCESS_TOKEN is not set")
        return cls(
            access_token,
            endpoints=Endpoints._from_env(),
            timeout=timeout,
            retry=retry,
            compression=compression,
            timing=timing,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.close()

    def __repr__(self) -> str:
        return f"S2(endpoints={self._endpoints!r})"

    def __getitem__(self, name: str) -> "S2Basin":
        return self.basin(name)

    async def close(self) -> None:
        """Close the client.

        Sessions opened from it are aborted, calls in flight fail with
        :class:`AbortedError`, and its connections are closed. Afterwards, every
        call on the client or its basins and streams fails with
        :class:`ClientClosedError`. Closing again has no effect.
        """
        await self._pool.close()

    @classmethod
    def _from_parts(
        cls,
        *,
        pool: ConnectionPool,
        endpoints: Endpoints,
        request_timeout: float,
        auth_header: tuple[str, str],
        retry: Retry,
        compression: Compression,
        timing: Timing,
        account_client: HttpClient | None = None,
        basin_clients: dict[str, HttpClient] | None = None,
    ) -> Self:
        obj = cls.__new__(cls)
        obj._endpoints = endpoints
        obj._retry = retry
        obj._compression = compression
        obj._timing = timing
        obj._auth_header = auth_header
        obj._pool = pool
        obj._request_timeout = request_timeout
        obj._account_client = (
            account_client
            if account_client is not None
            else HttpClient(
                pool=pool,
                base_url=endpoints._account_url(),
                request_timeout=request_timeout,
                headers={auth_header[0]: auth_header[1]},
                compression=compression,
            )
        )
        obj._basin_clients = {} if basin_clients is None else basin_clients
        obj._retrier = Retrier(
            should_retry_on=http_retry_on,
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=pool,
        )
        obj._definite_retrier = Retrier(
            should_retry_on=definite_retry_on,
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=pool,
        )
        return obj

    @fallible
    def with_access_token(self, access_token: str) -> Self:
        """Derive a client that authenticates with a different access token.

        The derived client shares this client's connection pool and :meth:`close`
        lifecycle, and inherits all other settings.
        """
        access_token = validate_access_token(access_token)
        return self._from_parts(
            pool=self._pool,
            endpoints=self._endpoints,
            request_timeout=self._request_timeout,
            auth_header=("authorization", f"Bearer {access_token}"),
            retry=self._retry,
            compression=self._compression,
            timing=self._timing,
        )

    @fallible
    def with_retry(
        self,
        *,
        max_attempts: int | Literal[_UnsetType.UNSET] = UNSET,
        min_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
        max_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
        append_retry_policy: types.AppendRetryPolicy
        | Literal[_UnsetType.UNSET] = UNSET,
        on_retry: Callable[[types.RetryEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
    ) -> Self:
        """Derive a client with overridden retry settings.

        Fields left as ``UNSET`` are inherited from this client. The derived
        client shares this client's connection pool and :meth:`close` lifecycle.
        """
        retry = _derive_retry(
            self._retry,
            max_attempts=max_attempts,
            min_base_delay=min_base_delay,
            max_base_delay=max_base_delay,
            append_retry_policy=append_retry_policy,
            on_retry=on_retry,
        )
        return self._from_parts(
            pool=self._pool,
            endpoints=self._endpoints,
            request_timeout=self._request_timeout,
            auth_header=self._auth_header,
            retry=retry,
            compression=self._compression,
            timing=self._timing,
            account_client=self._account_client,
            basin_clients=self._basin_clients,
        )

    @fallible
    def with_timing(
        self,
        *,
        on_append: Callable[[types.AppendTimingEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
        on_read: Callable[[types.ReadTimingEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
    ) -> Self:
        """Derive a client with overridden timing callbacks.

        Callbacks left as ``UNSET`` are inherited from this client; passing a
        function replaces any inherited callback, and passing ``None`` disables
        it. The derived client shares this client's connection pool and
        :meth:`close` lifecycle.
        """
        timing = _derive_timing(
            self._timing,
            on_append=on_append,
            on_read=on_read,
        )
        return self._from_parts(
            pool=self._pool,
            endpoints=self._endpoints,
            request_timeout=self._request_timeout,
            auth_header=self._auth_header,
            retry=self._retry,
            compression=self._compression,
            timing=timing,
            account_client=self._account_client,
            basin_clients=self._basin_clients,
        )

    def _make_basin_client(self, name: str, auth_header: tuple[str, str]) -> HttpClient:
        headers = {auth_header[0]: auth_header[1]}
        if self._endpoints._is_direct_basin():
            headers["s2-basin"] = name
        return HttpClient(
            pool=self._pool,
            base_url=self._endpoints._basin_url(name),
            request_timeout=self._request_timeout,
            headers=headers,
            compression=self._compression,
            basin=name,
        )

    def _get_basin_client(self, name: str) -> HttpClient:
        if name not in self._basin_clients:
            self._basin_clients[name] = self._make_basin_client(name, self._auth_header)
        return self._basin_clients[name]

    @fallible(basin_arg=(1, "name"))
    async def create_basin(
        self,
        name: str,
        *,
        config: types.BasinConfig | None = None,
        location: str | None = None,
    ) -> types.BasinInfo:
        """Create a basin.

        Args:
            name: Name of the basin.
            config: Configuration for the basin.
            location: Logical location for the basin. If ``None``, the service
                uses the account's default location. The location is fixed for
                the lifetime of the basin. Use :meth:`list_locations` or
                :meth:`get_default_location` to discover valid values.

        Returns:
            Information about the created basin.

        Note:
            ``name`` must be globally unique, 8--48 characters, comprising lowercase
            letters, numbers, and hyphens. It cannot begin or end with a hyphen.
        """
        validate_basin(name)
        if location is not None:
            validate_location(location)
        json: dict[str, Any] = {"basin": name}
        if config is not None:
            json["config"] = basin_config_to_json(config)
        if location is not None:
            json["location"] = location

        return await self._retrier(
            self._account_client.unary_request,
            "POST",
            "/v1/basins",
            json=json,
            headers={"s2-request-token": _s2_request_token()},
            _parse=lambda r: basin_info_from_json(r.json()),
        )

    @fallible(basin_arg=(1, "name"))
    async def ensure_basin(
        self,
        name: str,
        *,
        config: types.BasinConfig | None = None,
        location: str | None = None,
    ) -> types.EnsuredBasinInfo:
        """Ensure a basin.

        If the basin doesn’t exist, creates the basin with specified configuration.

        If the basin already exists:

        - Its configuration is updated to the specified configuration, if different.
        - Its configuration is unchanged, if the specified configuration is same.

        Args:
            name: Name of the basin.
            config: Configuration for the basin.
            location: Logical location for the basin. If ``None`` when
                creating, the service uses the account's default location. The
                location is fixed for the lifetime of the basin.

        Returns:
            Information about the ensured basin.

        Note:
            ``name`` must be globally unique, 8--48 characters, comprising lowercase
            letters, numbers, and hyphens. It cannot begin or end with a hyphen.
        """
        validate_basin(name)
        json: dict[str, Any] | None = None
        if location is not None:
            validate_location(location)
        if config is not None or location is not None:
            json = {}
            if config is not None:
                json["config"] = basin_config_to_json(config)
            if location is not None:
                json["location"] = location
        return await self._retrier(
            self._account_client.unary_request,
            "PUT",
            _basin_path(name),
            json=json,
            _parse=lambda r: ensured_basin_info_from_json_and_headers(
                r.json(), r.status_code, r.headers
            ),
        )

    @fallible(basin_arg=(1, "name"))
    def basin(
        self,
        name: str,
        *,
        access_token: str | None = None,
    ) -> "S2Basin":
        """Get an :class:`S2Basin` for performing basin-level operations.

        Args:
            name: Name of the basin.
            access_token: Access token override for this basin handle and any
                streams derived from it. Defaults to this client's token.

        Returns:
            An :class:`S2Basin` bound to the given basin name.

        Tip:
            Also available via subscript: ``s2["my-basin"]``.
        """
        name = validate_basin(name)
        if access_token is None:
            client = self._get_basin_client(name)
        else:
            token = validate_access_token(access_token)
            client = self._make_basin_client(name, ("authorization", f"Bearer {token}"))
        return S2Basin(
            name,
            client,
            retry=self._retry,
            compression=self._compression,
            timing=self._timing,
        )

    @read_only
    @fallible
    async def list_basins(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
        limit: int = 1000,
    ) -> types.Page[types.BasinInfo]:
        """List a page of basins.

        Args:
            prefix: Filter to basins whose name starts with this prefix.
            start_after: List basins whose name is lexicographically after this value.
            limit: Maximum number of basins to return per page. Capped at 1000.

        Returns:
            A page of :class:`BasinInfo`.

        Tip:
            See :meth:`list_all_basins` for automatic pagination.
        """
        types._check_int("limit", limit)
        params: dict[str, Any] = {}
        if prefix:
            params["prefix"] = prefix
        if start_after:
            params["start_after"] = start_after
        if limit != 1000:
            params["limit"] = limit

        def parse_page(r: Response) -> types.Page[types.BasinInfo]:
            data = r.json()
            items = [basin_info_from_json(b) for b in data["basins"]]
            return _make_page(items, data["has_more"])

        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            "/v1/basins",
            params=params,
            _parse=parse_page,
        )

    @read_only
    @fallible
    async def list_all_basins(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
        include_deleted: bool = False,
    ) -> AsyncIterator[types.BasinInfo]:
        """List all basins, paginating automatically.

        Args:
            prefix: Filter to basins whose name starts with this prefix.
            start_after: List basins whose name is lexicographically after this value.
            include_deleted: Include basins that are being deleted.

        Yields:
            :class:`BasinInfo` for each basin.
        """
        while True:
            page = await self.list_basins(prefix=prefix, start_after=start_after)
            last = page.items[-1].name if page.items else None
            _check_page(last, page.has_more, start_after)
            for info in page.items:
                if not include_deleted and info.deleted_at is not None:
                    continue
                yield info
            if not page.has_more:
                break
            assert last is not None
            start_after = last

    @read_only
    @fallible
    async def list_locations(self) -> list[types.LocationInfo]:
        """List locations available to the account.

        Returns:
            Locations available to the account.
        """
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            "/v1/locations",
            _parse=lambda r: [location_info_from_json(loc) for loc in r.json()],
        )

    @read_only
    @fallible
    async def get_default_location(self) -> types.LocationInfo:
        """Get the account's default location.

        Returns:
            The account's default location.
        """
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            "/v1/locations/default",
            _parse=lambda r: location_info_from_json(r.json()),
        )

    @fallible
    async def set_default_location(self, location: str) -> types.LocationInfo:
        """Set the account's default location.

        Args:
            location: Location name.

        Returns:
            The account's updated default location.
        """
        validate_location(location)
        return await self._retrier(
            self._account_client.unary_request,
            "PUT",
            "/v1/locations/default",
            json=location,
            _parse=lambda r: location_info_from_json(r.json()),
        )

    @fallible(basin_arg=(1, "name"))
    async def delete_basin(self, name: str) -> None:
        """Delete a basin. Succeeds if the basin does not exist.

        Args:
            name: Name of the basin to delete.

        Note:
            Basin deletion is asynchronous and may take several minutes to complete.
        """
        validate_basin(name)
        await _ensure_deleted(
            self._retrier(
                self._account_client.unary_request, "DELETE", _basin_path(name)
            ),
            "basin_not_found",
        )

    @read_only
    @fallible(basin_arg=(1, "name"))
    async def get_basin_config(self, name: str) -> types.BasinConfig:
        """Get basin configuration.

        Args:
            name: Name of the basin.

        Returns:
            Current configuration of the basin.
        """
        validate_basin(name)
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            _basin_path(name),
            _parse=lambda r: basin_config_from_json(r.json()),
        )

    @fallible(basin_arg=(1, "name"))
    async def reconfigure_basin(
        self,
        name: str,
        *,
        config: types.BasinReconfiguration,
    ) -> types.BasinConfig:
        """Reconfigure a basin.

        Args:
            name: Name of the basin.
            config: Partial update. Omitted fields (``UNSET``) are left
                unchanged; ``None`` resets a field to the server's default.

        Returns:
            Updated basin configuration.

        Note:
            Modifying ``default_stream_config`` only affects newly created streams.
        """
        validate_basin(name)
        json = basin_reconfiguration_to_json(config)
        return await self._retrier(
            self._account_client.unary_request,
            "PATCH",
            _basin_path(name),
            json=json,
            _parse=lambda r: basin_config_from_json(r.json()),
        )

    @fallible
    async def issue_access_token(
        self,
        id: str,
        *,
        scope: types.AccessTokenScope,
        expires_at: datetime | None = None,
        auto_prefix_streams: bool = False,
        network_policy: str | None = None,
    ) -> str:
        """Issue an access token.

        Args:
            id: Unique identifier for the token (1--96 bytes, no NUL bytes).
            scope: Permissions scope for the token.
            expires_at: Optional expiration time.
            auto_prefix_streams: Automatically prefix stream names during
                creation and strip the prefix during listing.
            network_policy: Slug or full ``<slug>.<nonce>`` reference of a network
                policy to restrict the token by. A slug binds the token to the
                policy that currently holds it.

        Returns:
            The access token string.
        """
        validate_access_token_id(id)
        json = access_token_info_to_json(
            id, scope, auto_prefix_streams, expires_at, network_policy
        )
        return await self._definite_retrier(
            self._account_client.unary_request,
            "POST",
            "/v1/access-tokens",
            json=json,
            _parse=lambda r: r.json()["access_token"],
        )

    @read_only
    @fallible
    async def list_access_tokens(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
        limit: int = 1000,
    ) -> types.Page[types.AccessTokenInfo]:
        """List a page of access tokens.

        Args:
            prefix: Filter to tokens whose ID starts with this prefix.
                Must not contain NUL bytes.
            start_after: List tokens whose ID is lexicographically after this value.
                Must not contain NUL bytes.
            limit: Maximum number of tokens to return per page. Capped at 1000.

        Returns:
            A page of :class:`AccessTokenInfo`.

        Tip:
            See :meth:`list_all_access_tokens` for automatic pagination.
        """
        types._check_int("limit", limit)
        params: dict[str, Any] = {}
        if prefix:
            params["prefix"] = prefix
        if start_after:
            params["start_after"] = start_after
        if limit != 1000:
            params["limit"] = limit

        def parse_page(r: Response) -> types.Page[types.AccessTokenInfo]:
            data = r.json()
            items = [
                access_token_info_from_json(info) for info in data["access_tokens"]
            ]
            return _make_page(items, data["has_more"])

        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            "/v1/access-tokens",
            params=params,
            _parse=parse_page,
        )

    @read_only
    @fallible
    async def list_all_access_tokens(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
    ) -> AsyncIterator[types.AccessTokenInfo]:
        """List all access tokens, paginating automatically.

        Args:
            prefix: Filter to tokens whose ID starts with this prefix.
                Must not contain NUL bytes.
            start_after: List tokens whose ID is lexicographically after this value.
                Must not contain NUL bytes.

        Yields:
            :class:`AccessTokenInfo` for each token.
        """
        while True:
            page = await self.list_access_tokens(prefix=prefix, start_after=start_after)
            last = page.items[-1].id if page.items else None
            _check_page(last, page.has_more, start_after)
            for info in page.items:
                yield info
            if not page.has_more:
                break
            assert last is not None
            start_after = last

    @fallible
    async def revoke_access_token(self, id: str) -> None:
        """Revoke an access token.

        Args:
            id: Identifier of the token to revoke.
        """
        await _ensure_deleted(
            self._retrier(
                self._account_client.unary_request, "DELETE", _access_token_path(id)
            ),
            "access_token_not_found",
        )

    @read_only
    @fallible
    async def list_network_policies(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
        limit: int = 1000,
    ) -> types.Page[types.NetworkPolicyInfo]:
        """List a page of network policies.

        Args:
            prefix: Filter to policies whose slug starts with this prefix.
            start_after: List policies whose slug is lexicographically after this value.
            limit: Maximum number of policies to return per page. Capped at 1000.

        Returns:
            A page of :class:`NetworkPolicyInfo`.

        Tip:
            See :meth:`list_all_network_policies` for automatic pagination.
        """
        types._check_int("limit", limit)
        params: dict[str, Any] = {}
        if prefix:
            params["prefix"] = prefix
        if start_after:
            params["start_after"] = start_after
        if limit != 1000:
            params["limit"] = limit

        def parse_page(r: Response) -> types.Page[types.NetworkPolicyInfo]:
            data = r.json()
            items = [
                network_policy_info_from_json(info) for info in data["network_policies"]
            ]
            return _make_page(items, data["has_more"])

        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            "/v1/network-policies",
            params=params,
            _parse=parse_page,
        )

    @read_only
    @fallible
    async def list_all_network_policies(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
    ) -> AsyncIterator[types.NetworkPolicyInfo]:
        """List all network policies, paginating automatically.

        Args:
            prefix: Filter to policies whose slug starts with this prefix.
            start_after: List policies whose slug is lexicographically after this value.

        Yields:
            :class:`NetworkPolicyInfo` for each policy.
        """
        while True:
            page = await self.list_network_policies(
                prefix=prefix, start_after=start_after
            )
            last = page.items[-1].slug if page.items else None
            _check_page(last, page.has_more, start_after)
            for info in page.items:
                yield info
            if not page.has_more:
                break
            assert last is not None
            start_after = last

    @fallible
    async def create_network_policy(
        self,
        slug: str,
        *,
        policy: types.NetworkPolicy,
    ) -> types.NetworkPolicyInfo:
        """Create a network policy.

        A network policy restricts where an access token may be used from. Bind one
        when issuing a token with :meth:`issue_access_token`.

        Args:
            slug: Slug, unique to the account. Up to 96 characters of letters,
                digits, ``-`` and ``_``.
            policy: The restriction. Policies are immutable; create a new one to
                change it.

        Returns:
            Information about the created policy.
        """
        return await self._definite_retrier(
            self._account_client.unary_request,
            "POST",
            "/v1/network-policies",
            json={"slug": slug, "policy": network_policy_to_json(policy)},
            _parse=lambda r: network_policy_info_from_json(r.json()),
        )

    @read_only
    @fallible
    async def get_network_policy(self, id: str) -> types.NetworkPolicyInfo:
        """Get a network policy.

        Args:
            id: Slug, or full ``<slug>.<nonce>`` reference.
        """
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            _network_policy_path(id),
            _parse=lambda r: network_policy_info_from_json(r.json()),
        )

    @fallible
    async def delete_network_policy(self, id: str) -> None:
        """Delete a network policy. It must not be bound to any access token.

        Args:
            id: Slug, or full ``<slug>.<nonce>`` reference.
        """
        await _ensure_deleted(
            self._retrier(
                self._account_client.unary_request, "DELETE", _network_policy_path(id)
            ),
            "network_policy_not_found",
        )

    @read_only
    @fallible
    async def account_metrics(
        self,
        *,
        set: types.AccountMetricSet,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        interval: types.TimeseriesInterval | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> list[
        types.Scalar
        | types.Accumulation
        | types.Gauge
        | types.Label
        | types.RecordMetric
        | types.Unknown
    ]:
        """Get account metrics.

        ``estimated-billable-usage`` returns estimated USD by billing dimension
        and as a ``total`` series. Supports hour (default) and day intervals,
        aggregating finalized hours. Daily points may be partial.

        Args:
            set: Metric set to query.
            start: Start of the time range (epoch seconds).
            end: End of the time range (epoch seconds).
            interval: Accumulation interval for timeseries metrics.
            token_ids: Access token IDs to query (between 1 and 50, required for
                ``token-activity``).

        Returns:
            List of metric values.
        """
        if not isinstance(set, types.AccountMetricSet):
            raise ValidationError(
                f"set must be an AccountMetricSet enum value, got {set!r}"
            )
        params = _metrics_params(set.value, start, end, interval)
        if token_ids is not None:
            if isinstance(token_ids, (str, bytes)):
                raise ValidationError(
                    "token_ids must be a sequence of access token IDs"
                )
            ids = list(token_ids)
            if not (1 <= len(ids) <= 50):
                raise ValidationError(
                    f"token_ids must contain between 1 and 50 IDs, got {len(ids)}"
                )
            for tid in ids:
                validate_access_token_id(tid)
            params["token_id"] = ids
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            "/v1/metrics",
            params=params,
            _parse=lambda r: metric_set_from_json(r.json()),
        )

    @read_only
    @fallible(basin_arg=(1, "basin"))
    async def basin_metrics(
        self,
        basin: str,
        *,
        set: types.BasinMetricSet,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        interval: types.TimeseriesInterval | None = None,
    ) -> list[
        types.Scalar
        | types.Accumulation
        | types.Gauge
        | types.Label
        | types.RecordMetric
        | types.Unknown
    ]:
        """Get basin metrics.

        Args:
            basin: Name of the basin.
            set: Metric set to query.
            start: Start of the time range (epoch seconds).
            end: End of the time range (epoch seconds).
            interval: Accumulation interval for timeseries metrics.

        Returns:
            List of metric values.
        """
        validate_basin(basin)
        if not isinstance(set, types.BasinMetricSet):
            raise ValidationError(
                f"set must be a BasinMetricSet enum value, got {set!r}"
            )
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            f"/v1/metrics/{_encode_path_segment(basin)}",
            params=_metrics_params(set.value, start, end, interval),
            _parse=lambda r: metric_set_from_json(r.json()),
        )

    @read_only
    @fallible(basin_arg=(1, "basin"), stream_arg=(2, "stream"))
    async def stream_metrics(
        self,
        basin: str,
        stream: str,
        *,
        set: types.StreamMetricSet,
        start: datetime | int | None = None,
        end: datetime | int | None = None,
        interval: types.TimeseriesInterval | None = None,
    ) -> list[
        types.Scalar
        | types.Accumulation
        | types.Gauge
        | types.Label
        | types.RecordMetric
        | types.Unknown
    ]:
        """Get stream metrics.

        Args:
            basin: Name of the basin.
            stream: Name of the stream.
            set: Metric set to query.
            start: Start of the time range (epoch seconds).
            end: End of the time range (epoch seconds).
            interval: Accumulation interval for timeseries metrics.

        Returns:
            List of metric values.
        """
        validate_basin(basin)
        validate_stream(stream)
        if not isinstance(set, types.StreamMetricSet):
            raise ValidationError(
                f"set must be a StreamMetricSet enum value, got {set!r}"
            )
        return await self._retrier(
            self._account_client.unary_request,
            "GET",
            (
                f"/v1/metrics/{_encode_path_segment(basin)}"
                f"/{_encode_path_segment(stream)}"
            ),
            params=_metrics_params(set.value, start, end, interval),
            _parse=lambda r: metric_set_from_json(r.json()),
        )


class S2Basin:
    """
    Caution:
        Returned by :meth:`S2.basin`. Do not instantiate directly.
    """

    __slots__ = (
        "_name",
        "_client",
        "_compression",
        "_retry",
        "_timing",
        "_retrier",
    )

    @fallible
    def __init__(
        self,
        name: str,
        client: HttpClient,
        *,
        retry: Retry,
        compression: Compression,
        timing: Timing | None = None,
    ) -> None:
        if timing is None:
            timing = Timing()
        validate_retry(retry)
        validate_compression(compression)
        validate_timing(timing)
        self._name = name
        self._client = client
        self._retry = retry
        self._compression = compression
        self._timing = timing
        self._retrier = Retrier(
            should_retry_on=http_retry_on,
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=client._pool,
        )

    def __repr__(self) -> str:
        return f"S2Basin(name={self.name!r})"

    @property
    def _error_scope(self) -> tuple[str | None, str | None]:
        return self._name, None

    def __getitem__(self, name: str) -> "S2Stream":
        return self.stream(name)

    @property
    def name(self) -> str:
        """Basin name."""
        return self._name

    @fallible
    def with_access_token(self, access_token: str) -> "S2Basin":
        """Derive a basin handle that authenticates with a different access token.

        The derived handle shares the parent client's connection pool and close
        lifecycle, and inherits all other settings.
        """
        token = validate_access_token(access_token)
        return S2Basin(
            self._name,
            self._client._with_access_token(token),
            retry=self._retry,
            compression=self._compression,
            timing=self._timing,
        )

    @fallible
    def with_retry(
        self,
        *,
        max_attempts: int | Literal[_UnsetType.UNSET] = UNSET,
        min_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
        max_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
        append_retry_policy: types.AppendRetryPolicy
        | Literal[_UnsetType.UNSET] = UNSET,
        on_retry: Callable[[types.RetryEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
    ) -> "S2Basin":
        """Derive a basin handle with overridden retry settings.

        Fields left as ``UNSET`` are inherited from this handle. The derived
        handle shares the parent client's connection pool and close lifecycle.
        """
        retry = _derive_retry(
            self._retry,
            max_attempts=max_attempts,
            min_base_delay=min_base_delay,
            max_base_delay=max_base_delay,
            append_retry_policy=append_retry_policy,
            on_retry=on_retry,
        )
        return S2Basin(
            self._name,
            self._client,
            retry=retry,
            compression=self._compression,
            timing=self._timing,
        )

    @fallible
    def with_timing(
        self,
        *,
        on_append: Callable[[types.AppendTimingEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
        on_read: Callable[[types.ReadTimingEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
    ) -> "S2Basin":
        """Derive a basin handle with overridden timing callbacks.

        Callbacks left as ``UNSET`` are inherited from this handle; passing a
        function replaces any inherited callback, and passing ``None`` disables
        it. The derived handle shares the parent client's connection pool and
        close lifecycle.
        """
        timing = _derive_timing(
            self._timing,
            on_append=on_append,
            on_read=on_read,
        )
        return S2Basin(
            self._name,
            self._client,
            retry=self._retry,
            compression=self._compression,
            timing=timing,
        )

    @fallible(stream_arg=(1, "name"))
    async def create_stream(
        self,
        name: str,
        *,
        config: types.StreamConfig | None = None,
    ) -> types.StreamInfo:
        """Create a stream.

        Args:
            name: Name of the stream.
            config: Configuration for the stream.

        Returns:
            Information about the created stream.

        Note:
            ``name`` must be unique within the basin. It can be an arbitrary string
            up to 512 bytes, but must not contain NUL bytes. ``/`` is recommended
            as a delimiter for hierarchical naming.
        """
        validate_stream(name)
        json: dict[str, Any] = {"stream": name}
        if config is not None:
            json["config"] = stream_config_to_json(config)

        return await self._retrier(
            self._client.unary_request,
            "POST",
            "/v1/streams",
            json=json,
            headers={"s2-request-token": _s2_request_token()},
            _parse=lambda r: stream_info_from_json(r.json()),
        )

    @fallible(stream_arg=(1, "name"))
    async def ensure_stream(
        self,
        name: str,
        *,
        config: types.StreamConfig | None = None,
    ) -> types.EnsuredStreamInfo:
        """Ensure a stream.

        If the stream doesn’t exist, creates the stream with specified configuration.

        If the stream already exists:

        - Its configuration is updated to the specified configuration, if different.
        - Its configuration is unchanged, if the specified configuration is same.

        Args:
            name: Name of the stream.
            config: Configuration for the stream.

        Returns:
            Information about the ensured stream.

        Note:
            ``name`` must be unique within the basin. It can be an arbitrary string
            up to 512 bytes, but must not contain NUL bytes. ``/`` is recommended
            as a delimiter for hierarchical naming.
        """
        validate_stream(name)
        json = stream_config_to_json(config)
        return await self._retrier(
            self._client.unary_request,
            "PUT",
            _stream_path(name),
            json=json,
            _parse=lambda r: ensured_stream_info_from_json_and_headers(
                r.json(), r.status_code, r.headers
            ),
        )

    @fallible(stream_arg=(1, "name"))
    def stream(
        self,
        name: str,
        *,
        encryption_key: bytes | str | None = None,
        stream_config: types.StreamConfig | None = None,
        access_token: str | None = None,
    ) -> "S2Stream":
        """Get an :class:`S2Stream` for performing stream-level operations.

        Args:
            name: Name of the stream.
            encryption_key: Key for encrypting records on append and decrypting
                them on read. Required when encryption is enabled via
                :attr:`BasinConfig.stream_cipher` (see :class:`Encryption`
                for supported algorithms).
                Either the raw key as ``bytes``, or a ``str`` holding it in
                standard base64 (surrounding whitespace is ignored).
            stream_config: Configuration to apply if the stream is created by
                an append or read on it. Unset fields inherit the basin's
                default stream configuration. Ignored if the stream already
                exists. Sent on every append, read and tail check.
            access_token: Access token override for this stream handle.
                Defaults to this basin handle's token.

        Returns:
            An :class:`S2Stream` bound to the given stream name.

        Tip:
            Also available via subscript: ``s2["my-basin"]["my-stream"]``.
        """
        name = validate_stream(name)
        enc_header = (
            None if encryption_key is None else encryption_key_header(encryption_key)
        )
        cfg_header = (
            None if stream_config is None else stream_config_header(stream_config)
        )
        client = (
            self._client
            if access_token is None
            else self._client._with_access_token(validate_access_token(access_token))
        )
        return S2Stream(
            name,
            client,
            retry=self._retry,
            compression=self._compression,
            encryption_key=enc_header,
            stream_config=cfg_header,
            timing=self._timing,
        )

    @read_only
    @fallible
    async def list_streams(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
        limit: int = 1000,
    ) -> types.Page[types.StreamInfo]:
        """List a page of streams.

        Args:
            prefix: Filter to streams whose name starts with this prefix.
                Must not contain NUL bytes.
            start_after: List streams whose name is lexicographically after this value.
                Must not contain NUL bytes.
            limit: Maximum number of streams to return per page. Capped at 1000.

        Returns:
            A page of :class:`StreamInfo`.

        Tip:
            See :meth:`list_all_streams` for automatic pagination.
        """
        types._check_int("limit", limit)
        params: dict[str, Any] = {}
        if prefix:
            params["prefix"] = prefix
        if start_after:
            params["start_after"] = start_after
        if limit != 1000:
            params["limit"] = limit

        def parse_page(r: Response) -> types.Page[types.StreamInfo]:
            data = r.json()
            items = [stream_info_from_json(s) for s in data["streams"]]
            return _make_page(items, data["has_more"])

        return await self._retrier(
            self._client.unary_request,
            "GET",
            "/v1/streams",
            params=params,
            _parse=parse_page,
        )

    @read_only
    @fallible
    async def list_all_streams(
        self,
        *,
        prefix: str = "",
        start_after: str = "",
        include_deleted: bool = False,
    ) -> AsyncIterator[types.StreamInfo]:
        """List all streams, paginating automatically.

        Args:
            prefix: Filter to streams whose name starts with this prefix.
                Must not contain NUL bytes.
            start_after: List streams whose name is lexicographically after this value.
                Must not contain NUL bytes.
            include_deleted: Include streams that are being deleted.

        Yields:
            :class:`StreamInfo` for each stream.
        """
        while True:
            page = await self.list_streams(prefix=prefix, start_after=start_after)
            last = page.items[-1].name if page.items else None
            _check_page(last, page.has_more, start_after)
            for info in page.items:
                if not include_deleted and info.deleted_at is not None:
                    continue
                yield info
            if not page.has_more:
                break
            assert last is not None
            start_after = last

    @fallible(stream_arg=(1, "name"))
    async def delete_stream(self, name: str) -> None:
        """Delete a stream. Succeeds if the stream does not exist.

        Args:
            name: Name of the stream to delete.

        Note:
            Stream deletion is asynchronous and may take several minutes to complete.
        """
        await _ensure_deleted(
            self._retrier(self._client.unary_request, "DELETE", _stream_path(name)),
            "stream_not_found",
        )

    @read_only
    @fallible(stream_arg=(1, "name"))
    async def get_stream_config(self, name: str) -> types.StreamConfig:
        """Get stream configuration.

        Args:
            name: Name of the stream.

        Returns:
            Current configuration of the stream.
        """
        return await self._retrier(
            self._client.unary_request,
            "GET",
            _stream_path(name),
            _parse=lambda r: stream_config_from_json(r.json()),
        )

    @fallible(stream_arg=(1, "name"))
    async def reconfigure_stream(
        self,
        name: str,
        *,
        config: types.StreamReconfiguration,
    ) -> types.StreamConfig:
        """Reconfigure a stream.

        Args:
            name: Name of the stream.
            config: Partial update. Omitted fields (``UNSET``) are left
                unchanged; ``None`` resets a field to the server's default.

        Returns:
            Updated stream configuration.
        """
        json = stream_reconfiguration_to_json(config)
        return await self._retrier(
            self._client.unary_request,
            "PATCH",
            _stream_path(name),
            json=json,
            _parse=lambda r: stream_config_from_json(r.json()),
        )


class S2Stream:
    """
    Caution:
        Returned by :meth:`S2Basin.stream`. Do not instantiate directly.
    """

    __slots__ = (
        "_name",
        "_client",
        "_compression",
        "_encryption_key",
        "_stream_config",
        "_retry",
        "_timing",
        "_retrier",
        "_unbounded_retrier",
        "_append_retrier",
    )

    def __init__(
        self,
        name: str,
        client: HttpClient,
        *,
        retry: Retry,
        compression: Compression,
        encryption_key: str | None = None,
        stream_config: str | None = None,
        timing: Timing | None = None,
    ) -> None:
        if timing is None:
            timing = Timing()
        self._name = name
        self._client = client
        self._retry = retry
        self._compression = compression
        self._encryption_key = encryption_key
        self._stream_config = stream_config
        self._timing = timing
        self._retrier = Retrier(
            should_retry_on=http_retry_on,
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=client._pool,
        )
        self._unbounded_retrier = Retrier(
            should_retry_on=http_retry_on,
            max_retries=None,
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            pool=client._pool,
        )
        self._append_retrier = Retrier(
            should_retry_on=lambda e: is_safe_to_retry_unary(
                e, retry.append_retry_policy
            ),
            max_retries=retry._max_retries(),
            min_base_delay=retry.min_base_delay.total_seconds(),
            max_base_delay=retry.max_base_delay.total_seconds(),
            on_retry=retry.on_retry,
            track_append_uncertainty=True,
            pool=client._pool,
        )

    def __repr__(self) -> str:
        return f"S2Stream(name={self.name!r})"

    @property
    def _error_scope(self) -> tuple[str | None, str | None]:
        return self._client._basin, self._name

    @property
    def name(self) -> str:
        """Stream name."""
        return self._name

    @fallible
    def with_access_token(self, access_token: str) -> "S2Stream":
        """Derive a stream handle that authenticates with a different access token.

        The derived handle shares the parent client's connection pool and close
        lifecycle, and inherits all other settings, including any encryption key
        and stream configuration.
        """
        token = validate_access_token(access_token)
        return S2Stream(
            self._name,
            self._client._with_access_token(token),
            retry=self._retry,
            compression=self._compression,
            encryption_key=self._encryption_key,
            stream_config=self._stream_config,
            timing=self._timing,
        )

    @fallible
    def with_retry(
        self,
        *,
        max_attempts: int | Literal[_UnsetType.UNSET] = UNSET,
        min_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
        max_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
        append_retry_policy: types.AppendRetryPolicy
        | Literal[_UnsetType.UNSET] = UNSET,
        on_retry: Callable[[types.RetryEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
    ) -> "S2Stream":
        """Derive a stream handle with overridden retry settings.

        Fields left as ``UNSET`` are inherited from this handle. The derived
        handle shares the parent client's connection pool and close lifecycle.
        """
        retry = _derive_retry(
            self._retry,
            max_attempts=max_attempts,
            min_base_delay=min_base_delay,
            max_base_delay=max_base_delay,
            append_retry_policy=append_retry_policy,
            on_retry=on_retry,
        )
        return S2Stream(
            self._name,
            self._client,
            retry=retry,
            compression=self._compression,
            encryption_key=self._encryption_key,
            stream_config=self._stream_config,
            timing=self._timing,
        )

    @fallible
    def with_timing(
        self,
        *,
        on_append: Callable[[types.AppendTimingEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
        on_read: Callable[[types.ReadTimingEvent], object]
        | None
        | Literal[_UnsetType.UNSET] = UNSET,
    ) -> "S2Stream":
        """Derive a stream handle with overridden timing callbacks.

        Callbacks left as ``UNSET`` are inherited from this handle; passing a
        function replaces any inherited callback, and passing ``None`` disables
        it. The derived handle shares the parent client's connection pool and
        close lifecycle.
        """
        timing = _derive_timing(
            self._timing,
            on_append=on_append,
            on_read=on_read,
        )
        return S2Stream(
            self._name,
            self._client,
            retry=self._retry,
            compression=self._compression,
            encryption_key=self._encryption_key,
            stream_config=self._stream_config,
            timing=timing,
        )

    @fallible
    def with_stream_config(
        self, stream_config: types.StreamConfig | None
    ) -> "S2Stream":
        """Derive a stream handle with a different create-on-first-use configuration.

        Pass ``None`` to clear the configuration. The derived handle shares the
        parent client's connection pool and close lifecycle.
        """
        header = None if stream_config is None else stream_config_header(stream_config)
        return S2Stream(
            self._name,
            self._client,
            retry=self._retry,
            compression=self._compression,
            encryption_key=self._encryption_key,
            stream_config=header,
            timing=self._timing,
        )

    @fallible
    def with_encryption_key(self, encryption_key: bytes | str | None) -> "S2Stream":
        """Derive a stream handle with a different encryption key.

        Pass ``None`` to clear the encryption key. The derived handle shares the
        parent client's connection pool and close lifecycle.
        """
        header = (
            None if encryption_key is None else encryption_key_header(encryption_key)
        )
        return S2Stream(
            self._name,
            self._client,
            retry=self._retry,
            compression=self._compression,
            encryption_key=header,
            stream_config=self._stream_config,
            timing=self._timing,
        )

    def _request_headers(
        self, headers: dict[str, str] | None = None, *, encrypted: bool = True
    ) -> dict[str, str] | None:
        if self._encryption_key is None and self._stream_config is None:
            return headers
        merged = dict(headers or {})
        if encrypted and self._encryption_key is not None:
            merged[_S2_ENCRYPTION_KEY_HEADER] = self._encryption_key
        if self._stream_config is not None:
            merged[_S2_STREAM_CONFIG_HEADER] = self._stream_config
        return merged

    @read_only
    @fallible
    async def check_tail(self) -> types.StreamPosition:
        """Check the tail of a stream.

        Returns:
            The tail position — the next sequence number to be assigned and the
            timestamp of the last record on the stream.
        """
        return await self._retrier(
            self._client.unary_request,
            "GET",
            _stream_path(self.name, "/records/tail"),
            headers=self._request_headers(encrypted=False),
            _parse=lambda r: tail_from_json(r.json()),
        )

    @fallible
    async def append(self, inp: types.AppendInput) -> types.AppendAck:
        """Append a batch of records to a stream.

        Args:
            inp: Batch of records and optional conditions.

        Returns:
            Acknowledgement with assigned sequence numbers and tail position.
        """
        on_append = self._timing.on_append
        submitted_at = time.perf_counter() if on_append is not None else 0.0
        num_bytes = validate_append_input_and_meter(inp)
        num_records = len(inp.records)
        match_seq_num = inp.match_seq_num
        proto = append_input_to_proto(inp)
        body = proto.SerializeToString()
        timer = (
            AppendTimer(submitted_at, submitted_at) if on_append is not None else None
        )
        acked_at = 0.0

        def parse_ack(response: Response) -> types.AppendAck:
            nonlocal acked_at
            if not response.body_sent:
                raise ProtocolError(
                    "Invalid ack: received response before request body was sent"
                )
            ack_pb = pb.AppendAck()
            try:
                ack_pb.ParseFromString(response.content)
            except DecodeError as e:
                raise ProtocolError(f"Append ack could not be decoded: {e}") from e
            validated = validated_append_ack(ack_pb, num_records, match_seq_num)
            if timer is not None:
                acked_at = time.perf_counter()
            return validated

        ack = await self._append_retrier(
            self._client.unary_request,
            "POST",
            _stream_path(self.name, "/records"),
            content=body,
            headers=self._request_headers(
                {
                    "content-type": "application/x-protobuf",
                    "accept": "application/x-protobuf",
                },
            ),
            on_body_send=timer.record_send if timer is not None else None,
            _parse=parse_ack,
        )
        if on_append is not None and timer is not None:
            assert self._client._basin is not None
            event = timer.build_event(
                operation="S2Stream.append",
                basin=self._client._basin,
                stream=self.name,
                ack=ack._copy(),
                metered_bytes=num_bytes,
                num_records=num_records,
                acked_at=acked_at,
            )
            notify_callback("on_append", on_append, event)
        return ack

    @fallible
    def append_session(
        self,
        *,
        max_unacked_bytes: int = 5 * ONE_MIB,
    ) -> AppendSession:
        """Open a session for appending batches of records continuously.

        Pipelined inputs are guaranteed to be processed in order.

        Args:
            max_unacked_bytes: Maximum total metered bytes of unacknowledged
                batches before backpressure is applied. Default is 5 MiB.

        Returns:
            An :class:`AppendSession` to use as an async context manager.

        Tip:
            Use as an async context manager::

                async with stream.append_session() as session:
                    ticket = await session.submit(AppendInput(records=[...]))
                    ack = await ticket

        Warning:
            If not using a context manager, call :meth:`AppendSession.close` to
            ensure all submitted batches are appended.
        """
        validate_max_unacked(max_unacked_bytes)
        self._client._pool.check_open()
        return AppendSession(
            client=self._client,
            stream_name=self.name,
            retry=self._retry,
            compression=self._compression,
            max_unacked_bytes=max_unacked_bytes,
            encryption_key=self._encryption_key,
            stream_config=self._stream_config,
            on_append=self._timing.on_append,
        )

    @fallible
    def producer(
        self,
        *,
        fencing_token: str | None = None,
        match_seq_num: int | None = None,
        batching: types.Batching | None = None,
        max_unacked_bytes: int = 5 * ONE_MIB,
    ) -> Producer:
        """Open a producer with per-record submit and auto-batching.

        Args:
            fencing_token: Fencing token applied to every batch.
            match_seq_num: Expected sequence number for the first record.
                Automatically advanced after each acknowledgement.
            batching: Auto-batching configuration. If ``None``, default
                values are used. See :class:`Batching`.
            max_unacked_bytes: Maximum total metered bytes of unacknowledged
                batches before backpressure is applied. Default is 5 MiB.

        Returns:
            A :class:`Producer` to use as an async context manager.

        Tip:
            Use as an async context manager::

                async with stream.producer() as p:
                    ticket = await p.submit(AppendRecord(body=b"hello"))
                    ack = await ticket

        Warning:
            If not using a context manager, call :meth:`Producer.close` to
            ensure all submitted records are appended.
        """
        if batching is None:
            batching = types.Batching()
        validate_batching(batching)
        batching = replace(batching)
        validate_max_unacked(
            max_unacked_bytes,
            2 * batching.max_batch_bytes,
            "twice Batching.max_batch_bytes",
        )
        validate_fencing_token(fencing_token)
        if match_seq_num is not None:
            types._check_int("match_seq_num", match_seq_num)
        self._client._pool.check_open()
        return Producer(
            client=self._client,
            stream_name=self.name,
            retry=self._retry,
            compression=self._compression,
            encryption_key=self._encryption_key,
            fencing_token=fencing_token,
            match_seq_num=match_seq_num,
            max_unacked_bytes=max_unacked_bytes,
            batching=batching,
            stream_config=self._stream_config,
            on_append=self._timing.on_append,
        )

    @read_only
    @fallible
    async def read(
        self,
        *,
        start: types.SeqNum | types.Timestamp | types.TailOffset,
        count: int | None = None,
        bytes: int | None = None,
        until: int | None = None,
        clamp: bool = False,
        wait: int | None = None,
        retry_policy: types.ReadRetryPolicy = types.ReadRetryPolicy.BUDGETED,
    ) -> types.ReadBatch:
        """Read a batch of records from a stream.

        Args:
            start: Inclusive start position.
            count: Maximum number of records to return.
            bytes: Maximum metered bytes of records to return.
            until: Exclusive upper-bound timestamp. All returned records
                are guaranteed to have timestamps less than this value.
            clamp: Clamp the start position to the tail when it
                exceeds the tail, instead of raising.
            wait: Number of seconds to wait for records before returning.
            retry_policy: Whether the read gives up after ``max_attempts``
                failed attempts, or keeps retrying every retryable error.

        Returns:
            A :class:`ReadBatch` containing sequenced records and an optional
            tail position. ``records`` may be empty when no records match
            before the tail or a stop condition.
        """
        validate_read_retry_policy(retry_policy)
        params = read_params(start, count, bytes, until, clamp, wait)
        retrier = (
            self._unbounded_retrier
            if retry_policy is types.ReadRetryPolicy.UNBOUNDED
            else self._retrier
        )

        on_read = self._timing.on_read
        received_at = 0.0
        winning_attempt = 1

        def parse_read(response: Response) -> types.ReadBatch:
            nonlocal received_at, winning_attempt
            proto_batch = pb.ReadBatch()
            try:
                proto_batch.ParseFromString(response.content)
            except DecodeError as e:
                raise ProtocolError(f"Read batch could not be decoded: {e}") from e
            batch = read_batch_from_proto(proto_batch)
            for record in batch.records:
                if record.seq_num >= types._U64_MAX:
                    raise ProtocolError("Invalid read batch: seq num is out of range")
            if on_read is not None and batch.records:
                received_at = time.perf_counter()
                winning_attempt = response.attempt
            return batch

        batch = await retrier(
            self._client.unary_request,
            "GET",
            _stream_path(self.name, "/records"),
            params=params,
            headers=self._request_headers({"accept": "application/x-protobuf"}),
            extra_timeout=float(wait or 0),
            _parse=parse_read,
        )
        if on_read is not None and batch.records:
            assert self._client._basin is not None
            event = ReadTimingEvent(
                operation="S2Stream.read",
                basin=self._client._basin,
                stream=self.name,
                seq_num_ranges=seq_num_ranges(batch.records),
                num_records=len(batch.records),
                metered_bytes=types.metered_bytes(batch.records),
                attempt=winning_attempt,
                received_at=received_at,
            )
            notify_callback("on_read", on_read, event)
        return batch

    @fallible
    def read_session(
        self,
        *,
        start: types.SeqNum | types.Timestamp | types.TailOffset,
        count: int | None = None,
        bytes: int | None = None,
        until: int | None = None,
        clamp: bool = False,
        wait: int | None = None,
        retry_policy: types.ReadRetryPolicy = types.ReadRetryPolicy.BUDGETED,
    ) -> ReadSession:
        """Read records from a stream continuously.

        Opening the session sends no request: the first one is sent when the
        first record is awaited.

        Args:
            start: Inclusive start position.
            count: Maximum number of records to return across the entire session.
            bytes: Maximum metered bytes of records to return across the entire
                session.
            until: Exclusive upper-bound timestamp. All returned records
                are guaranteed to have timestamps less than this value.
            clamp: Clamp the start position to the tail when it
                exceeds the tail, instead of raising.
            wait: Number of seconds to wait for new records when the tail is
                reached.
            retry_policy: Whether the session gives up after ``max_attempts``
                consecutive failed attempts, or keeps retrying.

        Returns:
            A :class:`ReadSession` that yields records.

        Note:
            Sessions without bounds (no ``count``, ``bytes`` or ``until``) default
            to infinite ``wait``, waiting for new records indefinitely. Sessions with bounds default to zero ``wait``, ending
            when the bounds are met or the tail is reached. Setting a non-zero
            ``wait`` makes a bounded session wait up to that many seconds for
            new records before ending.
        """
        session = ReadSession(
            self._client,
            self.name,
            start,
            count,
            bytes,
            until,
            clamp,
            wait,
            retry=self._retry,
            retry_policy=retry_policy,
            encryption_key=self._encryption_key,
            stream_config=self._stream_config,
            on_read=self._timing.on_read,
        )
        self._client._pool.register_session(session)
        return session

    @fallible
    def read_batch_session(
        self,
        *,
        start: types.SeqNum | types.Timestamp | types.TailOffset,
        count: int | None = None,
        bytes: int | None = None,
        until: int | None = None,
        clamp: bool = False,
        wait: int | None = None,
        retry_policy: types.ReadRetryPolicy = types.ReadRetryPolicy.BUDGETED,
    ) -> ReadBatchSession:
        """Read records from a stream continuously, a batch at a time.

        Takes the same arguments as :meth:`read_session` and behaves the same
        way, but yields each batch of records the service sends as a whole.

        Returns:
            A :class:`ReadBatchSession` that yields non-empty batches.
        """
        session = ReadBatchSession(
            self._client,
            self.name,
            start,
            count,
            bytes,
            until,
            clamp,
            wait,
            retry=self._retry,
            retry_policy=retry_policy,
            encryption_key=self._encryption_key,
            stream_config=self._stream_config,
            on_read=self._timing.on_read,
        )
        self._client._pool.register_session(session)
        return session


def _derive_retry(
    base: Retry,
    *,
    max_attempts: int | Literal[_UnsetType.UNSET] = UNSET,
    min_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
    max_base_delay: timedelta | Literal[_UnsetType.UNSET] = UNSET,
    append_retry_policy: types.AppendRetryPolicy | Literal[_UnsetType.UNSET] = UNSET,
    on_retry: Callable[[types.RetryEvent], object]
    | None
    | Literal[_UnsetType.UNSET] = UNSET,
) -> Retry:
    derived = Retry(
        max_attempts=base.max_attempts if max_attempts is UNSET else max_attempts,
        min_base_delay=(
            base.min_base_delay if min_base_delay is UNSET else min_base_delay
        ),
        max_base_delay=(
            base.max_base_delay if max_base_delay is UNSET else max_base_delay
        ),
        append_retry_policy=(
            base.append_retry_policy
            if append_retry_policy is UNSET
            else append_retry_policy
        ),
        on_retry=base.on_retry if on_retry is UNSET else on_retry,
    )
    validate_retry(derived)
    return derived


def _derive_timing(
    base: Timing,
    *,
    on_append: Callable[[types.AppendTimingEvent], object]
    | None
    | Literal[_UnsetType.UNSET] = UNSET,
    on_read: Callable[[types.ReadTimingEvent], object]
    | None
    | Literal[_UnsetType.UNSET] = UNSET,
) -> Timing:
    derived = Timing(
        on_append=base.on_append if on_append is UNSET else on_append,
        on_read=base.on_read if on_read is UNSET else on_read,
    )
    validate_timing(derived)
    return derived


def _s2_request_token() -> str:
    return uuid.uuid4().hex


def _encode_path_segment(value: str) -> str:
    return quote(value, safe="")


def _make_page(items: list[Any], has_more: Any) -> types.Page[Any]:
    if not isinstance(has_more, bool):
        raise ProtocolError(f"Listing returned invalid has_more: {has_more!r}")
    if not items and has_more:
        raise ProtocolError("Listing returned an empty page with more to come")
    return types.Page(items=items, has_more=has_more)


def _check_page(last: str | None, has_more: bool, start_after: str) -> None:
    """Reject a page that would make listing loop forever or go backwards."""
    if last is None:
        if has_more:
            raise ProtocolError("Listing returned an empty page with more to come")
    elif has_more and last == "":
        raise ProtocolError("Listing returned an empty key with more to come")
    elif start_after and last.encode() <= start_after.encode():
        raise ProtocolError(
            f"Listing returned {last!r}, which is not after {start_after!r}"
        )


def _basin_path(name: str) -> str:
    return f"/v1/basins/{_encode_path_segment(name)}"


def _stream_path(name: str, suffix: str = "") -> str:
    return f"/v1/streams/{_encode_path_segment(name)}{suffix}"


def _access_token_path(id: str) -> str:
    return f"/v1/access-tokens/{_encode_path_segment(id)}"


def _network_policy_path(id: str) -> str:
    return f"/v1/network-policies/{_encode_path_segment(id)}"


_EPOCH = datetime.fromtimestamp(0, timezone.utc)


def _metrics_timestamp(name: str, value: datetime | int) -> int:
    """Whole Unix seconds, flooring a datetime's fraction of a second."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValidationError(f"{name} must be a timezone-aware datetime")
        value = (value - _EPOCH) // timedelta(seconds=1)
    types._check_int(name, value, hi=types._U32_MAX)
    return value


def _metrics_params(
    set_value: str,
    start: datetime | int | None,
    end: datetime | int | None,
    interval: types.TimeseriesInterval | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"set": set_value}
    if start is not None:
        params["start"] = _metrics_timestamp("start", start)
    if end is not None:
        params["end"] = _metrics_timestamp("end", end)
    if interval is not None:
        if not isinstance(interval, types.TimeseriesInterval):
            raise ValidationError(
                f"interval must be a TimeseriesInterval enum value, got {interval!r}"
            )
        params["interval"] = interval.value
    return params


async def _ensure_deleted(coro: Awaitable[Any], not_found_code: str) -> None:
    """Deleting something already gone succeeds, but only on the resource's own
    not-found code: any other 404 (a missing parent, a proxy) is a real failure."""
    try:
        await coro
    except ServerError as e:
        if e.status == 404 and e.code == not_found_code:
            return
        raise
