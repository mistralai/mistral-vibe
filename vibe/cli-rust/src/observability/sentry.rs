//! Crash reporting. Mirrors `vibe/observability/sentry.py`.
//!
//! The config gate (`crashReportsEnabled`: telemetry on and a deployment that is
//! not self-hosted) only arrives over the wire at Ready, so the startup window
//! before it (spawn, handshake, startup failure, `--setup`) holds its reports
//! on disk (`held_reports`), whatever the DSN, the operator's `SENTRY_DSN` too.
//! `apply_ready_gate` then rebinds or drops the client, and sends or deletes
//! what was held, also by earlier launches that never reached Ready. `flush`
//! ships on every exit path.

use std::collections::BTreeMap;
use std::sync::{Arc, LazyLock, Mutex};

use sentry::protocol::{Event, Value};
use sentry::{ClientOptions, TransportFactory};

use crate::observability::held_reports::{self, HoldTransport};
use crate::observability::scrub::scrub_paths;

/// Compiled-in DSN, injected at release time.
const CLI_SENTRY_DSN: Option<&str> = None;
/// Own server name: Rust is a delivery surface beside `vibe-cli`, not the same one.
const SERVER_NAME: &str = "vibe-rs";

/// POSIX EIO. `io::Error` maps it to `ErrorKind::Uncategorized`, which cannot be
/// matched, so the raw number is the stable handle.
const EIO: i32 = 5;

static GUARD: Mutex<Option<sentry::ClientInitGuard>> = Mutex::new(None);

/// Random per process and never persisted: alerts count affected launches, not events.
static LAUNCH_ID: LazyLock<String> = LazyLock::new(|| uuid::Uuid::new_v4().to_string());

/// Locks `GUARD` recovering from poison: poison means a panic under the lock,
/// the payload is still valid, and flush-on-panic matters most.
fn lock() -> std::sync::MutexGuard<'static, Option<sentry::ClientInitGuard>> {
    GUARD.lock().unwrap_or_else(|err| err.into_inner())
}

/// `SENTRY_DSN` overrides the compiled-in DSN, so a dev build can point at its
/// own project without a rebuild. Checked here rather than left to the SDK's
/// `apply_defaults` so a DSN-less run never pays for `sentry::init`.
fn env_dsn() -> Option<String> {
    std::env::var("SENTRY_DSN")
        .ok()
        .filter(|value| !value.is_empty())
}

/// Hands this binary's DSN to the app-server it spawns, so a launch reports to one project.
pub const CRASH_REPORT_DSN_ENV: &str = "VIBE_CRASH_REPORT_DSN";

pub fn dsn() -> Option<String> {
    env_dsn().or_else(|| CLI_SENTRY_DSN.map(str::to_owned))
}

/// The environment broke, not Vibe; matched on errno, as `strerror` text is localized.
pub fn is_environmental(error: &anyhow::Error) -> bool {
    error
        .chain()
        .filter_map(|cause| cause.downcast_ref::<std::io::Error>())
        .any(|io| {
            matches!(
                io.kind(),
                std::io::ErrorKind::BrokenPipe
                    | std::io::ErrorKind::StorageFull
                    | std::io::ErrorKind::OutOfMemory
                    | std::io::ErrorKind::WouldBlock
            ) || io.raw_os_error() == Some(EIO)
                || io.raw_os_error().is_some_and(is_windows_environmental)
        })
}

/// Uncategorized Windows codes: no process at the pipe's end (233), no system resources (1450).
#[cfg(windows)]
fn is_windows_environmental(code: i32) -> bool {
    matches!(code, 233 | 1450)
}

#[cfg(not(windows))]
fn is_windows_environmental(_code: i32) -> bool {
    false
}

fn before_send(mut event: Event<'static>) -> Option<Event<'static>> {
    scrub_event(&mut event);
    Some(event)
}

/// Drops IP and breadcrumbs, sets the launch id as user, then scrubs every path.
pub fn scrub_event(event: &mut Event<'static>) {
    let user = event.user.get_or_insert_with(Default::default);
    user.ip_address = None;
    user.id = Some(LAUNCH_ID.clone());
    event.breadcrumbs.values.clear();
    scrub_named_fields(event);
    scrub_every_field(event);
}

/// The floor: applied unconditionally so a failed round-trip below still leaves
/// the fields most likely to carry a path scrubbed.
fn scrub_named_fields(event: &mut Event<'static>) {
    event.message = event.message.as_deref().map(scrub_paths);
    for exception in &mut event.exception {
        exception.value = exception.value.as_deref().map(scrub_paths);
    }
    for value in event.extra.values_mut() {
        scrub_value(value);
    }
}

/// Scrub the whole event over its serialized form, which is what reaches
/// Sentry, so stack frame `abs_path`,
/// threads, contexts and tags are covered rather than enumerated.
fn scrub_every_field(event: &mut Event<'static>) {
    let Ok(mut value) = serde_json::to_value(&*event) else {
        return;
    };
    scrub_value(&mut value);
    if let Ok(scrubbed) = serde_json::from_value(value) {
        *event = scrubbed;
    }
}

fn scrub_value(value: &mut Value) {
    match value {
        Value::String(text) => *text = scrub_paths(text),
        Value::Array(items) => items.iter_mut().for_each(scrub_value),
        Value::Object(fields) => fields.values_mut().for_each(scrub_value),
        _ => {}
    }
}

/// Binds a client before the app-server spawns, so spawn, handshake and
/// startup failures are captured, held until Ready.
pub fn init_pre_ready(headless: bool, tags: BTreeMap<String, String>) -> bool {
    let Some(dir) = held_reports::dir() else {
        return false;
    };
    bind(Some(HoldTransport::factory(dir)), headless, tags)
}

/// Ready's gate: binds or drops the client, then sends or deletes the held reports.
pub fn apply_ready_gate(enabled: bool, tags: BTreeMap<String, String>) {
    // `sentry::init` binds the current hub, so its client is the one just bound.
    let client = init_sentry(enabled, false, tags)
        .then(|| sentry::Hub::current().client())
        .flatten();
    // A DSN-less build has nothing to send them with: they wait.
    if enabled && client.is_none() {
        return;
    }
    held_reports::release(enabled, |envelope| {
        if let Some(client) = &client {
            client.send_envelope(envelope);
        }
    });
}

/// Returns whether a client was bound; false when disabled or DSN-less.
pub fn init_sentry(enabled: bool, headless: bool, tags: BTreeMap<String, String>) -> bool {
    if !enabled {
        // The config gate is authoritative: a pre-ready client unbinds.
        drop_client();
        return false;
    }
    bind(None, headless, tags)
}

/// `transport` overrides the SDK's HTTP one.
fn bind(
    transport: Option<Arc<dyn TransportFactory>>,
    headless: bool,
    tags: BTreeMap<String, String>,
) -> bool {
    let Some(dsn) = dsn().and_then(|dsn| dsn.parse().ok()) else {
        return false;
    };
    let mut options = ClientOptions::default();
    options.dsn = Some(dsn);
    options.transport = transport;
    // `environment` stays unset: the SDK fills it from `SENTRY_ENVIRONMENT`,
    // falling back to development/production by build profile.
    options.release = Some(format!("vibe@{}", env!("CARGO_PKG_VERSION")).into());
    options.server_name = Some(SERVER_NAME.into());
    options.send_default_pii = false;
    options.attach_stacktrace = true;
    options.before_send = Some(std::sync::Arc::new(before_send));
    let guard = sentry::init(options);
    if !guard.is_enabled() {
        return false;
    }
    let global_tags: Vec<(String, String)> = [
        ("headless".to_owned(), headless.to_string()),
        ("os".to_owned(), std::env::consts::OS.to_owned()),
        ("arch".to_owned(), std::env::consts::ARCH.to_owned()),
    ]
    .into_iter()
    .chain(tags)
    .collect();
    sentry::configure_scope(|scope| {
        for (key, value) in global_tags {
            scope.set_tag(&key, value);
        }
    });
    // The hub binds inside `sentry::init`, so the swap never leaves it
    // clientless; the old guard drops only once the lock releases, so its
    // drain cannot stall other lock users or re-enter the held lock.
    let old = lock().replace(guard);
    drop(old);
    true
}

/// Unbinds the client: the guard's drop drains (bounded by the SDK's shutdown
/// timeout) and closes the transport, so later captures are no-ops. The drain
/// runs outside the lock for the same reason as the swap in `init_sentry`.
fn drop_client() {
    let old = lock().take();
    drop(old);
}

/// Whether a client is currently bound; asserts the lifecycle in tests.
pub fn is_bound() -> bool {
    lock().is_some()
}

/// Logs every panic to the file sink; the tracing bridge turns it into a Sentry
/// event once a client is bound. Installed before the terminal goes raw.
pub fn install_panic_hook() {
    let previous = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let payload = info
            .payload()
            .downcast_ref::<&str>()
            .map(|value| (*value).to_owned())
            .or_else(|| info.payload().downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "panic".to_owned());
        let location = info
            .location()
            .map(|at| format!("{}:{}", at.file(), at.line()))
            .unwrap_or_default();
        let fingerprint = panic_fingerprint(
            info.location().map(|at| at.file()).unwrap_or_default(),
            &payload,
        );
        with_fingerprint(&fingerprint, || {
            tracing::error!(
                vibe_boundary = "panic",
                fatal = true,
                location = %location,
                "vibe-rs panicked: {payload}"
            );
        });
        flush();
        previous(info);
    }));
}

/// Runs `log` with the Sentry event it emits grouped by `fingerprint`.
pub fn with_fingerprint(fingerprint: &[String], log: impl FnOnce()) {
    let parts: Vec<&str> = fingerprint.iter().map(String::as_str).collect();
    sentry::with_scope(|scope| scope.set_fingerprint(Some(&parts)), log);
}

/// Groups a panic by file and digit-masked message, so sizes and indices do not split it.
pub fn panic_fingerprint(file: &str, payload: &str) -> [String; 3] {
    let mut masked = String::with_capacity(payload.len());
    let mut in_digits = false;
    for ch in payload.chars() {
        let digit = ch.is_ascii_digit();
        if !digit {
            masked.push(ch);
        } else if !in_digits {
            masked.push('N');
        }
        in_digits = digit;
    }
    ["vibe-rs-panic".to_owned(), file.to_owned(), masked]
}

/// Blocks briefly so a fatal path still ships its event.
pub fn flush() {
    if let Some(client) = lock().as_ref() {
        client.flush(Some(std::time::Duration::from_secs(5)));
    }
}
