from __future__ import annotations

__all__ = ["github_pull_request_routing_key"]


# Copied from connectors-webhook's `webhook_provider_contracts/github_app.py`:
# webhook deliveries are routed by this key, so the two must stay identical.
def github_pull_request_routing_key(
    repository_full_name: str, pull_request_number: int
) -> str:
    return f"github:v1:repo:{repository_full_name.lower()}:pull_request:{pull_request_number}"
