from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_billing_gateway import FakeBillingGateway
from vibe.app_server._account import AccountController
from vibe.app_server._billing import (
    BillingRead,
    BudgetDetail,
    BudgetResult,
    BudgetWindow,
    HttpBillingGateway,
    SubscriptionResult,
)
from vibe.app_server._sign_in_endpoints import SignInEndpoints
from vibe.app_server.models import (
    AccountBudgetView,
    AccountBudgetWindowView,
    AccountPlanKind,
    AccountStatus,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialFactory,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.types import Backend
from vibe.setup.auth.whoami import WhoAmIResult

_API = "https://api.test/v1"
_SECRET = ApiKeyPlatformCredentialProvider.from_api_key("secret")


async def _sent_bearer(credentials: PlatformCredentialProvider, url: str) -> str:
    snapshot = await credentials.resolve(PlatformCredentialTarget(url))
    assert isinstance(snapshot, PlatformCredentialSnapshot)
    return snapshot.headers["Authorization"]


# Producer: dashboard billing_api_public (BudgetOUTJSON / SubscriptionOUTJSON).
_SUBSCRIPTION = {
    "plan_name": "INDIVIDUAL",
    "payg_enabled": True,
    "vibe_payg_enabled": True,
    "enterprise": False,
}
_BUDGET = {
    "vibe_budget": {
        "usage_percentage": 42.5,
        "initial_budget": 300.0,
        "currency": "EUR",
        "reset_at": "2026-11-01T00:00:00Z",
        "payg_enabled": False,
    },
    "api_budget": {
        "usage_percentage": 3.0,
        "initial_budget": 50.0,
        "currency": "EUR",
        "reset_at": "2026-11-01T00:00:00Z",
    },
}
# The same route once Billing lists each budget's windows; `resets_at` is null
# for a window that starts with the user's next request.
_WEEK = {
    "name": "week",
    "counts_for": "user",
    "amount": 100.0,
    "used": 70.0,
    "usage_percentage": 70.0,
    "resets_at": "2026-11-09T09:00:00Z",
}
# A window the clients do not show.
_DAY = {
    "name": "day",
    "counts_for": "user",
    "amount": 50.0,
    "used": 0.0,
    "usage_percentage": 0.0,
    "resets_at": None,
}
_BUDGET_WITH_WINDOWS = {
    "vibe_budget": {
        "usage_percentage": 42.5,
        "initial_budget": 300.0,
        "currency": "EUR",
        "reset_at": "2026-11-01T00:00:00Z",
        "payg_enabled": False,
        "windows": [
            {
                "name": "month",
                "counts_for": "customer",
                "amount": 300.0,
                "used": 127.5,
                "usage_percentage": 42.5,
                "resets_at": "2026-11-01T00:00:00Z",
            },
            _WEEK,
            _DAY,
        ],
    }
}


async def _read_budget(respx_mock, body: object) -> BudgetDetail | None:
    respx_mock.get(f"{_API}/billing/subscription").mock(
        return_value=httpx.Response(200, json=_SUBSCRIPTION)
    )
    respx_mock.get(f"{_API}/billing/budget").mock(
        return_value=httpx.Response(200, json=body)
    )
    read = await HttpBillingGateway().read(api_base=_API, credentials=_SECRET)
    return read.budget.vibe_budget if read.budget else None


@pytest.mark.asyncio
async def test_http_billing_gateway_reads_both_routes_on_the_api_base(
    respx_mock,
) -> None:
    subscription = respx_mock.get(f"{_API}/billing/subscription").mock(
        return_value=httpx.Response(200, json=_SUBSCRIPTION)
    )
    budget = respx_mock.get(f"{_API}/billing/budget").mock(
        return_value=httpx.Response(200, json=_BUDGET)
    )

    read = await HttpBillingGateway().read(api_base=_API, credentials=_SECRET)

    assert read.subscription == SubscriptionResult(
        plan_name="INDIVIDUAL", vibe_payg_enabled=True
    )
    assert read.budget is not None and read.budget.vibe_budget is not None
    assert read.budget.vibe_budget.usage_percentage == 42.5
    assert read.budget.vibe_budget.payg_enabled is False
    assert read.budget.vibe_budget.windows == []
    for route in (subscription, budget):
        assert route.calls.last.request.headers["Authorization"] == "Bearer secret"


@pytest.mark.asyncio
async def test_http_billing_gateway_reads_a_budget_without_its_amounts(
    respx_mock,
) -> None:
    # Billing removes the amounts on 15 Jan 2027 (BILL-1927): `included` stays.
    vibe = {
        key: value
        for key, value in _BUDGET["vibe_budget"].items()
        if key != "initial_budget"
    }
    detail = await _read_budget(respx_mock, {"vibe_budget": {**vibe, "included": True}})

    assert detail is not None
    assert detail.included is True
    assert detail.initial_budget is None
    assert detail.has_allowance


@pytest.mark.asyncio
async def test_http_billing_gateway_reads_the_budget_windows(respx_mock) -> None:
    detail = await _read_budget(respx_mock, _BUDGET_WITH_WINDOWS)

    assert detail is not None
    assert detail.usage_percentage == 42.5
    assert detail.windows == [
        BudgetWindow(
            name="month", usage_percentage=42.5, resets_at="2026-11-01T00:00:00Z"
        ),
        BudgetWindow(
            name="week", usage_percentage=70.0, resets_at="2026-11-09T09:00:00Z"
        ),
        BudgetWindow(name="day", usage_percentage=0.0, resets_at=None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("windows", "expected"),
    [
        (None, []),
        ("not a list", []),
        (
            [{"name": "week"}, "not a window", _DAY],
            [BudgetWindow(name="day", usage_percentage=0.0)],
        ),
    ],
)
async def test_http_billing_gateway_keeps_the_month_past_malformed_windows(
    respx_mock, windows: object, expected: list[BudgetWindow]
) -> None:
    body = {"vibe_budget": {**_BUDGET["vibe_budget"], "windows": windows}}

    detail = await _read_budget(respx_mock, body)

    assert detail is not None
    assert detail.usage_percentage == 42.5
    assert detail.windows == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404, 500])
async def test_http_billing_gateway_keeps_a_route_that_answers(
    respx_mock, status_code: int
) -> None:
    """A member without the usage permission gets 403 on /budget only."""
    respx_mock.get(f"{_API}/billing/subscription").mock(
        return_value=httpx.Response(200, json=_SUBSCRIPTION)
    )
    respx_mock.get(f"{_API}/billing/budget").mock(
        return_value=httpx.Response(status_code)
    )

    read = await HttpBillingGateway().read(api_base=_API, credentials=_SECRET)

    assert read.subscription is not None
    assert read.budget is None


@pytest.mark.asyncio
async def test_http_billing_gateway_tolerates_older_and_broken_bodies(
    respx_mock,
) -> None:
    respx_mock.get(f"{_API}/billing/subscription").mock(
        return_value=httpx.Response(
            200, json={"plan_name": "TEAM", "vibe_payg_enabled": None}
        )
    )
    respx_mock.get(f"{_API}/billing/budget").mock(
        return_value=httpx.Response(200, text="not json")
    )

    read = await HttpBillingGateway().read(api_base=_API, credentials=_SECRET)

    assert read.subscription == SubscriptionResult(plan_name="TEAM")
    assert read.budget is None


class _UserToken:
    """A signed-in user's ID token with its tenant, as Desktop or the CLI
    session resolves it.
    """

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        del target
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={
                "Authorization": "Bearer id-token",
                "x-external-organization-id": "org",
            },
            cache_namespace="oidc_id_token:test",
            revision="revision",
        )

    async def reject(
        self, target: PlatformCredentialTarget, **_: object
    ) -> PlatformCredentialResult:
        return PlatformCredentialRequired(reason="rejected")


@pytest.mark.asyncio
async def test_http_billing_gateway_signs_in_with_the_connection_user_token(
    respx_mock,
) -> None:
    """A signed-in connection reads billing with its own token and tenant."""
    route = respx_mock.get(f"{_API}/billing/subscription").mock(
        return_value=httpx.Response(200, json=_SUBSCRIPTION)
    )
    respx_mock.get(f"{_API}/billing/budget").mock(return_value=httpx.Response(403))

    read = await HttpBillingGateway().read(api_base=_API, credentials=_UserToken())

    assert read.subscription is not None
    sent = route.calls.last.request.headers
    assert sent["Authorization"] == "Bearer id-token"
    assert sent["x-external-organization-id"] == "org"


@pytest.mark.asyncio
async def test_http_billing_gateway_can_skip_the_budget(respx_mock) -> None:
    respx_mock.get(f"{_API}/billing/subscription").mock(
        return_value=httpx.Response(200, json=_SUBSCRIPTION)
    )
    budget = respx_mock.get(f"{_API}/billing/budget")

    read = await HttpBillingGateway().read(
        api_base=_API, credentials=_SECRET, with_budget=False
    )

    assert read.subscription is not None
    assert read.budget is None
    assert not budget.called


@pytest.mark.asyncio
async def test_http_billing_gateway_survives_a_network_failure(respx_mock) -> None:
    respx_mock.get(f"{_API}/billing/subscription").mock(
        side_effect=httpx.ConnectError("down")
    )
    respx_mock.get(f"{_API}/billing/budget").mock(
        side_effect=httpx.ConnectError("down")
    )

    assert (
        await HttpBillingGateway().read(api_base=_API, credentials=_SECRET)
        == BillingRead()
    )


def _controller(
    whoami: WhoAmIResult, billing: BillingRead, *, mistral_model: bool = True
) -> tuple[AccountController, FakeBillingGateway]:
    config = build_test_vibe_config()
    if not mistral_model:
        object.__setattr__(config, "is_active_model_mistral", lambda: False)
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
    )
    gateway = MagicMock(read=AsyncMock(return_value=whoami))
    billing_gateway = FakeBillingGateway(billing)
    return AccountController(
        host, gateway, billing_gateway=billing_gateway
    ), billing_gateway


def _budget(
    usage: float,
    *,
    payg: bool | None = None,
    initial: float | None = 300.0,
    included: bool | None = None,
):
    return BudgetResult(
        vibe_budget=BudgetDetail(
            usage_percentage=usage,
            included=included,
            initial_budget=initial,
            payg_enabled=payg,
        )
    )


_CHAT_TEAM = WhoAmIResult(plan_type=AccountPlanKind.CHAT, plan_name="TEAM")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subscription", "title"),
    [
        (None, "Team"),
        (SubscriptionResult(plan_name="INDIVIDUAL"), "Pro"),
        (SubscriptionResult(plan_name="MAX"), "Max"),
        (SubscriptionResult(plan_name="EDU"), "Student"),
        (SubscriptionResult(plan_name="FREE"), "Free"),
        (SubscriptionResult(plan_name="FUTURE"), "Team"),
        # Pay-as-you-go reads in the footer's usage gauge, not in the title.
        (SubscriptionResult(plan_name="TEAM", vibe_payg_enabled=True), "Team"),
    ],
)
async def test_a_vibe_key_titles_its_plan_from_billing(
    subscription: SubscriptionResult | None, title: str
) -> None:
    controller, _ = _controller(_CHAT_TEAM, BillingRead(subscription=subscription))

    view = await controller.read()

    assert view.status is AccountStatus.READY
    assert view.plan is not None and view.plan.title == title


@pytest.mark.asyncio
async def test_a_vibe_key_carries_its_monthly_usage() -> None:
    controller, gateway = _controller(
        _CHAT_TEAM,
        BillingRead(
            subscription=SubscriptionResult(plan_name="TEAM", vibe_payg_enabled=True),
            budget=_budget(64.0),
        ),
    )

    view = await controller.read()

    assert view.budget == AccountBudgetView(usage_percentage=64.0, payg_enabled=True)
    [(api_base, credentials, with_budget)] = gateway.calls
    assert (api_base, with_budget) == ("https://api.mistral.ai/v1", True)
    assert await _sent_bearer(credentials, api_base) == "Bearer mock"


@pytest.mark.asyncio
async def test_a_vibe_key_carries_only_the_week_inside_its_month() -> None:
    """The view's own fields are the month, and the clients show no other window."""
    controller, _ = _controller(
        _CHAT_TEAM,
        BillingRead(budget=BudgetResult.model_validate(_BUDGET_WITH_WINDOWS)),
    )

    view = await controller.read()

    assert view.budget == AccountBudgetView(
        usage_percentage=42.5,
        reset_at="2026-11-01T00:00:00Z",
        windows=[
            AccountBudgetWindowView(
                name="week", usage_percentage=70.0, resets_at="2026-11-09T09:00:00Z"
            )
        ],
    )


def test_a_budget_without_windows_keeps_its_wire_shape() -> None:
    budget = AccountBudgetView(usage_percentage=64.0, payg_enabled=True)

    assert budget.model_dump(mode="json") == {
        "usagePercentage": 64.0,
        "resetAt": None,
        "paygEnabled": True,
    }


@pytest.mark.asyncio
async def test_another_model_keeps_the_plan_title_but_never_asks_for_the_budget() -> (
    None
):
    """The budget only counts usage on the Mistral key, so a session on another model skips it."""
    controller, gateway = _controller(
        _CHAT_TEAM,
        BillingRead(
            subscription=SubscriptionResult(plan_name="INDIVIDUAL"),
            budget=_budget(64.0),
        ),
        mistral_model=False,
    )

    view = await controller.read()

    assert view.status is AccountStatus.UNAVAILABLE
    assert view.plan is not None and view.plan.title == "Pro"
    assert view.budget is None
    assert [with_budget for *_, with_budget in gateway.calls] == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget", "expected"),
    [
        (None, None),
        (BudgetResult(), None),
        (_budget(10.0, initial=0.0), None),
        (
            _budget(-3.0, payg=True),
            AccountBudgetView(usage_percentage=0.0, payg_enabled=True),
        ),
        (_budget(130.0, payg=False), AccountBudgetView(usage_percentage=130.0)),
        # `included` decides once Billing sends it; the amount, removed on
        # 15 Jan 2027, is read only from a Billing that predates it.
        (
            _budget(25.0, initial=None, included=True),
            AccountBudgetView(usage_percentage=25.0),
        ),
        (_budget(25.0, initial=None, included=False), None),
        (_budget(25.0, initial=300.0, included=False), None),
        (
            _budget(25.0, initial=0.0, included=True),
            AccountBudgetView(usage_percentage=25.0),
        ),
        (_budget(25.0, initial=None), None),
    ],
)
async def test_a_budget_shows_only_when_vibe_has_an_allowance(
    budget: BudgetResult | None, expected: AccountBudgetView | None
) -> None:
    controller, _ = _controller(_CHAT_TEAM, BillingRead(budget=budget))

    assert (await controller.read()).budget == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("whoami", "title"),
    [
        (
            WhoAmIResult(plan_type=AccountPlanKind.API, plan_name="PAY_AS_YOU_GO"),
            "Pay-as-you-go",
        ),
        (WhoAmIResult(plan_type=AccountPlanKind.API, plan_name=""), None),
        (
            WhoAmIResult(plan_type=AccountPlanKind.MISTRAL_CODE, plan_name="E"),
            "Mistral Code Enterprise",
        ),
    ],
)
async def test_other_keys_keep_their_whoami_plan_and_show_no_budget(
    whoami: WhoAmIResult, title: str | None
) -> None:
    """Billing describes the organization's chat plan, not a workspace or Codestral key."""
    controller, _ = _controller(
        whoami,
        BillingRead(
            subscription=SubscriptionResult(plan_name="FREE"), budget=_budget(50.0)
        ),
    )

    view = await controller.read()

    assert view.plan is not None and view.plan.title == title
    assert view.budget is None


class _HangingBillingGateway:
    """Never answers; records whether a read was left running."""

    def __init__(self) -> None:
        self.pending = 0

    async def read(
        self,
        *,
        api_base: str,
        credentials: PlatformCredentialProvider,
        with_budget: bool = True,
    ) -> BillingRead:
        self.pending += 1
        try:
            await asyncio.Event().wait()
        finally:
            self.pending -= 1
        raise AssertionError("unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "whoami",
    [
        WhoAmIResult(plan_type=AccountPlanKind.API, plan_name="PAY_AS_YOU_GO"),
        WhoAmIResult(plan_type=AccountPlanKind.MISTRAL_CODE, plan_name="E"),
    ],
)
async def test_other_keys_never_wait_for_billing(whoami: WhoAmIResult) -> None:
    controller, _ = _controller(whoami, BillingRead())
    hanging = _HangingBillingGateway()
    controller._billing_gateway = hanging

    view = await asyncio.wait_for(controller.read(), 1.0)

    assert view.status is AccountStatus.READY
    assert hanging.pending == 0


@pytest.mark.asyncio
async def test_a_vibe_key_stops_waiting_for_a_billing_api_that_never_answers(
    monkeypatch,
) -> None:
    monkeypatch.setattr("vibe.app_server._account._BILLING_GRACE_SECONDS", 0.05)
    controller, _ = _controller(_CHAT_TEAM, BillingRead())
    hanging = _HangingBillingGateway()
    controller._billing_gateway = hanging

    view = await asyncio.wait_for(controller.read(), 1.0)

    assert view.plan is not None and view.plan.title == "Team"
    assert view.budget is None
    assert hanging.pending == 0


@pytest.mark.asyncio
async def test_a_failing_billing_gateway_leaves_the_account_read_intact() -> None:
    controller, gateway = _controller(_CHAT_TEAM, BillingRead())
    gateway.read = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    view = await controller.read()

    assert view.status is AccountStatus.READY
    assert view.plan is not None and view.plan.title == "Team"
    assert view.budget is None


class _SignedIn:
    """A Desktop connection's credential, signed in to a self-hosted server."""

    def sign_in_endpoints(self) -> SignInEndpoints | None:
        return SignInEndpoints.from_audience("https://api.mais.example")

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        del target
        return PlatformCredentialRequired(reason="missing")


def _self_hosted(
    shape: str,
) -> tuple[VibeConfigSchema, PlatformCredentialFactory | None]:
    """A session on a self-hosted server: signed in to it, as a Desktop
    connection to an on-prem server is, or with a console the user set off
    ``mistral.ai``.
    """
    if shape == "console":
        return build_test_vibe_config(
            console_base_url="https://console.mais.example"
        ), None
    signed_in = _SignedIn()
    credentials: Any = lambda _env_var: signed_in
    return build_test_vibe_config(), credentials


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["signed-in", "console"])
async def test_a_self_hosted_server_reads_no_account_or_billing(shape: str) -> None:
    """*Prepare*: A session on a self-hosted server, whose console takes only a
    browser session and whose API serves no billing.
    *Do*: Read the account.
    *Assert*: Neither the account nor billing is read, the view carries no
    plan or usage, so no plan UI shows, and the host reports no plan.
    """
    # Prepare
    config, credentials = _self_hosted(shape)
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
        clear_account_whoami=AsyncMock(),
        mark_account_without_plan=AsyncMock(),
    )
    gateway = MagicMock(read=AsyncMock(return_value=_CHAT_TEAM))
    billing_gateway = FakeBillingGateway(BillingRead(budget=_budget(64.0)))
    controller = AccountController(
        host, gateway, billing_gateway=billing_gateway, credentials=credentials
    )

    # Do
    view = await controller.read()

    # Assert
    assert view.status is AccountStatus.UNAVAILABLE
    assert (view.plan, view.budget, view.api_key) == (None, None, None)
    gateway.read.assert_not_awaited()
    assert billing_gateway.calls == []
    host.mark_account_without_plan.assert_awaited_once_with()
    # Not the sign-out clear, which would wipe the user and tenant.
    host.clear_account_whoami.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_missing_key_on_a_self_hosted_console_still_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A self-hosted console, a Mistral provider and model, no key.
    *Do*: Read the account.
    *Assert*: The view asks for the key, as anywhere else.
    """
    # Prepare
    config, credentials = _self_hosted("console")
    monkeypatch.setattr(
        "vibe.app_server._account.mistral_credentials", lambda *_args: None
    )
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        mark_account_without_plan=AsyncMock(),
    )
    controller = AccountController(host, MagicMock(), credentials=credentials)

    # Do
    view = await controller.read()

    # Assert
    assert view.status is AccountStatus.MISSING_KEY
    host.mark_account_without_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_self_hosted_server_offers_no_oidc_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A CLI session on a self-hosted server, with OIDC and the
    migration rollout on.
    *Do*: Check OIDC migration eligibility.
    *Assert*: Not eligible, decided before the key is checked against the
    console's account read.
    """
    # Prepare
    monkeypatch.setattr("vibe.setup.auth._oidc_config.oidc_enabled", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_migration.oidc_migration_rollout_enabled",
        lambda *_args, **_kwargs: True,
    )
    console_key = AsyncMock(return_value="key")
    monkeypatch.setattr("vibe.app_server._account._api_key", console_key)
    config, credentials = _self_hosted("signed-in")
    host = MagicMock(config=config, config_orchestrator=MagicMock(config=config))
    gateway = MagicMock(read=AsyncMock(return_value=_CHAT_TEAM))
    controller = AccountController(
        host, gateway, credentials=credentials, client_entrypoint=lambda: "cli"
    )

    # Do
    eligibility = await controller.check_oidc_migration_eligibility()

    # Assert
    assert not eligibility.eligible
    console_key.assert_not_awaited()
    gateway.read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin_rewrite", [True, False])
async def test_a_split_horizon_console_keeps_its_plan_and_tenant_domains(
    origin_rewrite: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An API key whose console is a proxy off ``mistral.ai`` (a
    split-horizon deployment such as SAP Cloud Connector), on a provider that
    rewrites the browser sign-in origin, or not.
    *Do*: Read the account.
    *Assert*: With the rewrite, the plan is read through the proxy and the
    tenant domains are reconciled, as before; without it, the console counts
    as self-hosted and neither happens.
    """
    # Prepare
    base = build_test_vibe_config()
    providers = [
        provider.model_copy(
            update={"browser_auth_allow_origin_rewrite": origin_rewrite}
        )
        if provider.backend is Backend.MISTRAL
        else provider
        for provider in base.providers
    ]
    config = build_test_vibe_config(
        console_base_url="https://connector.acme.internal:443", providers=providers
    )
    reconcile = AsyncMock()
    monkeypatch.setattr("vibe.app_server._account.reconcile_tenant_domains", reconcile)
    host = MagicMock(
        config=config,
        config_orchestrator=MagicMock(config=config),
        apply_account_whoami=AsyncMock(),
        mark_account_without_plan=AsyncMock(),
    )
    gateway = MagicMock(read=AsyncMock(return_value=_CHAT_TEAM))
    controller = AccountController(
        host, gateway, billing_gateway=FakeBillingGateway(BillingRead())
    )

    # Do
    view = await controller.read()

    # Assert
    if origin_rewrite:
        assert view.plan is not None and view.plan.title == "Team"
        gateway.read.assert_awaited()
        reconcile.assert_awaited_once()
        host.mark_account_without_plan.assert_not_awaited()
    else:
        assert view.plan is None
        gateway.read.assert_not_awaited()
        reconcile.assert_not_awaited()
        host.mark_account_without_plan.assert_awaited_once_with()
