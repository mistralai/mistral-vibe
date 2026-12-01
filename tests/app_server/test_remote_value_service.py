from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
import json
from pathlib import Path
import time
from typing import Any

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.process_services import FakeOrgConfigServer
from vibe.app_server._experiments_service import (
    DiskHeldEvalStore,
    ExperimentsKey,
    HeldEval,
)
from vibe.app_server._model_catalog_service import (
    DiskModelCatalogStore,
    ModelCatalogKey,
)
from vibe.app_server._org_config_service import (
    DiskOrgConfigStore,
    OrgConfigKey,
    OrgConfigService,
)
from vibe.app_server._remote_value_service import KeyedDiskStore
from vibe.core.config.admin_config import AdminConfigOutcome
from vibe.core.experiments.models import EvalResponse
from vibe.core.model_catalog.models import ModelCatalogResponse
from vibe.core.paths import (
    EXPERIMENT_HELD_EVAL_CACHE_FILE,
    MANAGED_CONFIG_CACHE_FILE,
    MODEL_CATALOG_CACHE_FILE,
)
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.telemetry.types import LaunchContext
from vibe.core.utils.remote_cache import Cached

_API_KEY = ApiKeyPlatformCredentialProvider.from_api_key("key")
# A user-token account other than the one ``_API_KEY`` signs in as.
_ANOTHER_ACCOUNT = "oidc:v1:another-user"


@dataclass(frozen=True)
class _Value:
    """One value's disk store and the record it writes, in the format other
    Vibe processes read. ``record`` is ``None`` when the key's record name is a
    hash; ``account`` is the key field naming the account.
    """

    path: Callable[[], Path]
    store: Callable[[], KeyedDiskStore[Any, Any]]
    key: Callable[[], Awaitable[Any]]
    value: Any
    payload: Any
    record: str | None
    account: str


async def _org_key() -> OrgConfigKey:
    return OrgConfigKey("user", base_url="https://vibe.test", credentials=_API_KEY)


async def _catalog_key() -> ModelCatalogKey:
    return ModelCatalogKey("user", "https://api.test", _API_KEY)


async def _eval_key() -> ExperimentsKey:
    key = await ExperimentsKey.of(
        build_test_vibe_config(enable_telemetry=True),
        LaunchContext(
            agent_entrypoint="cli",
            agent_version="0",
            client_name="vibe-desktop",
            client_version="0",
        ),
    )
    assert key is not None
    return key


_CATALOG = ModelCatalogResponse(models=[])
_EVAL = HeldEval(EvalResponse(), None, "pro")

_VALUES = {
    "org config": _Value(
        lambda: MANAGED_CONFIG_CACHE_FILE.path,
        DiskOrgConfigStore,
        _org_key,
        'theme = "nord"\n',
        'theme = "nord"\n',
        "user@https://vibe.test",
        "cache_key",
    ),
    "model catalog": _Value(
        lambda: MODEL_CATALOG_CACHE_FILE.path,
        DiskModelCatalogStore,
        _catalog_key,
        _CATALOG,
        _CATALOG.model_dump(mode="json"),
        "user@https://api.test",
        "credential",
    ),
    "growthbook eval": _Value(
        lambda: EXPERIMENT_HELD_EVAL_CACHE_FILE.path,
        DiskHeldEvalStore,
        _eval_key,
        _EVAL,
        {
            "response": EvalResponse().model_dump(mode="json"),
            "attributes": None,
            "user_plan": "pro",
        },
        None,
        "credential",
    ),
}


@pytest.mark.parametrize("name", list(_VALUES))
@pytest.mark.asyncio
async def test_a_record_another_process_wrote_loads(name: str) -> None:
    value = _VALUES[name]
    key = await value.key()
    record = value.record or key.disk_key
    stored_at = int(time.time())
    path = value.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            record: {"stored_at_timestamp": stored_at, "payload": value.payload}
        }),
        encoding="utf-8",
    )

    assert value.store().load(key) == Cached(value.value, stored_at=stored_at)


@pytest.mark.parametrize("name", list(_VALUES))
@pytest.mark.asyncio
async def test_a_saved_record_keeps_the_format_other_processes_read(name: str) -> None:
    value = _VALUES[name]
    key = await value.key()
    record = value.record or key.disk_key
    stored_at = int(time.time())

    value.store().save(key, Cached(value.value, stored_at=stored_at + 0.5))

    assert json.loads(value.path().read_text(encoding="utf-8")) == {
        record: {"stored_at_timestamp": stored_at, "payload": value.payload}
    }


@pytest.mark.parametrize("name", list(_VALUES))
@pytest.mark.asyncio
async def test_a_value_for_an_account_signed_out_since_is_not_written(
    name: str,
) -> None:
    # A sign-in between the fetch's end and the write makes the value another
    # account's.
    value = _VALUES[name]
    another_account = replace(await value.key(), **{value.account: _ANOTHER_ACCOUNT})

    value.store().save(another_account, Cached(value.value, stored_at=time.time()))

    assert not value.path().exists()


@pytest.mark.asyncio
async def test_a_fetch_across_a_sign_in_fails_on_the_account_before_parsing() -> None:
    # An unparsable answer fetched for an account signed out since is another
    # account's answer, not a parse failure of this one.
    server = FakeOrgConfigServer()
    server.serve("not = [toml\n")
    service = OrgConfigService(fetch=server.fetch, store=DiskOrgConfigStore())
    another_account = OrgConfigKey(
        _ANOTHER_ACCOUNT, base_url="https://vibe.test", credentials=_API_KEY
    )
    try:
        failure = await service.ensure(another_account)
        assert failure is not None
        assert failure.outcome is AdminConfigOutcome.FETCH_FAILED
        assert failure.error == "Signed in to another account"
        assert await service.load(another_account) is None
    finally:
        await service.close()
