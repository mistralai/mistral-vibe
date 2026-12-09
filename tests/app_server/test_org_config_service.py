from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.stubs.fake_sign_in import SIGNED_IN_PRINCIPAL, FakeSignIn
from tests.stubs.process_services import FakeOrgConfigServer
from vibe.app_server._org_config_service import (
    ORG_CONFIG_OPEN_REFRESH_AFTER_S,
    ORG_CONFIG_POLICY,
    DiskOrgConfigStore,
    OrgConfigKey,
    OrgConfigService,
)
from vibe.core.config import managed_config_cache
from vibe.core.config.admin_config import AdminConfigApplyResult, AdminConfigOutcome
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.utils.remote_cache import Cached, CacheStore


class _Store:
    def __init__(self, entry: Cached[str] | None = None) -> None:
        self.entry = entry
        self.saved: list[str] = []

    def load(self, key: OrgConfigKey) -> Cached[str] | None:
        return self.entry

    def save(self, key: OrgConfigKey, entry: Cached[str]) -> None:
        self.saved.append(entry.value)
        self.entry = entry


_KEY = OrgConfigKey(
    "user",
    base_url="https://vibe.test",
    credentials=ApiKeyPlatformCredentialProvider.from_api_key("key"),
)
_NOW = 1_000_000.0


def _service(
    server: FakeOrgConfigServer,
    store: CacheStore[OrgConfigKey, str],
    *,
    first_wait_s: float = 1.0,
) -> OrgConfigService:
    return OrgConfigService(
        fetch=server.fetch,
        store=store,
        policy=replace(ORG_CONFIG_POLICY, fetch_timeout_s=first_wait_s),
        first_wait_s=first_wait_s,
        clock=lambda: _NOW,
    )


@pytest.mark.asyncio
async def test_a_held_copy_is_served_without_a_fetch() -> None:
    server = FakeOrgConfigServer()
    service = _service(server, _Store(Cached('theme = "nord"\n', stored_at=_NOW)))

    assert await service.ensure(_KEY) is None
    assert await service.load(_KEY) == 'theme = "nord"\n'
    assert server.fetches == 0
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age_s", "fetches"),
    [
        (ORG_CONFIG_OPEN_REFRESH_AFTER_S - 1, 0),
        (ORG_CONFIG_OPEN_REFRESH_AFTER_S + 1, 1),
    ],
)
async def test_a_start_refreshes_a_held_copy_older_than_a_minute(
    age_s: float, fetches: int
) -> None:
    # An admin's change reaches a session opened a minute later. The start
    # does not wait for that refresh: it opens on the copy held.
    server = FakeOrgConfigServer()
    server.serve('theme = "dark"\n')
    held = Cached('theme = "nord"\n', stored_at=_NOW - age_s)
    service = _service(server, _Store(held))

    assert await service.ensure(_KEY) is None
    assert await service.load(_KEY) == 'theme = "nord"\n'
    await service._cache.settled(_KEY, timeout_s=1)

    assert server.fetches == fetches
    await service.close()


@pytest.mark.asyncio
async def test_a_turn_refreshes_a_held_copy_only_once_ten_minutes_old() -> None:
    server = FakeOrgConfigServer()
    held = Cached(
        'theme = "nord"\n', stored_at=_NOW - 2 * ORG_CONFIG_OPEN_REFRESH_AFTER_S
    )
    service = _service(server, _Store(held))
    await service.load(_KEY)

    service.followed(_KEY).check()
    await service._cache.settled(_KEY, timeout_s=1)

    assert server.fetches == 0
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age_s", "fetches"),
    [
        (ORG_CONFIG_OPEN_REFRESH_AFTER_S - 1, 0),
        (ORG_CONFIG_OPEN_REFRESH_AFTER_S + 1, 1),
    ],
)
async def test_a_picker_read_refreshes_a_held_copy_older_than_a_minute(
    age_s: float, fetches: int
) -> None:
    server = FakeOrgConfigServer()
    server.serve('theme = "dark"\n')
    service = _service(
        server, _Store(Cached('theme = "nord"\n', stored_at=_NOW - age_s))
    )

    await service.check_on_open(_KEY)
    await service._cache.settled(_KEY, timeout_s=1)

    assert server.fetches == fetches
    await service.close()


@pytest.mark.asyncio
async def test_a_picker_read_fetches_a_copy_never_held_unless_a_fetch_just_failed() -> (
    None
):
    # A session that opened without one gets it from a later read, once the
    # failed fetch may be retried.
    server = FakeOrgConfigServer()
    service = _service(server, _Store())
    assert await service.ensure(_KEY) is not None

    await service.check_on_open(_KEY)
    await service.check_on_open(None)
    await service._cache.settled(_KEY, timeout_s=1)
    assert server.fetches == 1

    server.serve('theme = "dark"\n')
    retried = _service(server, _Store())
    await retried.check_on_open(_KEY)
    await retried._cache.settled(_KEY, timeout_s=1)

    assert await retried.load(_KEY) == 'theme = "dark"\n'
    await service.close()
    await retried.close()


@pytest.mark.asyncio
async def test_with_nothing_held_a_start_waits_for_the_first_answer() -> None:
    server = FakeOrgConfigServer()
    server.serve('theme = "nord"\n')
    store = _Store()
    service = _service(server, store)

    assert await service.ensure(_KEY) is None

    assert await service.load(_KEY) == 'theme = "nord"\n'
    assert store.saved == ['theme = "nord"\n']
    await service.close()


@pytest.mark.asyncio
async def test_a_first_answer_slower_than_the_wait_is_not_waited_for() -> None:
    server = FakeOrgConfigServer()
    server.serve('theme = "nord"\n')
    server.release = asyncio.Event()
    service = _service(server, _Store(), first_wait_s=0.05)

    failure = await service.ensure(_KEY)

    assert failure is not None
    assert failure.outcome is AdminConfigOutcome.FETCH_FAILED
    server.release.set()
    await service.close()


@pytest.mark.asyncio
async def test_an_org_that_enforces_nothing_is_held_as_an_empty_policy() -> None:
    server = FakeOrgConfigServer()
    server.serve("")
    service = _service(server, _Store())

    assert await service.ensure(_KEY) is None
    assert await service.load(_KEY) == ""
    await service.close()


@pytest.mark.asyncio
async def test_an_unparsable_answer_keeps_the_held_copy() -> None:
    server = FakeOrgConfigServer()
    server.serve('active_model = "unterminated\n')
    store = _Store(Cached('theme = "nord"\n', stored_at=_NOW))
    service = _service(server, store)

    refreshed = await service.refresh(_KEY)

    assert not isinstance(refreshed, str)
    assert refreshed.outcome is AdminConfigOutcome.PARSE_FAILED
    assert await service.load(_KEY) == 'theme = "nord"\n'
    assert store.saved == []
    await service.close()


@pytest.mark.asyncio
async def test_a_refresh_fetches_however_old_the_copy_is() -> None:
    server = FakeOrgConfigServer()
    server.serve('theme = "dark"\n')
    service = _service(server, _Store(Cached('theme = "nord"\n', stored_at=_NOW)))

    assert await service.refresh(_KEY) == 'theme = "dark"\n'
    assert server.fetches == 1
    await service.close()


@pytest.mark.asyncio
async def test_without_a_credential_there_is_nothing_to_refresh() -> None:
    service = _service(FakeOrgConfigServer(), _Store())

    refreshed = await service.refresh(None)

    assert not isinstance(refreshed, str)
    assert refreshed.outcome is AdminConfigOutcome.NO_API_KEY
    await service.close()


@pytest.mark.asyncio
async def test_a_failed_fetch_is_remembered_until_its_retry() -> None:
    server = FakeOrgConfigServer()
    service = _service(server, _Store())

    assert await service.ensure(_KEY) is not None
    assert await service.ensure(_KEY) is not None

    assert server.fetches == 1
    assert service.failed_recently(_KEY)
    await service.close()


async def _refresh_while_signing_in(
    key: OrgConfigKey,
    sign_in: FakeSignIn,
    server: FakeOrgConfigServer,
    service: OrgConfigService,
) -> str | AdminConfigApplyResult:
    server.release = asyncio.Event()
    pending = asyncio.create_task(service.refresh(key))
    while server.fetches == 0:
        await asyncio.sleep(0)
    sign_in.principal = "oidc:v1:another-user"
    server.release.set()
    return await pending


@pytest.mark.asyncio
async def test_an_answer_fetched_across_a_sign_in_is_not_held() -> None:
    # The request carried the new account's token: its answer is that
    # account's org config, not the one of the key the fetch started under.
    sign_in = FakeSignIn()
    key = replace(_KEY, cache_key=SIGNED_IN_PRINCIPAL, credentials=sign_in)
    server = FakeOrgConfigServer()
    server.serve('theme = "other"\n')
    store = _Store(Cached('theme = "nord"\n', stored_at=_NOW))
    service = _service(server, store)
    await service.ensure(key)

    refreshed = await _refresh_while_signing_in(key, sign_in, server, service)

    assert not isinstance(refreshed, str)
    assert refreshed.outcome is AdminConfigOutcome.FETCH_FAILED
    assert refreshed.error == "Signed in to another account"
    sign_in.principal = SIGNED_IN_PRINCIPAL
    assert await service.load(key) == 'theme = "nord"\n'
    assert store.saved == []
    assert service.failed_recently(key)
    await service.close()


@pytest.mark.asyncio
async def test_an_api_key_answer_is_held_whatever_the_sign_in() -> None:
    # An API key's principal names the key the request carried.
    sign_in = FakeSignIn()
    key = replace(_KEY, credentials=sign_in)
    server = FakeOrgConfigServer()
    server.serve('theme = "dark"\n')
    store = _Store(Cached('theme = "nord"\n', stored_at=_NOW))
    service = _service(server, store)
    await service.ensure(key)

    refreshed = await _refresh_while_signing_in(key, sign_in, server, service)

    assert refreshed == 'theme = "dark"\n'
    assert await service.load(key) == 'theme = "dark"\n'
    await service.close()


@pytest.mark.asyncio
async def test_a_follower_reads_a_refreshed_answer() -> None:
    server = FakeOrgConfigServer()
    server.serve('theme = "dark"\n')
    service = _service(server, _Store(Cached('theme = "nord"\n', stored_at=_NOW)))
    await service.ensure(_KEY)
    followed = service.followed(_KEY)
    assert followed.held() == 'theme = "nord"\n'

    await service.refresh(_KEY)

    assert followed.held() == 'theme = "dark"\n'
    await service.close()


def test_the_org_config_is_fetched_next_to_the_dedicated_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A dedicated deployment's user often configures only the API URL by hand.
    monkeypatch.setenv("MISTRAL_API_KEY", "key")
    config = VibeConfigSchema.model_validate({
        "providers": [
            {
                "name": "mistral",
                "backend": "mistral",
                "api_base": "https://api.tenant.dc.mistral.ai/v1",
                "api_key_env_var": "MISTRAL_API_KEY",
            }
        ]
    })

    key = OrgConfigService.key_for_config(config)

    assert key is not None
    assert key.base_url == "https://chat.tenant.dc.mistral.ai"


@pytest.mark.asyncio
async def test_a_new_endpoint_is_a_new_org_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Account reconciliation can move the endpoint under the same API key: the
    # policy held for the old endpoint is not served for the new one.
    monkeypatch.setattr(
        managed_config_cache,
        "MANAGED_CONFIG_CACHE_FILE",
        SimpleNamespace(path=tmp_path / "managed_config_cache.json"),
    )
    server = FakeOrgConfigServer()
    server.serve('theme = "old"\n')
    service = _service(server, DiskOrgConfigStore())
    await service.ensure(_KEY)
    moved = replace(_KEY, base_url="https://moved.example.test")

    assert await service.load(moved) is None
    assert DiskOrgConfigStore().load(moved) is None
    await service.close()
