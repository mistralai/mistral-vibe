# 0015 Outbound TLS Trust Policy

## Decision

Every Vibe-owned connection that verifies TLS certificates must respect the
effective `enable_system_trust_store` setting.

The setting is enabled by default.

- When disabled, use the bundled Certifi roots.
- When enabled, use the operating system trust store and the bundled roots.
- In both cases, add certificates from `SSL_CERT_FILE` and `SSL_CERT_DIR`.

Resolve and apply this policy before constructing a network client, including
during bootstrap, onboarding, and browser sign-in. Vibe-owned clients must not
silently fall back to a library's default SSL context. Connections made by an
external browser or subprocess are outside this boundary, except the `uv`
subprocesses Vibe runs to check for and install updates: when the setting is
enabled, Vibe sets `UV_SYSTEM_CERTS=true` for them, and adds `--system-certs` to
the uv commands it prints, unless the user set `UV_SYSTEM_CERTS` or
`UV_NATIVE_TLS`. The install script runs before any Vibe configuration exists,
so it defaults `UV_SYSTEM_CERTS` to `true` under the same exception. Both need
uv 0.11 or later. uv receives `SSL_CERT_FILE` and `SSL_CERT_DIR` unchanged and
treats them as replacing its roots, not adding to them; the environment
variable also overrides a `system-certs` setting in the user's `uv.toml`.

## Client Certificate

The effective `client_cert`, `client_key` and `client_key_passphrase` settings
name one PEM client certificate for the process. When `client_cert` is set,
every Vibe-owned TLS context loads it, and the Harness Runtime's contexts for
model providers, MCP servers and the connector gateway load the same one. A
server that does not request a client certificate never receives it, so one
identity serves every connection. A certificate that fails to load is logged
without the passphrase, and connections continue without one; a missing
passphrase never prompts. Contexts are rebuilt when the certificate files
change, so clients built after a renewal present the new certificate; a client
built before it, such as an open MCP session or a long-lived Vibe service
client, keeps the old one until it is rebuilt or the process restarts.

These connections do not take Vibe's SSL context and do not present it: the
realtime transcription websocket (the Mistral SDK opens it), the Sentry crash
report transport, the `uv` subprocesses of updates, and the Rust terminal UI's
own requests.

Like the trust store, the certificate belongs to the process: it is applied
before a network client is built, and a multiplexed app-server refuses a run
whose config names another one. The passphrase is redacted from config views
and hidden from the settings UI.

## Rationale

Users behind TLS-inspecting corporate proxies depend on private certificate
authorities installed in the system trust store. Applying the setting only
after authentication makes the authentication connection fail before Vibe can
start.

AI gateways that admit only known clients identify them by certificate
(mTLS). Presenting the certificate on every connection, instead of per
provider, keeps one place to configure it and lets the gateway sit in front of
any of Vibe's endpoints.

## Strict chain validation

Every trust context, with the system trust store or without, sets
`VERIFY_X509_PARTIAL_CHAIN`, the Python 3.13+ `ssl.create_default_context()`
default: a trusted intermediate, such as a corporate issuing CA in
`SSL_CERT_FILE` or `SSL_CERT_DIR`, anchors a chain without its root. Python
3.12 does not set it, so Vibe never relies on that default. The trade-off is
that a trusted intermediate is no longer bound by its root's constraints or
distrust; Vibe accepts it for parity with Python 3.13+, and because users and
administrators choose what these stores hold. On macOS and Windows, `truststore`
verifies through the operating system, which ignores OpenSSL flags.

In the CLI (`vibe/utils/http.py`), the Certifi path, used when
`enable_system_trust_store` is off, also sets `VERIFY_X509_STRICT`, so it
validates chains against stricter RFC 5280 rules (SKID/AKID presence and
matching, critical BasicConstraints on CAs, CA KeyUsage) on every supported
Python version. The system-trust-store path does not. A private CA chain that a
lenient client accepts can therefore be rejected with the setting off; affected
users should turn it back on or issue a compliant CA. Vibe keeps the stricter
validation deliberately. The Harness Runtime validates less strictly: it never
sets `VERIFY_X509_STRICT`, and it layers certifi on top of the platform roots
instead of replacing them.
The model catalogue lookup (`GET /v1/models/{model}`) goes to the inference
provider's server, so it takes the Harness Runtime's context, as completions
do: a server completions reach must not fail the lookup.

## Agent Guidance

- Use Vibe's shared HTTP/TLS helpers for Vibe-owned clients.
- Apply the effective trust policy and client certificate before creating or
  caching a client.
- Add a test with `enable_system_trust_store = true` for new bootstrap or
  connection paths.

## Flag To User When

- A dependency cannot accept Vibe's SSL context or equivalent trust policy.
- A connection must be created before effective configuration is available.
