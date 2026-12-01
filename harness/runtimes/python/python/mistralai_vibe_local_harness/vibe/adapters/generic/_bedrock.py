"""Amazon Bedrock (Anthropic) adapter.

Claude on Bedrock is reached through the Anthropic Messages API that
``bedrock-runtime`` serves under ``/anthropic/v1/messages``: the request body,
the ``anthropic-version`` header and the server-sent event stream are those of
the Anthropic API, so everything but authorization comes from
``AnthropicAdapter``. The model is a Bedrock model or inference profile ID,
such as ``eu.anthropic.claude-sonnet-5-5``.

A request is authorized in one of two ways, decided by the credential:

- AWS credentials (an access key pair, with a session token when temporary)
  sign each attempt with Signature Version 4, for the ``bedrock`` service in
  the provider's region.
- A Bedrock API key is sent in ``x-api-key``, as AWS shows for this route.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import re
from typing import ClassVar
from urllib.parse import urlsplit

from mistralai_vibe_local_harness.vibe._credentials import ProviderCredentialSnapshot
from mistralai_vibe_local_harness.vibe.adapters._sigv4 import sign_request
from mistralai_vibe_local_harness.vibe.adapters.generic._anthropic import (
    AnthropicAdapter,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._base import PreparedRequest
from mistralai_vibe_local_harness.vibe.adapters.generic._model import (
    AvailableTool,
    LLMMessage,
    StrToolChoice,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._provider import ProviderView
from mistralai_vibe_local_harness.vibe.completion_profile import (
    ReasoningSetting,
    ReasoningSupport,
)

__all__ = [
    "BedrockAnthropicAdapter",
    "bedrock_base_url",
    "bedrock_region",
    "build_bedrock_base_url",
]

_SERVICE = "bedrock"
# Signed besides Host and the X-Amz headers. Others, such as User-Agent, may be
# rewritten by a proxy without breaking the signature.
_SIGNED_HEADERS = ("content-type", "anthropic-version", "anthropic-beta")
_REGIONAL_HOST = re.compile(
    r"^bedrock-runtime(?:-fips)?\.([a-z0-9-]+)\.amazonaws\.com$"
)
_MESSAGES_PATH = "/anthropic"


def build_bedrock_base_url(region: str) -> str:
    return f"https://bedrock-runtime.{region}.amazonaws.com/anthropic"


def bedrock_base_url(provider: ProviderView) -> str:
    """The base URL requests go to: ``api_base`` as configured, else the
    regional endpoint of the signing region.

    A regional ``bedrock-runtime`` ``api_base`` whose path is not
    ``/anthropic`` is refused: Bedrock serves the Messages API only under that
    path and answers any other with a 404 that does not say why. Other hosts,
    such as VPC endpoints or proxies, are used as configured, since their path
    is theirs to choose.
    """
    api_base = provider.api_base.rstrip("/")
    if not api_base:
        return build_bedrock_base_url(bedrock_region(provider))
    parts = urlsplit(api_base)
    host = parts.hostname or ""
    if _REGIONAL_HOST.match(host) and parts.path != _MESSAGES_PATH:
        raise ValueError(
            f"api_base {provider.api_base} in provider config is a regional "
            f"bedrock-runtime endpoint without the {_MESSAGES_PATH} path, where "
            "Bedrock serves the Anthropic Messages API; set it to "
            f"https://{host}{_MESSAGES_PATH}"
        )
    return api_base


def bedrock_region(provider: ProviderView) -> str:
    """The region requests are signed for: the configured one, else the one
    named by a regional ``bedrock-runtime`` host.

    A configured region that differs from the regional host's is refused: AWS
    would answer every request signed for it with a 403 that does not say why.
    """
    host = urlsplit(provider.api_base).hostname or ""
    match = _REGIONAL_HOST.match(host)
    host_region = match.group(1) if match else None
    if provider.region:
        if host_region is not None and host_region != provider.region:
            raise ValueError(
                f"region {provider.region!r} in provider config does not match "
                f"the {host_region!r} region of api_base {host}; requests would "
                "be signed for the wrong region"
            )
        return provider.region
    if host_region is not None:
        return host_region
    raise ValueError(
        "region is required in provider config for Amazon Bedrock when api_base "
        "is not a regional bedrock-runtime endpoint"
    )


class BedrockAnthropicAdapter(AnthropicAdapter):
    """Anthropic Messages on Amazon Bedrock, signed or with a Bedrock API key."""

    endpoint: ClassVar[str] = "/v1/messages"
    # Bedrock documents only some Anthropic betas, and refuses a request naming
    # one it does not know, so none is sent unless the provider's extra headers
    # name them (``anthropic-beta``).
    BETA_FEATURES: ClassVar[str] = ""
    BINDS_THINKING_BLOCKS: ClassVar[bool] = False

    def prepare_request(  # noqa: PLR0913 - one keyword per request setting
        self,
        *,
        model_name: str,
        messages: Sequence[LLMMessage],
        temperature: float,
        tools: list[AvailableTool] | None,
        max_tokens: int | None,
        tool_choice: StrToolChoice | AvailableTool | None,
        enable_streaming: bool,
        provider: ProviderView,
        api_key: str | None = None,
        thinking: ReasoningSetting | None = None,
        top_p: float | None = None,
        reasoning_support: ReasoningSupport | None = None,
    ) -> PreparedRequest:
        prepared = super().prepare_request(
            model_name=model_name,
            messages=messages,
            temperature=temperature,
            tools=tools,
            max_tokens=max_tokens,
            tool_choice=tool_choice,
            enable_streaming=enable_streaming,
            provider=provider,
            api_key=None,
            thinking=thinking,
            top_p=top_p,
            reasoning_support=reasoning_support,
        )
        headers = {
            name: value
            for name, value in prepared.headers.items()
            if not (name == "anthropic-beta" and not value)
        }
        if api_key:
            headers["x-api-key"] = api_key
        return PreparedRequest(
            self.endpoint, headers, prepared.body, base_url=bedrock_base_url(provider)
        )

    def sign(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        credential: ProviderCredentialSnapshot,
        provider: ProviderView,
        now: datetime,
    ) -> dict[str, str]:
        aws = credential.aws
        if aws is None:
            return dict(headers)
        unsigned = {
            name: value
            for name, value in headers.items()
            if name.lower() not in {"authorization", "x-api-key"}
        }
        return unsigned | sign_request(
            method="POST",
            url=url,
            headers=unsigned.items(),
            body=body,
            credentials=aws,
            region=bedrock_region(provider),
            service=_SERVICE,
            now=now,
            signed_headers=_SIGNED_HEADERS,
        )
