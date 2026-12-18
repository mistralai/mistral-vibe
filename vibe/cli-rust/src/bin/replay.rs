//! Lightweight JSON-RPC replay server for the client-e2e parity suite.

use std::collections::{HashMap, HashSet};
use std::fs::OpenOptions;
use std::io::{BufRead, Read, Write};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{channel, Sender};
use std::sync::Arc;
use std::thread;

use serde_json::{json, Map, Value};

#[path = "replay/jitter.rs"]
mod jitter;

const TURN_ENQUEUE: &str = "session/turn/enqueue";
const TURN_START: &str = "turn/start";
const TURN_QUEUE_REPLACE: &str = "session/turn/queue/replace";
const TURN_QUEUE_EDIT_START: &str = "session/turn/queue/edit/start";
const TURN_QUEUE_EDIT_SAVE: &str = "session/turn/queue/edit/save";
const AGENT_UPDATE: &str = "session/agent/update";
const APPROVAL_POLICY_UPDATE: &str = "session/approvalPolicy/update";
const SHELL_COMMAND: &str = "session/shellCommand";
const SESSION_RESUME: &str = "session/resume";
const SESSION_START: &str = "session/start";
const SESSION_CONTINUE: &str = "session/continue";
const SETUP_STORE_CREDENTIAL: &str = "setup/store-credential";
const SESSION_STOP: &str = "session/stop";
const WORKTREE_REMOVE: &str = "workspace/git/worktrees/remove";
const FIXTURE_ENV: &str = "VIBE_REPLAY_FIXTURE";
const STEP_FIFO_ENV: &str = "VIBE_REPLAY_STEP_FIFO";
const REQUEST_LOG_ENV: &str = "VIBE_REPLAY_REQUEST_LOG";

/// One released batch: the client message id, optional queue id, and its events.
type Batch = (Option<String>, Option<String>, Vec<Value>);

/// The stdout writer queue; `None` flushes and ends it so a stop never drops frames.
type Writer = Sender<Option<String>>;

/// Emitter work, in wire order: a released batch, or the drain sentinel of a request id.
enum Emit {
    Batch(Batch),
    Drained(Value),
}

/// Tells the client a request's response and every event it released are written.
fn drained_frame(request_id: &Value) -> Value {
    json!({"jsonrpc": "2.0", "method": "replay/drained", "params": {"requestId": request_id}})
}

/// A harness fence: the client acks it once the gated event before it has settled.
fn fence_frame() -> Value {
    json!({"jsonrpc": "2.0", "method": "replay/fence", "params": {}})
}

/// Methods answered with another method's canned result: resume reuses start, continue the saved session.
fn resolve_response(handshake: &mut Map<String, Value>, method: &str) -> Option<Value> {
    if let Some(entry) = handshake.get_mut(method) {
        return canned(entry);
    }
    let aliases: &[&str] = match method {
        "session/resume" => &["session/start"],
        "session/continue" => &["session/resume", "session/start"],
        _ => return None,
    };
    aliases
        .iter()
        .find_map(|alias| handshake.get_mut(*alias).and_then(canned))
}

/// A list entry answers its requests in order, repeating the last one; a
/// single value answers every request, as before. Empty answers nothing.
fn canned(entry: &mut Value) -> Option<Value> {
    if let Value::Array(answers) = entry {
        if answers.is_empty() {
            return None;
        }
        if answers.len() > 1 {
            return Some(answers.remove(0));
        }
        // The last answer repeats, unwrapped.
        return Some(answers[0].clone());
    }
    Some(entry.clone())
}

/// A request's events: a list on every call, or `{"calls": [[...], ...]}` one batch per call, repeating the last.
fn per_call_events(entry: &mut Value) -> Option<Vec<Value>> {
    match entry.get_mut("calls") {
        Some(calls) => canned(calls).and_then(|batch| batch.as_array().cloned()),
        None => entry.as_array().cloned(),
    }
}

/// Check if the handshake declares an error response for a method, per session first.
fn resolve_error<'a>(
    handshake: &'a Map<String, Value>,
    method: &str,
    params: Option<&Value>,
) -> Option<&'a Value> {
    let entry = session_scoped_response(handshake, method, params).or(handshake.get(method))?;
    entry.get("error")
}

/// A completed `setup/store-credential` gives the server the key, so the
/// handshake's pinned `unauthorized` no longer answers on this connection:
/// the retried session handshake on the SAME child authenticates, exactly
/// like the real server's env mutation makes the stored key visible.
fn clear_missing_key_errors(handshake: &mut Map<String, Value>) {
    for method in [SESSION_START, SESSION_RESUME] {
        let unauthorized = handshake
            .get(method)
            .and_then(|entry| entry.get("error"))
            .filter(|error| error.get("code").and_then(Value::as_str) == Some("unauthorized"))
            .is_some();
        if unauthorized {
            if let Some(Value::Object(entry)) = handshake.get_mut(method) {
                entry.remove("error");
            }
        }
    }
}

/// A scenario pins a per-session answer as `"<method>#<sessionId>"`, so a
/// session-scoped read (e.g. a child transcript) answers with its own state.
fn session_scoped_response<'a>(
    handshake: &'a Map<String, Value>,
    method: &str,
    params: Option<&Value>,
) -> Option<&'a Value> {
    let session_id = params?.get("sessionId").and_then(Value::as_str)?;
    handshake.get(&format!("{method}#{session_id}"))
}

fn idempotency_conflict(
    seen: &mut HashMap<String, (String, Value)>,
    method: &str,
    params: Option<&Value>,
) -> Option<String> {
    if !matches!(
        method,
        TURN_ENQUEUE | TURN_QUEUE_REPLACE | TURN_QUEUE_EDIT_SAVE
    ) {
        return None;
    }
    let params = params?;
    let key = params.get("idempotencyKey")?.as_str()?.to_owned();
    let mut input = params.clone();
    if matches!(method, TURN_QUEUE_REPLACE | TURN_QUEUE_EDIT_SAVE) {
        input.as_object_mut()?.remove("queueItemId");
    }
    match seen.get(&key) {
        Some((existing_method, existing)) if existing_method != method || existing != &input => {
            Some(key)
        }
        Some(_) => None,
        None => {
            seen.insert(key, (method.to_owned(), input));
            None
        }
    }
}

/// The saved session only answers a resume that names it; a reconnect resumes
/// the client's live session, which `session/start` already holds.
fn resume_response(handshake: &Map<String, Value>, params: Option<&Value>) -> Option<Value> {
    let saved = handshake
        .get("session/resume")
        .and_then(|resume| resume.pointer("/state/session/id"))
        .and_then(Value::as_str);
    let requested = params?.get("sessionId").and_then(Value::as_str);
    match (saved, requested) {
        (Some(saved), Some(requested)) if saved != requested => {
            handshake.get("session/start").cloned()
        }
        _ => handshake.get("session/resume").cloned(),
    }
}

/// Answer an agent or approval policy switch from the stored runtime: the
/// requested entry of `list` becomes `active`, and `adopt_runtime` keeps it for
/// later reads, so a scenario can cycle through every entry like the real server.
fn switch_response(
    handshake: &Map<String, Value>,
    name: Option<&Value>,
    list: &str,
    active: &str,
) -> Option<Value> {
    let name = name?.as_str()?;
    let mut runtime = handshake.get("runtime/read")?.get("runtime")?.clone();
    let entry = runtime
        .get(list)?
        .as_array()?
        .iter()
        .find(|entry| entry.get("name").and_then(Value::as_str) == Some(name))?
        .clone();
    runtime[active] = entry;
    Some(json!({ "runtime": runtime }))
}

/// Rewrite the first user message entry's id to the turn's client id, remembering the rename.
fn stamp_user_message_id(
    batch: &mut [Value],
    client_message_id: &str,
    renamed: &mut HashMap<String, String>,
) {
    for event in batch.iter_mut() {
        if event.get("method").and_then(Value::as_str) != Some("history/entryAdded") {
            continue;
        }
        let Some(entry) = event.pointer_mut("/params/entry") else {
            continue;
        };
        let is_user = entry.get("type").and_then(Value::as_str) == Some("message")
            && entry.get("role").and_then(Value::as_str) == Some("user");
        if is_user {
            if let Some(scripted) = entry.get("id").and_then(Value::as_str) {
                renamed.insert(scripted.to_owned(), client_message_id.to_owned());
            }
            entry["id"] = json!(client_message_id);
            return;
        }
    }
}

/// Give snapshot history the client ids the live user messages were renamed to.
fn stamp_snapshot_ids(batch: &mut [Value], renamed: &HashMap<String, String>) {
    for event in batch.iter_mut() {
        let Some(history) = event
            .pointer_mut("/params/state/history")
            .and_then(Value::as_array_mut)
        else {
            continue;
        };
        for entry in history.iter_mut() {
            let client_id = entry["id"].as_str().and_then(|id| renamed.get(id));
            if let Some(client_id) = client_id {
                entry["id"] = json!(client_id);
            }
        }
    }
}

/// Bind `$operationId` placeholders in shell entries and storage progress events to the request's id.
fn stamp_operation_id(events: &mut [Value], operation_id: &str) {
    for event in events {
        for ptr in ["/params/entry/id", "/params/operationId"] {
            if let Some(slot) = event
                .pointer_mut(ptr)
                .filter(|slot| slot.as_str() == Some("$operationId"))
            {
                *slot = json!(operation_id);
            }
        }
    }
}

/// The runtime the emulated server is in right now; `runtime/read` holds it.
fn current_runtime(handshake: &Map<String, Value>) -> Option<&Value> {
    handshake.get("runtime/read")?.get("runtime")
}

/// A mutation's runtime becomes the server's state, so the next read sees it;
/// the connector catalog is a projection of that runtime, so it follows along.
fn adopt_runtime(handshake: &mut Map<String, Value>, catalog: Option<&Value>, result: &Value) {
    let Some(runtime) = result.get("runtime").cloned() else {
        return;
    };
    // Patch the field, never the whole response: `runtime/read` also carries
    // `sessionLog` and `ready`, which the client requires.
    set_field(handshake, "runtime/read", "runtime", runtime);
    let Some(catalog) = catalog.cloned() else {
        return;
    };
    for method in ["connector_catalog/read", "connectors/read"] {
        if handshake.contains_key(method) {
            handshake.insert(method.to_owned(), catalog.clone());
        }
    }
}

/// Methods that report the server's state instead of changing it: they answer
/// with the current runtime, never with the one the fixture was built from.
const READ_LIKE: [&str; 6] = [
    "mcp/read",
    "mcp_catalog/read",
    "mcp/refresh",
    "mcp_catalog/refresh",
    "connector_catalog/refresh",
    "connectors/refresh",
];

/// Serve the current state from a read the scenario did not pin, so a read or a
/// refresh never rewinds the server to the fixture's initial runtime.
fn fill_runtime(handshake: &Map<String, Value>, result: &mut Value) {
    let Some(current) = current_runtime(handshake).cloned() else {
        return;
    };
    if result.get("mcp").is_some() {
        if let Some(mcp) = current.get("mcp").cloned() {
            result["mcp"] = mcp;
        }
    }
    if result.get("runtime").is_some() {
        result["runtime"] = current;
    }
}

/// Overwrite one field of a stored response, leaving its siblings intact.
fn set_field(handshake: &mut Map<String, Value>, method: &str, field: &str, value: Value) {
    if let Some(Value::Object(response)) = handshake.get_mut(method) {
        response.insert(field.to_owned(), value);
    }
}

/// Serialize and enqueue a frame for the single stdout writer.
fn send(writer: &Writer, frame: Value) {
    if let Ok(line) = serde_json::to_string(&frame) {
        let _ = writer.send(Some(line));
    }
}

/// Append a client-to-server JSON-RPC frame when the parity harness requests it.
fn log_request(message: &Value) {
    let Some(path) = std::env::var_os(REQUEST_LOG_ENV) else {
        return;
    };
    let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) else {
        return;
    };
    let Ok(line) = serde_json::to_string(message) else {
        return;
    };
    let _ = writeln!(file, "{line}");
}

/// The queue id the Nth enqueue is answered with; the first keeps the fixture's
/// id so a hand-written handshake stays readable.
fn queue_item_id(base: &str, index: usize) -> String {
    match index {
        0 => base.to_owned(),
        _ => format!("{base}-{}", index + 1),
    }
}

/// Tie a batch's turn to the enqueue that released it, as the server does.
fn stamp_queue_item_id(batch: &mut [Value], queue_item_id: &str) {
    for event in batch.iter_mut() {
        let method = event.get("method").and_then(Value::as_str);
        if !matches!(method, Some("turn/started" | "turn/completed")) {
            continue;
        }
        if let Some(turn) = event.pointer_mut("/params/turn") {
            turn["queueItemId"] = json!(queue_item_id);
        }
    }
}

/// Send one event, numbering it from the shared eventId counter.
fn send_event(writer: &Writer, event_id: &AtomicU64, event: &Value) {
    let method = event.get("method").cloned().unwrap_or(Value::Null);
    let mut params = event
        .get("params")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    // A fixture event with an id is a server -> client request (e.g.
    // `callback/call`), whose params are typed and take no `eventId`.
    if let Some(id) = event.get("id") {
        send(
            writer,
            json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}),
        );
        return;
    }
    let next = event_id.fetch_add(1, Ordering::Relaxed);
    params.insert("eventId".into(), json!(next));
    send(
        writer,
        json!({"jsonrpc": "2.0", "method": method, "params": params}),
    );
}

/// Drain released batches, stamping a monotonic eventId across all of them.
fn run_emitter(rx: std::sync::mpsc::Receiver<Emit>, writer: Writer, event_id: Arc<AtomicU64>) {
    let mut step = std::env::var_os(STEP_FIFO_ENV)
        .and_then(|path| OpenOptions::new().read(true).write(true).open(path).ok());
    let mut renamed = HashMap::new();
    while let Ok(emit) = rx.recv() {
        let (client_message_id, queue_item_id, mut batch) = match emit {
            Emit::Batch(batch) => batch,
            Emit::Drained(request_id) => {
                send(&writer, drained_frame(&request_id));
                continue;
            }
        };
        if let Some(id) = client_message_id.as_deref() {
            stamp_user_message_id(&mut batch, id, &mut renamed);
        }
        stamp_snapshot_ids(&mut batch, &renamed);
        if let Some(id) = queue_item_id.as_deref() {
            stamp_queue_item_id(&mut batch, id);
        }
        for event in batch {
            await_step(&mut step);
            send_event(&writer, &event_id, &event);
            if step.is_some() {
                send(&writer, fence_frame());
            }
        }
    }
}

/// Block until the capture releases the next event; pass straight through if unwired.
fn await_step(step: &mut Option<std::fs::File>) {
    if let Some(file) = step {
        let mut byte = [0u8; 1];
        let _ = file.read_exact(&mut byte);
    }
}

/// The scenario's canned answers: handshake results, the per-enqueue event
/// batches, and the events each request emits while it is answered.
struct Fixture {
    handshake: Map<String, Value>,
    batches: Vec<Vec<Value>>,
    on_request: Map<String, Value>,
    /// Methods the scenario pinned: they answer as declared, state or not.
    declared: HashSet<String>,
    /// The connector catalog projected from each response runtime, by method.
    catalogs: Map<String, Value>,
}

fn load_fixture() -> Fixture {
    let path = std::env::var(FIXTURE_ENV).expect("VIBE_REPLAY_FIXTURE is not set");
    let raw = std::fs::read_to_string(&path).expect("cannot read replay fixture");
    let fixture: Value = serde_json::from_str(&raw).expect("invalid replay fixture");
    let object = |key| {
        fixture
            .get(key)
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default()
    };
    let batches = fixture
        .get("events")
        .and_then(Value::as_array)
        .map(|batches| {
            batches
                .iter()
                .map(|b| b.as_array().cloned().unwrap_or_default())
                .collect()
        })
        .unwrap_or_default();
    let declared = fixture
        .get("declared")
        .and_then(Value::as_array)
        .map(|methods| {
            methods
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    Fixture {
        handshake: object("handshake"),
        batches,
        on_request: object("onRequest"),
        declared,
        catalogs: object("catalogs"),
    }
}

fn main() {
    vibe_rs::clipboard::set_sink(Arc::new(vibe_rs::clipboard::SystemClipboard));
    let Fixture {
        mut handshake,
        batches,
        mut on_request,
        declared,
        catalogs,
    } = load_fixture();
    // Shared with the emitter thread so both number their events in one sequence.
    let event_id = Arc::new(AtomicU64::new(1));

    let (writer_tx, writer_rx) = channel::<Option<String>>();
    let writer = thread::spawn(move || {
        let stdout = std::io::stdout();
        let mut out = stdout.lock();
        let mut jitter = jitter::Jitter::from_env();
        while let Ok(Some(line)) = writer_rx.recv() {
            if let Some(jitter) = jitter.as_mut() {
                jitter.delay();
            }
            if out.write_all(line.as_bytes()).is_err() || out.write_all(b"\n").is_err() {
                break;
            }
            let _ = out.flush();
        }
    });

    let (emitter_tx, emitter_rx) = channel::<Emit>();
    let emitter_writer = writer_tx.clone();
    let emitter_event_id = event_id.clone();
    thread::spawn(move || run_emitter(emitter_rx, emitter_writer, emitter_event_id));
    // Gated batches wait on the capture, so their drain sentinel cannot queue behind them.
    let gated = std::env::var_os(STEP_FIFO_ENV).is_some();
    let drained = |request_id: &Value| {
        if gated {
            send(&writer_tx, drained_frame(request_id));
        } else {
            let _ = emitter_tx.send(Emit::Drained(request_id.clone()));
        }
    };

    let mut next_batch = 0usize;
    let mut enqueues = 0usize;
    let mut idempotency = HashMap::new();
    let mut deferred: HashMap<String, Vec<(Value, Value, Option<String>)>> = HashMap::new();
    let stdin = std::io::stdin();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let Ok(msg) = serde_json::from_str::<Value>(&line) else {
            continue;
        };
        log_request(&msg);
        let (Some(id), Some(method)) = (
            msg.get("id").filter(|id| !id.is_null()),
            msg.get("method").and_then(Value::as_str),
        ) else {
            continue;
        };
        if let Some(key) = idempotency_conflict(&mut idempotency, method, msg.get("params")) {
            send(
                &writer_tx,
                json!({
                    "jsonrpc": "2.0",
                    "id": id,
                    "error": {
                        "code": "conflict",
                        "message": format!("Idempotency key was already used with different input: {key}"),
                        "data": {"idempotencyKey": key},
                    },
                }),
            );
            drained(id);
            continue;
        }
        // Every accepted prompt gets its own queue id, like the real server; the
        // batch it releases carries that id on its turn. `turn/start` (injected
        // retry) also releases a batch, with the client message id from its params.
        let queued = (method == TURN_ENQUEUE || method == TURN_START).then(|| {
            let base = handshake
                .get(TURN_ENQUEUE)
                .and_then(|result| result.get("queueItemId"))
                .and_then(Value::as_str)
                .unwrap_or_default();
            let id = queue_item_id(base, enqueues);
            enqueues += 1;
            id
        });
        // A replace or an edit keeps the item's identity, so echo the requested id back.
        let answered_id = queued.clone().or_else(|| {
            matches!(
                method,
                TURN_QUEUE_REPLACE | TURN_QUEUE_EDIT_START | TURN_QUEUE_EDIT_SAVE
            )
            .then(|| msg.pointer("/params/queueItemId").and_then(Value::as_str))
            .flatten()
            .map(str::to_owned)
        });
        let shell_run = method == SHELL_COMMAND
            && msg.pointer("/params/action").and_then(Value::as_str) == Some("run");
        let mut request_events = on_request
            .get_mut(method)
            .and_then(per_call_events)
            .filter(|_| method != SHELL_COMMAND || shell_run)
            .unwrap_or_default();
        if let Some(operation_id) = msg.pointer("/params/operationId").and_then(Value::as_str) {
            stamp_operation_id(&mut request_events, operation_id);
        }
        if shell_run {
            for event in &request_events {
                send_event(&writer_tx, &event_id, event);
            }
        }
        let listed = matches!(handshake.get(method), Some(Value::Array(_)));
        let response = match method {
            AGENT_UPDATE => switch_response(
                &handshake,
                msg.pointer("/params/agentName"),
                "agents",
                "activeAgent",
            ),
            APPROVAL_POLICY_UPDATE => switch_response(
                &handshake,
                msg.pointer("/params/approvalPolicy"),
                "approvalPolicies",
                "activeApprovalPolicy",
            ),
            SESSION_RESUME => resume_response(&handshake, msg.get("params")),
            // Session-scoped pins win, then the shared (list-consuming) canned answers.
            _ => {
                let scoped =
                    session_scoped_response(&handshake, method, msg.get("params")).cloned();
                scoped.or_else(|| resolve_response(&mut handshake, method))
            }
        };
        // A completed store-credential hands the server the key: the pinned
        // handshake `unauthorized` answers no longer apply on this connection.
        if method == SETUP_STORE_CREDENTIAL
            && response
                .as_ref()
                .and_then(|result| result.get("outcome"))
                .and_then(Value::as_str)
                == Some("completed")
        {
            clear_missing_key_errors(&mut handshake);
        }
        // A canned error (e.g. unauthorized on session/start), or the one a listed answer gives this call.
        let error = resolve_error(&handshake, method, msg.get("params")).or(listed
            .then(|| response.as_ref().and_then(|r| r.get("error")))
            .flatten());
        if let Some(err) = error {
            send(
                &writer_tx,
                json!({"jsonrpc": "2.0", "id": id, "error": err}),
            );
            drained(id);
            continue;
        }
        match response {
            Some(mut result) => {
                if READ_LIKE.contains(&method) && !declared.contains(method) {
                    fill_runtime(&handshake, &mut result);
                }
                if let (Some(id), Some(result)) = (&answered_id, result.as_object_mut()) {
                    // `turn/start` response is a `TurnStartResponse` with no
                    // `queueItemId` field; injecting one fails validation.
                    if method != TURN_START {
                        result.insert("queueItemId".into(), json!(id));
                    }
                }
                let defer_until = result
                    .as_object_mut()
                    .and_then(|obj| obj.remove("deferUntil"))
                    .and_then(|value| value.as_str().map(str::to_owned));
                if let Some(trigger) = defer_until {
                    let op_id = msg
                        .pointer("/params/operationId")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                    deferred
                        .entry(trigger)
                        .or_default()
                        .push((id.clone(), result, op_id));
                } else {
                    send(
                        &writer_tx,
                        json!({"jsonrpc": "2.0", "id": id, "result": result}),
                    );
                    if let Some(entries) = deferred.get_mut(method) {
                        let req_op = msg.pointer("/params/operationId").and_then(Value::as_str);
                        if let Some(pos) = entries
                            .iter()
                            .position(|(_, _, held_op)| held_op.as_deref() == req_op)
                        {
                            let (held_id, held_result, _) = entries.remove(pos);
                            send(
                                &writer_tx,
                                json!({"jsonrpc": "2.0", "id": held_id, "result": held_result}),
                            );
                        }
                    }
                    // As on the server, an attached session's state covers its events so far.
                    if matches!(method, SESSION_START | SESSION_RESUME | SESSION_CONTINUE) {
                        if let Some(covered) =
                            result.pointer("/state/eventId").and_then(Value::as_u64)
                        {
                            event_id.fetch_max(covered + 1, Ordering::Relaxed);
                        }
                    }
                    // Only a pinned response carries its own state; a filled one
                    // already serves the current runtime and its catalog.
                    let catalog = declared
                        .contains(method)
                        .then(|| catalogs.get(method))
                        .flatten();
                    adopt_runtime(&mut handshake, catalog, &result);
                }
            }
            None => send(
                &writer_tx,
                json!({
                    "jsonrpc": "2.0",
                    "id": id,
                    "error": {"code": "method_not_found", "message": format!("replay: no response for {method}")},
                }),
            ),
        }
        // A scenario that answers worktree cleanup keeps the server alive past
        // the stop: the client asks its exit questions with the server still
        // up, and stdin EOF (its close) ends this loop instead.
        if method == SESSION_STOP && !handshake.contains_key(WORKTREE_REMOVE) {
            drained(id);
            break;
        }
        // Shell streaming events precede its response; other request events follow it.
        if method != SHELL_COMMAND {
            for event in &request_events {
                send_event(&writer_tx, &event_id, event);
            }
        }
        if let Some(queue_item_id) = queued {
            if next_batch < batches.len() {
                let client_message_id = msg
                    .pointer("/params/entries/0/entryId")
                    .or_else(|| msg.pointer("/params/clientUserMessageId"))
                    .and_then(Value::as_str)
                    .map(str::to_owned);
                let batch = batches[next_batch].clone();
                let _ =
                    emitter_tx.send(Emit::Batch((client_message_id, Some(queue_item_id), batch)));
                next_batch += 1;
            }
        }
        drained(id);
    }
    let _ = writer_tx.send(None);
    let _ = writer.join();
}
