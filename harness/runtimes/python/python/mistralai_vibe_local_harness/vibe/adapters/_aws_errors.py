"""AWS error types that refuse the request's credential itself.

AWS answers HTTP 403 both for keys it no longer accepts, such as expired
temporary credentials or an unknown access key, and for a permission the keys
lack, such as ``AccessDeniedException`` or a model the account cannot use.
Only the first is fixed by new keys, so only it counts as a refused credential.
"""

from __future__ import annotations

from collections.abc import Mapping
from http import HTTPStatus

from mistralai_vibe_local_harness.vibe.adapters._provider_failure import ProviderFailure

__all__ = ["refuses_aws_credential"]

# Each is documented as HTTP 403 for a security token or access key AWS does
# not accept. Left out on purpose: ``IncompleteSignature`` and
# ``SignatureDoesNotMatch`` point at how the request was signed, and
# ``RequestExpired`` at the clock; new keys would be refused the same way.
_REFUSED_CREDENTIAL_TYPES = frozenset({
    "ExpiredTokenException",
    "InvalidClientTokenId",
    "UnrecognizedClientException",
})
_ERROR_TYPE_HEADER = "x-amzn-errortype"


def refuses_aws_credential(failure: ProviderFailure) -> bool:
    """Whether an AWS 403 says the keys themselves are expired or unknown.

    AWS names the error in the ``x-amzn-ErrorType`` response header, in the
    body's ``__type``, or in both. A 403 naming another type, or none, is a
    refusal that new keys would not change.
    """
    response = failure.response
    if response is None or response.status != HTTPStatus.FORBIDDEN:
        return False
    named = (_header(response.headers, _ERROR_TYPE_HEADER), failure.error_type)
    return any(
        _error_code(value) in _REFUSED_CREDENTIAL_TYPES for value in named if value
    )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((value for key, value in headers.items() if key.lower() == name), None)


def _error_code(value: str) -> str:
    # ``ExpiredTokenException:http://...`` in the header and
    # ``com.amazon.coral.service#ExpiredTokenException`` in the body both
    # name ``ExpiredTokenException``.
    return value.split(":", 1)[0].rsplit("#", 1)[-1].strip()
