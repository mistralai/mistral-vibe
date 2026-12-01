from __future__ import annotations

from vibe.core.subscriptions import github_pull_request_routing_key


def test_the_routing_key_matches_the_webhook_contract() -> None:
    # Same case as connectors-webhook's provider-contracts test_github_app.py.
    assert github_pull_request_routing_key("MistralAI/Dashboard", 40557) == (
        "github:v1:repo:mistralai/dashboard:pull_request:40557"
    )
