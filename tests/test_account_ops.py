import random
from datetime import datetime, timedelta, timezone

import pytest

from s2_sdk import (
    S2,
    AccessTokenScope,
    BasinConfig,
    BasinReconfiguration,
    EnsureStatus,
    NetworkPolicy,
    Operation,
    OperationGroupPermissions,
    Permission,
    PrefixMatch,
    PublicNetCidrs,
    S2Basin,
    ServerError,
    StreamConfig,
    StreamReconfiguration,
    Timestamping,
    TimestampingMode,
)
from tests.conftest import BASIN_PREFIX


@pytest.mark.account
class TestAccountOperations:
    async def test_create_basin(self, s2: S2, basin_name: str):
        basin_info = await s2.create_basin(name=basin_name)

        try:
            assert basin_info.name == basin_name
            assert basin_info.created_at is not None
        finally:
            await s2.delete_basin(basin_name)

    async def test_create_basin_with_config(self, s2: S2, basin_name: str):
        config = BasinConfig(
            default_stream_config=StreamConfig(
                storage_class="standard",
                retention_policy=86400 * 7,
                timestamping=Timestamping(
                    mode=TimestampingMode.CLIENT_REQUIRE,
                    uncapped=True,
                ),
                delete_on_empty_min_age=3600,
            ),
            create_stream_on_append=True,
        )

        basin_info = await s2.create_basin(name=basin_name, config=config)

        try:
            assert basin_info.name == basin_name

            retrieved_config = await s2.get_basin_config(basin_name)
            assert retrieved_config.default_stream_config is not None
            assert retrieved_config.default_stream_config.storage_class == "standard"
            assert retrieved_config.default_stream_config.retention_policy == 86400 * 7
            assert retrieved_config.default_stream_config.timestamping is not None
            assert (
                retrieved_config.default_stream_config.timestamping.mode
                == TimestampingMode.CLIENT_REQUIRE
            )
            assert retrieved_config.default_stream_config.timestamping.uncapped is True
            assert (
                retrieved_config.default_stream_config.delete_on_empty_min_age == 3600
            )
            assert retrieved_config.create_stream_on_append is True
        finally:
            await s2.delete_basin(basin_name)

    @pytest.mark.locations
    async def test_create_basin_with_location(self, s2: S2, basin_name: str):
        locations = await s2.list_locations()
        assert len(locations) > 0

        location = random.choice(locations)

        basin_info = await s2.create_basin(
            name=basin_name,
            location=location.name,
        )

        try:
            assert basin_info.name == basin_name
            assert basin_info.location == location.name
        finally:
            await s2.delete_basin(basin_name)

    @pytest.mark.locations
    async def test_locations(self, s2: S2):
        locations = await s2.list_locations()

        assert len(locations) > 0
        for location in locations:
            assert location.name
            assert isinstance(location.is_private, bool)

        default_location = await s2.get_default_location()
        assert default_location.name
        assert isinstance(default_location.is_private, bool)
        assert default_location.name in {location.name for location in locations}

        target_location = next(
            (
                location
                for location in locations
                if location.name != default_location.name
            ),
            locations[0],
        )

        try:
            updated_default = await s2.set_default_location(target_location.name)
            assert updated_default.name == target_location.name
            assert updated_default.is_private == target_location.is_private

            confirmed_default = await s2.get_default_location()
            assert confirmed_default.name == target_location.name
            assert confirmed_default.is_private == target_location.is_private
        finally:
            if target_location.name != default_location.name:
                restored_default = await s2.set_default_location(default_location.name)
                assert restored_default.name == default_location.name
                assert restored_default.is_private == default_location.is_private

    async def test_reconfigure_basin(self, s2: S2, basin: S2Basin):
        config = BasinReconfiguration(
            default_stream_config=StreamReconfiguration(
                storage_class="standard",
                retention_policy=3600,
            ),
            create_stream_on_append=True,
        )

        updated_config = await s2.reconfigure_basin(basin.name, config=config)

        assert updated_config.default_stream_config is not None
        assert updated_config.default_stream_config.storage_class == "standard"
        assert updated_config.default_stream_config.retention_policy == 3600
        assert updated_config.create_stream_on_append is True

    async def test_ensure_basin_created(self, s2: S2, basin_name: str):
        info = await s2.ensure_basin(
            basin_name,
            config=BasinConfig(create_stream_on_read=True),
        )

        try:
            assert info.status is EnsureStatus.CREATED
            assert info.basin.name == basin_name

            config = await s2.get_basin_config(basin_name)
            assert config.create_stream_on_read is True
        finally:
            await s2.delete_basin(basin_name)

    async def test_ensure_basin_config_updated(self, s2: S2, basin_name: str):
        info = await s2.ensure_basin(
            basin_name,
            config=BasinConfig(create_stream_on_append=True),
        )

        try:
            assert info.status is EnsureStatus.CREATED
            assert info.basin.name == basin_name

            info = await s2.ensure_basin(
                basin_name,
                config=BasinConfig(create_stream_on_append=False),
            )

            assert info.status is EnsureStatus.UPDATED
            assert info.basin.name == basin_name

            updated_config = await s2.get_basin_config(basin_name)
            assert updated_config.create_stream_on_append is False
        finally:
            await s2.delete_basin(basin_name)

    async def test_ensure_basin_config_unchanged(self, s2: S2, basin_name: str):
        info = await s2.ensure_basin(basin_name)

        try:
            assert info.status is EnsureStatus.CREATED
            assert info.basin.name == basin_name

            config = await s2.get_basin_config(basin_name)

            info = await s2.ensure_basin(basin_name, config=config)

            assert info.status is EnsureStatus.NOOP
            assert info.basin.name == basin_name

            updated_config = await s2.get_basin_config(basin_name)
            assert updated_config == config
        finally:
            await s2.delete_basin(basin_name)

    async def test_list_basins(self, s2: S2, basin_names: list[str]):
        basin_infos = []
        try:
            for basin_name in basin_names:
                basin_info = await s2.create_basin(name=basin_name)
                basin_infos.append(basin_info)

            page = await s2.list_basins()

            retrieved_basin_names = [b.name for b in page.items]
            assert set(basin_names).issubset(retrieved_basin_names)

        finally:
            for basin_info in basin_infos:
                await s2.delete_basin(basin_info.name)

    async def test_list_basins_with_limit(self, s2: S2, basin_names: list[str]):
        basin_infos = []
        try:
            for basin_name in basin_names:
                basin_info = await s2.create_basin(name=basin_name)
                basin_infos.append(basin_info)

            page = await s2.list_basins(limit=1)

            assert len(page.items) == 1

        finally:
            for basin_info in basin_infos:
                await s2.delete_basin(basin_info.name)

    async def test_list_basins_with_prefix(self, s2: S2, basin_name: str):
        await s2.create_basin(name=basin_name)

        try:
            prefix = basin_name[:12]
            page = await s2.list_basins(prefix=prefix)

            names = [b.name for b in page.items]
            assert basin_name in names

            for name in names:
                assert name.startswith(prefix)

        finally:
            await s2.delete_basin(basin_name)

    @pytest.mark.access_tokens
    async def test_issue_access_token(self, s2: S2, token_id: str, basin_prefix: str):
        scope = AccessTokenScope(
            basins=PrefixMatch(basin_prefix),
            streams=PrefixMatch(""),
            op_groups=OperationGroupPermissions(
                basin=Permission.READ,
                stream=Permission.READ,
            ),
        )

        token = await s2.issue_access_token(id=token_id, scope=scope)

        try:
            assert isinstance(token, str)
            assert len(token) > 0
        finally:
            await s2.revoke_access_token(token_id)

    @pytest.mark.access_tokens
    async def test_issue_access_token_with_expiry(self, s2: S2, token_id: str):
        expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

        scope = AccessTokenScope(
            streams=PrefixMatch(""),
            ops=[Operation.READ, Operation.CHECK_TAIL],
        )

        token = await s2.issue_access_token(
            id=token_id,
            scope=scope,
            expires_at=expires_at,
        )

        try:
            assert isinstance(token, str)
            assert len(token) > 0

            page = await s2.list_access_tokens(prefix=token_id)

            token_info = next((t for t in page.items if t.id == token_id), None)
            assert token_info is not None
            assert token_info.expires_at is not None
            assert token_info.scope.streams is not None

        finally:
            await s2.revoke_access_token(token_id)

    @pytest.mark.access_tokens
    async def test_issue_access_token_with_auto_prefix(self, s2: S2, token_id: str):
        scope = AccessTokenScope(
            streams=PrefixMatch("prefix/"),
            op_groups=OperationGroupPermissions(stream=Permission.READ_WRITE),
        )

        token = await s2.issue_access_token(
            id=token_id,
            scope=scope,
            auto_prefix_streams=True,
        )

        try:
            assert isinstance(token, str)
            assert len(token) > 0

            page = await s2.list_access_tokens(prefix=token_id, limit=1)

            assert len(page.items) == 1

            token_info = page.items[0]
            assert token_info is not None
            assert token_info.auto_prefix_streams is True

        finally:
            await s2.revoke_access_token(token_id)

    # s2-lite does not implement network policies; its CI run excludes this marker.
    @pytest.mark.access_tokens
    async def test_network_policy_restricts_access_token(self, s2: S2, token_id: str):
        slug = f"policy-{token_id}"
        policy = NetworkPolicy(public_net=PublicNetCidrs(["203.0.113.0/24"]))
        created = await s2.create_network_policy(slug, policy=policy)

        try:
            assert created.slug == slug
            assert created.policy == policy
            fetched = await s2.get_network_policy(slug)
            assert (fetched.id, fetched.policy) == (created.id, policy)
            assert [p async for p in s2.list_all_network_policies(prefix=slug)] == [
                fetched
            ]

            token = await s2.issue_access_token(
                id=token_id,
                scope=AccessTokenScope(ops=[Operation.LIST_BASINS]),
                network_policy=slug,
            )
            try:
                page = await s2.list_access_tokens(prefix=token_id)
                assert page.items[0].network_policy == created.id

                # This client is outside the policy's documentation-only range.
                async with S2(token, endpoints=s2._endpoints) as restricted:
                    with pytest.raises(ServerError) as exc_info:
                        await restricted.list_basins()
                assert exc_info.value.status == 403
            finally:
                await s2.revoke_access_token(token_id)
        finally:
            await s2.delete_network_policy(slug)

    async def test_get_basin_config(self, s2: S2, basin: S2Basin):
        config = await s2.get_basin_config(basin.name)
        assert isinstance(config, BasinConfig)
        assert config.create_stream_on_append is False
        assert config.create_stream_on_read is False

    async def test_delete_nonexistent_basin_succeeds(self, s2: S2):
        await s2.delete_basin("nonexistent-basin-xyz")

    async def test_list_basins_with_prefix_and_start_after(
        self, s2: S2, basin_names: list[str]
    ):
        basin_infos = []
        try:
            for basin_name in sorted(basin_names):
                basin_info = await s2.create_basin(name=basin_name)
                basin_infos.append(basin_info)

            sorted_names = sorted(basin_names)
            page = await s2.list_basins(
                prefix=BASIN_PREFIX, start_after=sorted_names[0], limit=100
            )

            retrieved = [b.name for b in page.items]
            # start_after is exclusive, so the first basin should not appear
            assert sorted_names[0] not in retrieved
        finally:
            for basin_info in basin_infos:
                await s2.delete_basin(basin_info.name)

    @pytest.mark.access_tokens
    async def test_list_access_tokens_with_limit(self, s2: S2, token_id: str):
        scope = AccessTokenScope(
            streams=PrefixMatch(""),
            op_groups=OperationGroupPermissions(stream=Permission.READ),
        )
        await s2.issue_access_token(id=token_id, scope=scope)

        try:
            page = await s2.list_access_tokens(limit=1)
            assert len(page.items) <= 1
        finally:
            await s2.revoke_access_token(token_id)

    @pytest.mark.access_tokens
    async def test_list_access_tokens_with_prefix(self, s2: S2, token_id: str):
        scope = AccessTokenScope(
            streams=PrefixMatch(""),
            op_groups=OperationGroupPermissions(stream=Permission.READ),
        )
        await s2.issue_access_token(id=token_id, scope=scope)

        try:
            page = await s2.list_access_tokens(prefix=token_id)
            names = [t.id for t in page.items]
            assert token_id in names
        finally:
            await s2.revoke_access_token(token_id)

    @pytest.mark.access_tokens
    async def test_issue_access_token_with_no_permitted_ops_errors(
        self, s2: S2, token_id: str
    ):
        scope = AccessTokenScope()

        with pytest.raises(ServerError):
            await s2.issue_access_token(id=token_id, scope=scope)

    @pytest.mark.access_tokens
    async def test_issue_access_token_with_auto_prefix_without_prefix_errors(
        self, s2: S2, token_id: str
    ):
        scope = AccessTokenScope(
            op_groups=OperationGroupPermissions(stream=Permission.READ_WRITE),
        )

        with pytest.raises(ServerError):
            await s2.issue_access_token(
                id=token_id, scope=scope, auto_prefix_streams=True
            )
