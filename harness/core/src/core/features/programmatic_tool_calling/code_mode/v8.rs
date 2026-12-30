use std::alloc::Layout;
use std::collections::HashMap;
use std::collections::VecDeque;
use std::ffi::c_void;
use std::sync::Arc;
use std::sync::LazyLock;
use std::sync::MutexGuard;
use std::sync::Once;
use std::sync::atomic::AtomicBool;
use std::sync::atomic::AtomicUsize;
use std::sync::atomic::Ordering;
use std::thread;
use std::time::Duration;
#[cfg(test)]
use std::time::Instant;

use deno_ast::EmitOptions;
use deno_ast::MediaType;
use deno_ast::ModuleItemRef;
use deno_ast::ModuleSpecifier;
use deno_ast::ParseParams;
use deno_ast::ParsedSource;
use deno_ast::SourceRangedForSpanned;
use deno_ast::StartSourcePos;
use deno_ast::TextChange;
use deno_ast::TranspileModuleOptions;
use deno_ast::TranspileOptions;
use deno_ast::apply_text_changes;
use deno_ast::parse_program;
use deno_ast::swc::ast::Callee;
use deno_ast::swc::ast::Expr;
use deno_ast::swc::ast::MemberProp;
use deno_ast::swc::ast::Stmt;
use deno_ast::swc::ast::UnaryOp;
use deno_core::v8;
use deno_core::v8::MapFnTo;
use serde::Serialize;
use serde_json::Value;
use serde_json::json;

use super::CodeResult;
use super::EvaluationOutcome as TypeScriptRunResult;
use super::EvaluationRequest;
use super::NextRound;
use super::RoundSettlement;
use super::RoundStart;
#[cfg(test)]
use crate::core::features::programmatic_tool_calling::ProgrammaticName;
use crate::core::features::programmatic_tool_calling::RoundCut;
use crate::core::features::programmatic_tool_calling::RoundDeadline;
use crate::core::features::programmatic_tool_calling::Signal;
use crate::core::features::programmatic_tool_calling::TypeScriptTool;
#[cfg(test)]
use crate::core::features::programmatic_tool_calling::model::PartialEvaluation;
#[cfg(test)]
use crate::core::features::programmatic_tool_calling::model::ToolKind;
use crate::core::features::programmatic_tool_calling::model::{
    ToolFunction, ToolState, ToolStateItem,
};
use crate::core::helpers::json_len;
#[cfg(test)]
use crate::core::step_protocol::DeterminismContext;
use crate::core::tools::arguments::{ArgumentsRejection, validate_arguments};

static INITIALIZE_V8: Once = Once::new();
const INITIAL_HEAP_BYTES: usize = 4 * 1024 * 1024;
const MAX_HEAP_BYTES: usize = 16 * 1024 * 1024;
/// Largest program source that is evaluated, measured in V8's string
/// representation. The source embeds every replayed tool result. A larger
/// source cannot fit in the heap, so it fails before an isolate is created.
pub(crate) const MAX_SOURCE_BYTES: usize = MAX_HEAP_BYTES;
/// Largest source of a round the program settles while it runs. The running
/// program holds other copies of its records in the heap than a replay of
/// the round does, so near the source or heap limit the two could stop at
/// different rounds. A round whose replay would build a source past an
/// eighth of the source limit runs as a replay, and stops where a replay
/// stops.
const MAX_SETTLED_SOURCE_BYTES: usize = MAX_SOURCE_BYTES / 8;
/// Size of the largest object V8 allocates in one step on a 64-bit host: a
/// fixed array at its maximum capacity of 2^27 elements, or a two-byte string
/// at `v8::String::MAX_LENGTH`.
const MAX_V8_OBJECT_BYTES: usize = 1024 * 1024 * 1024;
/// How far the near-heap-limit callback raises the heap limit, once per
/// isolate. V8 aborts the process when the raise does not bring the limit
/// above the heap, so the raise must hold the most the heap can exceed the
/// limit by.
///
/// V8 always accepts the first large object in the young generation, whatever
/// the limit, so one allocation can exceed the limit by `MAX_V8_OBJECT_BYTES`.
/// One builtin call can keep two such objects alive: `Array.prototype.fill`
/// on an array at maximum capacity copies its elements into a new store of
/// another element kind while the old one is still reachable. Separately,
/// after one raise, V8 can allocate the source string and the parser's copy of
/// its largest string literal before it checks the limit again, which takes
/// about twice `MAX_SOURCE_BYTES`. The raise covers two of the largest objects
/// plus four times `MAX_SOURCE_BYTES`. It only permits growth:
/// the first raise also stops the program, so the heap grows past the original
/// limit only by what is already allocated when termination takes effect.
const HEAP_LIMIT_HEADROOM_BYTES: usize = 2 * MAX_V8_OBJECT_BYTES + 4 * MAX_SOURCE_BYTES;
/// Most memory one program can hold in `ArrayBuffer` backing stores, which
/// include typed arrays and `DataView`s. V8 allocates backing stores outside
/// its heap, so the heap limit does not cover them.
const MAX_ARRAY_BUFFER_BYTES: usize = MAX_HEAP_BYTES;
/// Alignment of every backing store, matching what `malloc` guarantees on
/// 64-bit hosts so that any typed array view is aligned.
const ARRAY_BUFFER_ALIGNMENT: usize = 16;
/// Most isolates that exist in the process at once, across every session.
///
/// One isolate can take about `MAX_HEAP_BYTES + HEAP_LIMIT_HEADROOM_BYTES`
/// before it stops, and sessions evaluate programs on concurrent threads, so
/// this bounds the transient memory of all evaluations together to this many
/// times that amount, a little over 2 GiB. The large object is already
/// allocated when V8 reports the heap limit, so the bound has to apply before
/// an isolate exists.
///
/// Evaluations wait for each other instead of running in parallel. Most finish
/// in milliseconds. The rounds Core runs back to back for one program under
/// one shared deadline keep one permit (`Evaluator`), so together they delay
/// the others by about that deadline, as one round that runs until it does,
/// plus Core's own bounded work between and after those rounds. A waiting
/// evaluation keeps its host thread until its round deadline, which bounds
/// the wait.
const MAX_LIVE_ISOLATES: usize = 1;

static ISOLATE_PERMITS: LazyLock<IsolatePermits> =
    LazyLock::new(|| IsolatePermits::new(MAX_LIVE_ISOLATES));

#[cfg(test)]
thread_local! {
    /// Isolate permits taken on this thread, from any pool.
    static PERMITS_TAKEN: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    /// Isolates created on this thread.
    static ISOLATES_CREATED: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// How many isolate permits this thread has taken, so Core's tests can count
/// the waits one apply makes.
#[cfg(test)]
pub(crate) fn isolate_permits_taken_on_this_thread() -> usize {
    PERMITS_TAKEN.with(std::cell::Cell::get)
}

/// How many isolates this thread has created, so Core's tests can count the
/// times one apply runs a program.
#[cfg(test)]
pub(crate) fn isolates_created_on_this_thread() -> usize {
    ISOLATES_CREATED.with(std::cell::Cell::get)
}

/// Blocks until a program runs under a deadline on `clock`: its watchdog
/// waits for the deadline to pass.
#[cfg(test)]
pub(crate) fn wait_for_a_running_program(clock: &super::super::ManualClock) {
    clock.wait_for_waiter_on::<WatchdogState>();
}

/// Counting semaphore that limits how many isolates exist at once.
///
/// Waiters are served in arrival order, so a stream of short evaluations
/// cannot starve an earlier one.
struct IsolatePermits {
    limit: usize,
    /// Notified when a permit is released or a waiter leaves the queue.
    state: Arc<Signal<PermitState>>,
}

struct PermitState {
    live: usize,
    next_ticket: u64,
    waiting: VecDeque<u64>,
}

/// One live isolate's share of `IsolatePermits`. Dropping it, including
/// during a panic, returns the permit.
struct IsolatePermit<'p> {
    permits: &'p IsolatePermits,
}

impl IsolatePermits {
    fn new(limit: usize) -> Self {
        Self {
            limit,
            state: Signal::new(PermitState {
                live: 0,
                next_ticket: 0,
                waiting: VecDeque::new(),
            }),
        }
    }

    /// Waits for a permit until `deadline` passes. `None` when it passes
    /// first: the program stops with the round's execution-limit error.
    fn acquire_before(&self, deadline: &RoundDeadline) -> Option<IsolatePermit<'_>> {
        if deadline.passed() {
            return None;
        }
        let mut state = self.state();
        let ticket = state.next_ticket;
        state.next_ticket += 1;
        state.waiting.push_back(ticket);
        loop {
            if state.waiting.front() == Some(&ticket) && state.live < self.limit {
                state.waiting.pop_front();
                state.live += 1;
                #[cfg(test)]
                PERMITS_TAKEN.with(|taken| taken.set(taken.get() + 1));
                // The next waiter may also fit under the limit.
                self.state.notify_all();
                return Some(IsolatePermit { permits: self });
            }
            if deadline.passed() {
                state.waiting.retain(|waiting| *waiting != ticket);
                // This waiter may have been first in line.
                self.state.notify_all();
                return None;
            }
            state = deadline.wait_until_passed(&self.state, state).0;
        }
    }

    /// A permit for a test, waiting for it up to a minute.
    #[cfg(test)]
    fn acquire(&self) -> Option<IsolatePermit<'_>> {
        self.acquire_before(&RoundDeadline::new(
            super::super::RoundClock::real(),
            Instant::now(),
            Duration::from_secs(60),
        ))
    }

    #[cfg(test)]
    fn live(&self) -> usize {
        self.state().live
    }

    fn state(&self) -> MutexGuard<'_, PermitState> {
        self.state.lock()
    }
}

/// Evaluates the rounds Core runs back to back for one program. The process
/// runs a bounded number of evaluations at once (`IsolatePermits`), and each
/// one waits for its turn. One `Evaluator` keeps its permit across the
/// evaluations that share one deadline: a program's settled rounds under a
/// Host round limit, and their validation replays. Asking again for each of
/// them would put the program at the back of the queue each time and charge
/// every wait to the deadline they share. An evaluation with another deadline
/// gives the permit back and queues again, so an `Evaluator` holds the isolate
/// for at most one deadline at a time, plus Core's own bounded work between
/// and after its rounds. Each evaluation disposes its isolate before the next
/// one starts, so it never has more than one live isolate.
pub(crate) struct Evaluator<'p> {
    permits: &'p IsolatePermits,
    held: Option<HeldPermit<'p>>,
}

struct HeldPermit<'p> {
    deadline: RoundDeadline,
    _permit: IsolatePermit<'p>,
}

impl Evaluator<'static> {
    /// An evaluator on the process's isolate permits.
    pub(crate) fn new() -> Self {
        Evaluator::using(&ISOLATE_PERMITS)
    }
}

impl<'p> Evaluator<'p> {
    fn using(permits: &'p IsolatePermits) -> Self {
        Self {
            permits,
            held: None,
        }
    }

    pub(crate) fn evaluate(
        &mut self,
        request: EvaluationRequest<'_>,
    ) -> Result<TypeScriptRunResult, String> {
        run_typescript(request, self)
    }

    /// Holds the permit for an evaluation under `deadline`, waiting for it
    /// until the deadline passes if it is not held for that deadline yet.
    /// `false` once the deadline has passed, so a late round never creates an
    /// isolate.
    fn hold_before(&mut self, deadline: &RoundDeadline) -> bool {
        if self
            .held
            .as_ref()
            .is_some_and(|held| !held.deadline.is_same_as(deadline))
        {
            self.held = None;
        }
        if deadline.passed() {
            return false;
        }
        if self.held.is_none() {
            self.held = self
                .permits
                .acquire_before(deadline)
                .map(|permit| HeldPermit {
                    deadline: deadline.clone(),
                    _permit: permit,
                });
        }
        self.held.is_some()
    }
}

impl Drop for IsolatePermit<'_> {
    fn drop(&mut self) {
        self.permits.state().live -= 1;
        self.permits.state.notify_all();
    }
}

struct HeapLimitMonitor {
    limit_reached: AtomicBool,
    isolate_handle: v8::IsolateHandle,
}

/// An isolate whose near-heap-limit callback stays registered until V8 has
/// disposed it.
///
/// Disposal can enforce the heap limit again: when incremental marking is
/// still running, V8 finishes it with a final garbage collection that checks
/// the limit. Without a callback that raises the limit, that check aborts the
/// host process, including when the callback never fired while the program
/// ran. Dropping this value disposes the isolate while the borrowed monitor is
/// still alive, so the callback is never unregistered.
struct HeapLimitedIsolate<'m> {
    isolate: v8::OwnedIsolate,
    monitor: &'m HeapLimitMonitor,
}

impl<'m> HeapLimitedIsolate<'m> {
    fn new(mut isolate: v8::OwnedIsolate, monitor: &'m HeapLimitMonitor) -> Self {
        let data = std::ptr::from_ref(monitor).cast_mut().cast::<c_void>();
        isolate.add_near_heap_limit_callback(terminate_on_near_heap_limit, data);

        Self { isolate, monitor }
    }

    fn isolate_mut(&mut self) -> &mut v8::OwnedIsolate {
        &mut self.isolate
    }

    fn limit_reached(&self) -> bool {
        self.monitor.limit_reached.load(Ordering::SeqCst)
    }
}

unsafe extern "C" fn terminate_on_near_heap_limit(
    data: *mut c_void,
    current_heap_limit: usize,
    _initial_heap_limit: usize,
) -> usize {
    // SAFETY: `data` is the pointer registered by `HeapLimitedIsolate::new`.
    // The isolate borrows the monitor until V8 has disposed it, so the monitor
    // outlives every invocation, including those during disposal. The callback
    // reads `isolate_handle` and writes `limit_reached`; the write is sound
    // through a shared reference because it is an `AtomicBool`.
    let monitor = unsafe { &*data.cast::<HeapLimitMonitor>() };
    let already_raised = monitor.limit_reached.swap(true, Ordering::SeqCst);
    // During disposal the handle no longer refers to a live isolate, and this
    // call does nothing.
    monitor.isolate_handle.terminate_execution();

    // Termination stops the program at its next interrupt check, so one raise
    // is enough for a program that stops there. Builtins called from
    // straight-line code run no interrupt check, so such a program can keep
    // allocating large objects. Raising again for it would let one program
    // take unbounded host memory. The limit stays instead, and V8 aborts the
    // process with the heap bounded by one raise.
    if already_raised {
        return current_heap_limit;
    }
    current_heap_limit.saturating_add(HEAP_LIMIT_HEADROOM_BYTES)
}

/// Allocation budget for the `ArrayBuffer` backing stores of one isolate.
///
/// An allocation that would take the total above the budget fails. V8 then
/// collects garbage and retries, which frees unreachable buffers. When those
/// retries do not free enough, V8 runs its last-resort collection, which calls
/// the near-heap-limit callback and stops the program, so the run ends with the
/// same result as one that reached the heap limit, even when the program
/// catches the `RangeError` that follows.
struct ArrayBufferBudget {
    allocated_bytes: AtomicUsize,
}

impl ArrayBufferBudget {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            allocated_bytes: AtomicUsize::new(0),
        })
    }

    fn allocator(self: &Arc<Self>) -> v8::UniqueRef<v8::Allocator> {
        static VTABLE: v8::RustAllocatorVtable<ArrayBufferBudget> = v8::RustAllocatorVtable {
            allocate: allocate_array_buffer,
            allocate_uninitialized: allocate_uninitialized_array_buffer,
            free: free_array_buffer,
            drop: drop_array_buffer_budget,
        };
        // SAFETY: the allocator owns one strong reference to the budget and
        // releases it in `drop_array_buffer_budget`, so the budget outlives
        // every allocator call, including frees of backing stores that
        // outlive the isolate.
        unsafe { v8::new_rust_allocator(Arc::into_raw(Arc::clone(self)), &VTABLE) }
    }

    fn reserve(&self, len: usize) -> bool {
        self.allocated_bytes
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |allocated| {
                allocated
                    .checked_add(len)
                    .filter(|total| *total <= MAX_ARRAY_BUFFER_BYTES)
            })
            .is_ok()
    }

    fn release(&self, len: usize) {
        self.allocated_bytes.fetch_sub(len, Ordering::SeqCst);
    }
}

fn array_buffer_layout(len: usize) -> Option<Layout> {
    // A zero-sized allocation is not allowed, so an empty buffer takes one
    // byte.
    Layout::from_size_align(len.max(1), ARRAY_BUFFER_ALIGNMENT).ok()
}

fn allocate_array_buffer_with(
    budget: &ArrayBufferBudget,
    len: usize,
    allocate: unsafe fn(Layout) -> *mut u8,
) -> *mut c_void {
    let Some(layout) = array_buffer_layout(len) else {
        return std::ptr::null_mut();
    };
    if !budget.reserve(len) {
        return std::ptr::null_mut();
    }
    // SAFETY: `layout` has a non-zero size.
    let data = unsafe { allocate(layout) };
    if data.is_null() {
        budget.release(len);
    }
    data.cast()
}

unsafe extern "C" fn allocate_array_buffer(budget: &ArrayBufferBudget, len: usize) -> *mut c_void {
    allocate_array_buffer_with(budget, len, std::alloc::alloc_zeroed)
}

unsafe extern "C" fn allocate_uninitialized_array_buffer(
    budget: &ArrayBufferBudget,
    len: usize,
) -> *mut c_void {
    allocate_array_buffer_with(budget, len, std::alloc::alloc)
}

unsafe extern "C" fn free_array_buffer(budget: &ArrayBufferBudget, data: *mut c_void, len: usize) {
    if data.is_null() {
        return;
    }
    let Some(layout) = array_buffer_layout(len) else {
        return;
    };
    // SAFETY: V8 frees a backing store with the length it was allocated with,
    // so `data` came from `allocate_array_buffer_with` with this layout.
    unsafe { std::alloc::dealloc(data.cast(), layout) };
    budget.release(len);
}

unsafe extern "C" fn drop_array_buffer_budget(budget: *const ArrayBufferBudget) {
    // SAFETY: `budget` is the strong reference passed to `new_rust_allocator`
    // in `ArrayBufferBudget::allocator`, and V8 drops the allocator once.
    drop(unsafe { Arc::from_raw(budget) });
}

/// Programs only compute and call tools, so they never need WebAssembly code.
/// Refusing it keeps V8's Wasm compilers out of reach of model-written code:
/// `new WebAssembly.Module` throws a `CompileError`, and `WebAssembly.compile`
/// and `WebAssembly.instantiate` with bytes reject with one.
unsafe extern "C" fn refuse_wasm_code_generation(
    _context: v8::Local<v8::Context>,
    _source: v8::Local<v8::String>,
) -> bool {
    false
}

/// Whether the watchdog's evaluation ended, so it must not stop the isolate.
#[derive(Default)]
struct WatchdogState {
    stopped: bool,
}

/// Stops a running isolate when its round deadline passes, unless the
/// evaluation ends first.
struct ExecutionWatchdog {
    state: Arc<Signal<WatchdogState>>,
    thread: Option<thread::JoinHandle<()>>,
}

struct StoppedProgram(TypeScriptRunResult);

fn stop_program_at_budget<'s, 'i>(
    scope: &mut v8::PinScope<'s, 'i>,
    args: v8::FunctionCallbackArguments<'s>,
    _return_value: v8::ReturnValue<'s>,
) {
    let result = deno_core::serde_v8::from_v8::<TypeScriptRunResult>(scope, args.get(0))
        .unwrap_or_else(|error| error_result("SerializationError", error.to_string()));
    scope.set_slot(StoppedProgram(result));
    // A JavaScript exception can be caught and retried indefinitely. This
    // cooperative boundary exits the disposable isolate with its captured result.
    scope.thread_safe_handle().terminate_execution();
}

/// The bridge a settlement binding was built with.
///
/// # Safety
///
/// Only for the arguments of a binding `execute` installed: their data holds
/// a pointer to a bridge that lives, unaliased, while the script runs.
///
/// The lifetimes are not checked. The pointer comes from the
/// `&mut SettlementBridge` that `execute` holds for the whole script run, so
/// the bridge and the references in it outlive every binding call. The
/// caller uses the returned reference only within its binding call, and the
/// bridge's methods never store a reference into it, so naming lifetimes
/// shorter than the bridge's own cannot let a reference outlive its data.
unsafe fn settlement_bridge<'a>(
    args: &v8::FunctionCallbackArguments<'_>,
) -> Option<&'a mut SettlementBridge<'a, 'a>> {
    let bridge = v8::Local::<v8::External>::try_from(args.data()).ok()?;
    // SAFETY: see the function's contract.
    unsafe { bridge.value().cast::<SettlementBridge<'a, 'a>>().as_mut() }
}

/// The JSON value a binding received as its first argument, read like the
/// program's result.
fn binding_argument<'s, T: serde::de::DeserializeOwned>(
    scope: &mut v8::PinScope<'s, '_>,
    args: &v8::FunctionCallbackArguments<'s>,
) -> Option<T> {
    let text = strict_v8_string(scope, args.get(0)).ok()?;
    serde_json::from_str(&text).ok()
}

fn return_json<'s>(
    scope: &mut v8::PinScope<'s, '_>,
    mut return_value: v8::ReturnValue<'s>,
    json: &str,
) {
    if let Some(text) = v8::String::new(scope, json) {
        return_value.set(text.into());
    }
}

#[derive(serde::Deserialize)]
struct SettledCallQuery {
    id: String,
    function: ToolFunction,
}

/// The records of a round that ended, from the first one Core may hold
/// otherwise.
#[derive(serde::Deserialize)]
struct EndedRoundQuery {
    from: usize,
    tool_state: Vec<ToolState>,
}

/// `__harnessSettleCall(call)`: the rejection of a new call Core settles
/// itself, as JSON, or `undefined`.
fn settle_call_binding<'s, 'i>(
    scope: &mut v8::PinScope<'s, 'i>,
    args: v8::FunctionCallbackArguments<'s>,
    return_value: v8::ReturnValue<'s>,
) {
    // SAFETY: `execute` installs this binding with a bridge.
    let Some(bridge) = (unsafe { settlement_bridge(&args) }) else {
        return;
    };
    let Some(query) = binding_argument::<SettledCallQuery>(scope, &args) else {
        return;
    };
    if let Some(rejection) = bridge
        .settle_call(&query.id, &query.function)
        .and_then(|rejection| serde_json::to_string(&rejection).ok())
    {
        return_json(scope, return_value, &rejection);
    }
}

/// `__harnessSettleRound(round)`: the next round as JSON when Core settled
/// the round that ended with `round.tool_state` from `round.from` on, or
/// `undefined`.
fn settle_round_binding<'s, 'i>(
    scope: &mut v8::PinScope<'s, 'i>,
    args: v8::FunctionCallbackArguments<'s>,
    return_value: v8::ReturnValue<'s>,
) {
    // SAFETY: `execute` installs this binding with a bridge.
    let Some(bridge) = (unsafe { settlement_bridge(&args) }) else {
        return;
    };
    let Some(ended) = binding_argument::<EndedRoundQuery>(scope, &args) else {
        return;
    };
    match bridge.settle_round(ended.from, ended.tool_state) {
        Some(next) => return_json(scope, return_value, &next),
        None if bridge.abandoned => {
            scope.thread_safe_handle().terminate_execution();
        }
        None => {}
    }
}

/// `__harnessAbandonSettlement(undoLastRound)`: stops the isolate, so the
/// round runs again as a replay.
fn abandon_settlement_binding<'s, 'i>(
    scope: &mut v8::PinScope<'s, 'i>,
    args: v8::FunctionCallbackArguments<'s>,
    _return_value: v8::ReturnValue<'s>,
) {
    // SAFETY: `execute` installs this binding with a bridge.
    if let Some(bridge) = unsafe { settlement_bridge(&args) } {
        bridge.abandon(args.get(0).is_true());
    }
    scope.thread_safe_handle().terminate_execution();
}

impl ExecutionWatchdog {
    fn start(isolate_handle: v8::IsolateHandle, deadline: RoundDeadline) -> Self {
        let state = Signal::new(WatchdogState::default());
        let thread = thread::spawn({
            let state = state.clone();
            move || {
                let mut watched = state.lock();
                while !watched.stopped {
                    let (next, passed) = deadline.wait_until_passed(&state, watched);
                    watched = next;
                    if passed && !watched.stopped {
                        isolate_handle.terminate_execution();
                        return;
                    }
                }
            }
        });
        Self {
            state,
            thread: Some(thread),
        }
    }
}

impl Drop for ExecutionWatchdog {
    fn drop(&mut self) {
        self.state.lock().stopped = true;
        self.state.notify_all();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

macro_rules! v8_exception_result {
    ($scope:expr, $fallback:expr) => {{
        if $scope.has_terminated() || $scope.is_execution_terminating() {
            Err("TypeScript execution exceeded the process safety deadline".to_string())
        } else {
            let message = $scope
                .exception()
                .and_then(|exception| exception.to_string($scope))
                .map(|message| message.to_rust_string_lossy($scope))
                .unwrap_or_else(|| $fallback.to_string());
            Ok(error_result("ExecutionError", message))
        }
    }};
}

/// Runs a program in fresh isolates, one per validation replay, each on the
/// permit `evaluator` holds. `request.deadline` bounds all the replays together,
/// including the wait for the permit and the time spent building their
/// sources, creating and disposing their isolates and validating tool
/// arguments: each isolate runs only for what is left.
///
/// With `request.settlement`, the rounds Core settles itself go on in the
/// same isolate. When the program gives them up, the round it gave up runs
/// again in a fresh isolate without settlement, as a replay, under the
/// deadline Core gives that replay.
fn run_typescript(
    request: EvaluationRequest<'_>,
    evaluator: &mut Evaluator<'_>,
) -> Result<TypeScriptRunResult, String> {
    let saved = request.partial_evaluation;
    let mut result = run_in_isolates(request, evaluator)?;
    result.keep_replayed_operations(&saved.tool_state);
    Ok(result)
}

impl TypeScriptRunResult {
    /// The isolate receives and returns only each operation's state, as
    /// JavaScript values, so the fields a newer build saved on an operation do
    /// not come back. An operation the program replayed unchanged is the saved
    /// operation, with all its fields (ADR 0044); one it called anew is what
    /// the isolate returned.
    fn keep_replayed_operations(&mut self, saved: &[ToolStateItem]) {
        let returned = match self {
            Self::PartialEvaluation {
                partial_evaluation, ..
            } => &mut partial_evaluation.tool_state,
            Self::CodeResult { tool_state, .. } => tool_state,
            Self::Error { .. } => return,
        };
        let saved: HashMap<&str, &ToolStateItem> =
            saved.iter().map(|item| (item.state.id(), item)).collect();
        for item in returned {
            if let Some(&saved) = saved.get(item.state.id())
                && same_javascript_value(&saved.state, &item.state)
            {
                item.clone_from(saved);
            }
        }
    }
}

/// Whether two operation states are the same value once in the isolate, where
/// every number is a double.
fn same_javascript_value(left: &ToolState, right: &ToolState) -> bool {
    match (serde_json::to_value(left), serde_json::to_value(right)) {
        (Ok(left), Ok(right)) => same_json_as_javascript(&left, &right),
        _ => false,
    }
}

fn same_json_as_javascript(left: &Value, right: &Value) -> bool {
    match (left, right) {
        (Value::Number(left), Value::Number(right)) => left.as_f64() == right.as_f64(),
        (Value::Array(left), Value::Array(right)) => {
            left.len() == right.len()
                && left
                    .iter()
                    .zip(right)
                    .all(|(left, right)| same_json_as_javascript(left, right))
        }
        (Value::Object(left), Value::Object(right)) => {
            left.len() == right.len()
                && left.iter().all(|(key, left)| {
                    right
                        .get(key)
                        .is_some_and(|right| same_json_as_javascript(left, right))
                })
        }
        _ => left == right,
    }
}

fn run_in_isolates(
    mut request: EvaluationRequest<'_>,
    evaluator: &mut Evaluator<'_>,
) -> Result<TypeScriptRunResult, String> {
    let mut deadline = request.deadline.clone();
    let transpiled = match transpile(&request.partial_evaluation.code) {
        Ok(code) => code,
        Err(error) => return Ok(error_result("SyntaxError", error)),
    };
    // The start of the round the program runs, after those settled before it.
    let mut round = RoundStart::of(&request);
    let mut settlement = request.settlement.take();
    // Whether the program ran in this round. A deadline that passes before it
    // does was spent by other work, not by the program.
    let mut ran = false;
    let out_of_time = |tool_state, ran, limit| {
        if ran {
            deadline_result(tool_state, limit)
        } else {
            no_time_left_result(tool_state, limit)
        }
    };
    for _ in 0..=request.max_program_operations {
        let source = match build_source(&round, &request, &transpiled) {
            Ok(source) => source,
            Err(error) => return Ok(error_result("SerializationError", error)),
        };
        if v8_string_bytes(&source) > MAX_SOURCE_BYTES {
            return Ok(memory_limit_result(round.evaluation.tool_state));
        }

        initialize_v8();
        // The evaluator outlives every isolate created here, so the permit is
        // released only after the isolate is disposed.
        if !evaluator.hold_before(&deadline) {
            return Ok(out_of_time(
                round.evaluation.tool_state,
                ran,
                deadline.limit(),
            ));
        }
        let array_buffer_budget = ArrayBufferBudget::new();
        let params = v8::CreateParams::default()
            .heap_limits(INITIAL_HEAP_BYTES, MAX_HEAP_BYTES)
            .array_buffer_allocator(array_buffer_budget.allocator());
        let mut isolate = v8::Isolate::new(params);
        #[cfg(test)]
        ISOLATES_CREATED.with(|created| created.set(created.get() + 1));
        isolate.set_allow_wasm_code_generation_callback(refuse_wasm_code_generation);
        let isolate_handle = isolate.thread_safe_handle();
        let heap_limit_monitor = HeapLimitMonitor {
            limit_reached: AtomicBool::new(false),
            isolate_handle: isolate_handle.clone(),
        };
        let mut isolate = HeapLimitedIsolate::new(isolate, &heap_limit_monitor);
        if deadline.passed() {
            return Ok(out_of_time(
                round.evaluation.tool_state,
                ran,
                deadline.limit(),
            ));
        }
        let _watchdog = ExecutionWatchdog::start(isolate_handle, deadline.clone());
        ran = true;
        let mut bridge = settlement.as_deref_mut().map(|core| {
            SettlementBridge::new(core, &request, source.len(), &round.evaluation.tool_state)
        });
        let result = execute(isolate.isolate_mut(), &source, bridge.as_mut());
        let (settled, abandoned) = bridge.map_or((false, false), |bridge| {
            (bridge.settled_any, bridge.abandoned)
        });
        let stopped = isolate.isolate_mut().remove_slot::<StoppedProgram>();
        let memory_limit_reached = isolate.limit_reached();
        if (settled || abandoned)
            && let Some(core) = settlement.as_deref()
        {
            round = core.current_round();
        }
        if abandoned {
            // The round runs again as Core would run its replay.
            if let Some(core) = settlement.take() {
                deadline = core.replay_deadline();
                ran = false;
            }
            continue;
        }
        if let Some(StoppedProgram(result)) = stopped {
            return Ok(result);
        }
        if memory_limit_reached {
            return Ok(memory_limit_result(round.evaluation.tool_state));
        }
        // The process safety deadline is the only error `execute` returns.
        let Ok(result) = result else {
            return Ok(deadline_result(
                round.evaluation.tool_state,
                deadline.limit(),
            ));
        };
        let TypeScriptRunResult::PartialEvaluation {
            mut partial_evaluation,
            logs,
        } = result
        else {
            return Ok(result);
        };
        let validation = reject_invalid_pending_tools(
            &mut partial_evaluation.tool_state,
            request.tools,
            request.agent_types,
        );
        if !validation.rejected_any || validation.has_valid_pending {
            return Ok(TypeScriptRunResult::PartialEvaluation {
                partial_evaluation,
                logs,
            });
        }
        round.evaluation = partial_evaluation;
    }
    Ok(error_result(
        "ExecutionError",
        "run_typescript exceeded the validation replay limit",
    ))
}

/// What the template's settlement bindings reach while one isolate runs:
/// Core's decisions, and the size of the records of the round the program
/// runs.
struct SettlementBridge<'b, 'r> {
    core: &'b mut (dyn RoundSettlement + 'r),
    request: &'b EvaluationRequest<'r>,
    /// Length of the source the isolate runs.
    source_len: usize,
    /// Serialized length of each record of the round the program runs.
    record_lengths: Vec<usize>,
    /// Whether Core settled a round in this isolate.
    settled_any: bool,
    /// Set once the program gave up settling rounds: its round runs again
    /// as a replay.
    abandoned: bool,
}

impl<'b, 'r> SettlementBridge<'b, 'r> {
    fn new(
        core: &'b mut (dyn RoundSettlement + 'r),
        request: &'b EvaluationRequest<'r>,
        source_len: usize,
        tool_state: &[ToolStateItem],
    ) -> Self {
        Self {
            core,
            request,
            source_len,
            record_lengths: tool_state
                .iter()
                .map(|item| record_length(&item.state))
                .collect(),
            settled_any: false,
            abandoned: false,
        }
    }

    /// The rejection for a new call Core settles itself. A call with invalid
    /// arguments, or for a tool the program does not have, ends the round as
    /// before, where the validation replay handles it.
    fn settle_call(&mut self, id: &str, function: &ToolFunction) -> Option<Value> {
        if self.abandoned {
            return None;
        }
        let tool = self
            .request
            .tools
            .iter()
            .find(|tool| tool.name == function.name)?;
        if validate_tool_arguments(tool, &function.arguments, self.request.agent_types).is_some() {
            return None;
        }
        self.core.settle_call(id, function)
    }

    /// The next round, as JSON the template continues it from, when Core
    /// settled the round that ended with `operations` from `from` on.
    fn settle_round(&mut self, from: usize, operations: Vec<ToolState>) -> Option<String> {
        if self.abandoned || from > self.record_lengths.len() {
            return None;
        }
        let NextRound {
            from,
            tool_state,
            execution_id,
            round,
            budget_error,
        } = self.core.next_round(from, operations)?;
        let mut record_lengths = self.record_lengths[..from].to_vec();
        record_lengths.extend(tool_state.iter().map(record_length));
        let records_len = record_lengths
            .iter()
            .fold(0_usize, |total, length| total.saturating_add(*length));
        if !self.far_from_the_source_limit(records_len) {
            self.abandon(true);
            return None;
        }
        self.record_lengths = record_lengths;
        self.settled_any = true;
        serde_json::to_string(&json!({
            "from": from,
            "tool_state": tool_state,
            "execution_id": execution_id,
            "round": round,
            "budget_error": budget_error,
        }))
        .ok()
    }

    /// Whether a replay of the next round, whose records serialize to
    /// `records_len` bytes, would build a source of at most
    /// `MAX_SETTLED_SOURCE_BYTES`. That source holds what the one this
    /// isolate runs holds, with those records, and V8 stores a string in at
    /// most two bytes for each UTF-8 byte.
    fn far_from_the_source_limit(&self, records_len: usize) -> bool {
        self.source_len
            .saturating_add(records_len)
            .saturating_mul(2)
            <= MAX_SETTLED_SOURCE_BYTES
    }

    fn abandon(&mut self, undo_last_round: bool) {
        if self.abandoned {
            return;
        }
        self.abandoned = true;
        self.core.abandon(undo_last_round);
    }
}

/// Length of one record in the JSON a replay's source embeds. A record that
/// does not serialize counts as past the limit, so its round replays.
fn record_length(operation: &ToolState) -> usize {
    json_len(operation).unwrap_or(MAX_SETTLED_SOURCE_BYTES)
}

#[derive(Default)]
struct PendingValidation {
    rejected_any: bool,
    has_valid_pending: bool,
}

fn reject_invalid_pending_tools(
    tool_state: &mut [ToolStateItem],
    tools: &[TypeScriptTool],
    agent_types: &[String],
) -> PendingValidation {
    let mut result = PendingValidation::default();
    for item in tool_state {
        let ToolState::Pending { kind, id, function } = &item.state else {
            continue;
        };
        let Some(tool) = tools.iter().find(|tool| tool.name == function.name) else {
            result.has_valid_pending = true;
            continue;
        };
        let Some(error) = validate_tool_arguments(tool, &function.arguments, agent_types) else {
            result.has_valid_pending = true;
            continue;
        };
        item.state = ToolState::Rejected {
            kind: kind.clone(),
            id: id.clone(),
            function: function.clone(),
            error,
            content: Vec::new(),
            unknown: Default::default(),
        };
        result.rejected_any = true;
    }
    result
}

/// A program's tool call goes through the same argument check as a direct call
/// (`validate_arguments`), worded for the program. A schema that does not
/// compile leaves the call to the tool, as before.
fn validate_tool_arguments(
    tool: &TypeScriptTool,
    arguments: &Value,
    agent_types: &[String],
) -> Option<Value> {
    let invalid = |summary: String| {
        // Recorded like any other tool failure: `name` holds the error code.
        json!({
            "name": "invalid_arguments",
            "message": format!(
                "Invalid arguments for {}: {summary}",
                tool.programmatic_name.display_name()
            ),
        })
    };
    let rejection = validate_arguments(
        tool.runtime_builtin,
        &tool.input_schema,
        arguments,
        agent_types,
    )
    .err()?;
    let summary = rejection.detail(&tool.input_schema);
    match rejection {
        ArgumentsRejection::InvalidSchema(_) => None,
        ArgumentsRejection::Domain(_) => Some(invalid(summary)),
        ArgumentsRejection::Schema { error, .. } => {
            let mut rejection = invalid(summary);
            rejection["details"] = json!({
                "type": "jsonSchemaArgumentValidationError",
                "functionName": tool.name,
                "argumentsValidationErrors": format_ajv_validation_errors(error),
            });
            Some(rejection)
        }
    }
}

fn format_ajv_validation_errors(error: jsonschema::ValidationError<'_>) -> Vec<Value> {
    use jsonschema::error::ValidationErrorKind;

    let instance_path = error.instance_path().to_string();
    let schema_path = format!("#{}", error.schema_path());
    let keyword = error.kind().keyword();
    let (params, message) = ajv_error_details(error.kind(), &error);
    match error.kind() {
        ValidationErrorKind::AdditionalProperties { unexpected } => unexpected
            .iter()
            .take(1)
            .map(|property| {
                json!({
                    "instancePath": instance_path,
                    "schemaPath": schema_path,
                    "keyword": keyword,
                    "params": {"additionalProperty": property},
                    "message": "must NOT have additional properties",
                })
            })
            .collect(),
        ValidationErrorKind::Required { property } => vec![json!({
            "instancePath": instance_path,
            "schemaPath": schema_path,
            "keyword": keyword,
            "params": {"missingProperty": property},
            "message": format!("must have required property '{}'", property.as_str().unwrap_or_default()),
        })],
        _ => vec![json!({
            "instancePath": instance_path,
            "schemaPath": schema_path,
            "keyword": keyword,
            "params": params,
            "message": message,
        })],
    }
}

fn ajv_error_details(
    kind: &jsonschema::error::ValidationErrorKind,
    error: &jsonschema::ValidationError<'_>,
) -> (Value, String) {
    use jsonschema::error::TypeKind;
    use jsonschema::error::ValidationErrorKind;

    match kind {
        ValidationErrorKind::Constant { expected_value } => (
            json!({"allowedValue": expected_value}),
            "must be equal to constant".to_string(),
        ),
        ValidationErrorKind::Enum { options } => (
            json!({"allowedValues": options}),
            "must be equal to one of the allowed values".to_string(),
        ),
        ValidationErrorKind::ExclusiveMaximum { limit } => (
            json!({"comparison": "<", "limit": limit}),
            format!("must be < {limit}"),
        ),
        ValidationErrorKind::ExclusiveMinimum { limit } => (
            json!({"comparison": ">", "limit": limit}),
            format!("must be > {limit}"),
        ),
        ValidationErrorKind::Format { format } => (
            json!({"format": format}),
            format!("must match format \"{format}\""),
        ),
        ValidationErrorKind::Maximum { limit } => (
            json!({"comparison": "<=", "limit": limit}),
            format!("must be <= {limit}"),
        ),
        ValidationErrorKind::Minimum { limit } => (
            json!({"comparison": ">=", "limit": limit}),
            format!("must be >= {limit}"),
        ),
        ValidationErrorKind::MaxItems { limit } => (
            json!({"limit": limit}),
            format!("must NOT have more than {limit} items"),
        ),
        ValidationErrorKind::MinItems { limit } => (
            json!({"limit": limit}),
            format!("must NOT have fewer than {limit} items"),
        ),
        ValidationErrorKind::MaxLength { limit } => (
            json!({"limit": limit}),
            format!("must NOT have more than {limit} characters"),
        ),
        ValidationErrorKind::MinLength { limit } => (
            json!({"limit": limit}),
            format!("must NOT have fewer than {limit} characters"),
        ),
        ValidationErrorKind::MaxProperties { limit } => (
            json!({"limit": limit}),
            format!("must NOT have more than {limit} properties"),
        ),
        ValidationErrorKind::MinProperties { limit } => (
            json!({"limit": limit}),
            format!("must NOT have fewer than {limit} properties"),
        ),
        ValidationErrorKind::MultipleOf { multiple_of } => (
            json!({"multipleOf": multiple_of}),
            format!("must be multiple of {multiple_of}"),
        ),
        ValidationErrorKind::Pattern { pattern } => (
            json!({"pattern": pattern}),
            format!("must match pattern \"{pattern}\""),
        ),
        ValidationErrorKind::Type { kind } => {
            let expected = match kind {
                TypeKind::Single(value) => Value::String(value.to_string()),
                TypeKind::Multiple(values) => Value::Array(
                    values
                        .into_iter()
                        .map(|value| Value::String(value.to_string()))
                        .collect(),
                ),
            };
            let display = match &expected {
                Value::String(value) => value.clone(),
                Value::Array(values) => values
                    .iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>()
                    .join(","),
                _ => String::new(),
            };
            (json!({"type": expected}), format!("must be {display}"))
        }
        _ => (json!({}), error.to_string()),
    }
}

fn initialize_v8() {
    INITIALIZE_V8.call_once(|| {
        // Programs never use WebAssembly, and a Wasm memory is reserved
        // outside the V8 heap, so the heap limit does not bound it. With a
        // limit of zero pages no Wasm memory can hold any bytes. V8 reads
        // flags once at initialization and applies them to every isolate in
        // the process; this module creates all of them and none runs Wasm.
        v8::V8::set_flags_from_string("--wasm-max-mem-pages=0");
        // A program's `ArrayBuffer` budget is reused once its unreachable
        // buffers are freed. V8 frees them on a background thread by default,
        // so a garbage collection can return before the budget is back, and
        // the next allocation near the limit fails although the program holds
        // little. Freeing them during the collection makes the budget
        // available as soon as V8 retries the allocation.
        v8::V8::set_flags_from_string("--no-concurrent-array-buffer-sweeping");
        let platform = v8::new_default_platform(0, false).make_shared();
        v8::V8::initialize_platform(platform);
        v8::V8::initialize();
    });
}

fn transpile(code: &str) -> Result<String, String> {
    let mut parsed = parse_typescript(code)?;
    if let Some(rewritten) = without_top_level_main_calls(&parsed) {
        parsed = parse_typescript(&rewritten)?;
    }
    parsed
        .transpile(
            &TranspileOptions::default(),
            &TranspileModuleOptions::default(),
            &EmitOptions::default(),
        )
        .map(|result| result.into_source().text)
        .map_err(|error| error.to_string())
}

fn parse_typescript(code: &str) -> Result<ParsedSource, String> {
    parse_program(ParseParams {
        specifier: ModuleSpecifier::parse("file:///run_typescript.ts")
            .map_err(|error| error.to_string())?,
        text: code.to_string().into(),
        media_type: MediaType::TypeScript,
        capture_tokens: false,
        maybe_syntax: None,
        scope_analysis: false,
    })
    .map_err(|error| error.to_string())
}

/// Returns the program without its top-level statements that call `main`, if any.
///
/// The sandbox calls `main` after evaluating the program, so a program that
/// also calls it would run `main`, and every tool call in it, twice. Each
/// statement becomes an empty statement so that automatic semicolon insertion
/// cannot join its neighbors.
fn without_top_level_main_calls(parsed: &ParsedSource) -> Option<String> {
    let removals = parsed
        .program_ref()
        .body()
        .filter_map(|item| match item {
            ModuleItemRef::Stmt(Stmt::Expr(statement)) if calls_main(&statement.expr) => {
                let range = statement
                    .range()
                    .as_byte_range(StartSourcePos::START_SOURCE_POS);
                Some(TextChange::new(range.start, range.end, ";".to_string()))
            }
            _ => None,
        })
        .collect::<Vec<_>>();
    if removals.is_empty() {
        return None;
    }
    Some(apply_text_changes(parsed.text(), removals))
}

/// Matches `main()`, optionally awaited, voided, or chained with promise handlers.
fn calls_main(expression: &Expr) -> bool {
    match expression {
        Expr::Await(awaited) => calls_main(&awaited.arg),
        Expr::Unary(unary) if unary.op == UnaryOp::Void => calls_main(&unary.arg),
        Expr::Paren(paren) => calls_main(&paren.expr),
        Expr::Call(call) => match &call.callee {
            Callee::Expr(callee) => match callee.as_ref() {
                Expr::Ident(identifier) => &*identifier.sym == "main",
                Expr::Member(member) => {
                    matches!(
                        &member.prop,
                        MemberProp::Ident(name) if matches!(&*name.sym, "then" | "catch" | "finally")
                    ) && calls_main(&member.obj)
                }
                _ => false,
            },
            _ => false,
        },
        _ => false,
    }
}

fn build_source(
    round: &RoundStart,
    request: &EvaluationRequest<'_>,
    transpiled: &str,
) -> Result<String, String> {
    let partial_evaluation = &round.evaluation;
    let previous =
        serde_json::to_string(&partial_evaluation.tool_state).map_err(|error| error.to_string())?;
    let input =
        serde_json::to_string(&partial_evaluation.input).map_err(|error| error.to_string())?;
    let tool_bindings = request
        .tools
        .iter()
        .map(|tool| SandboxToolBinding {
            runtime_name: &tool.name,
            namespace: &tool.programmatic_name.namespace,
            function_name: &tool.programmatic_name.name,
        })
        .collect::<Vec<_>>();
    let tool_bindings = serde_json::to_string(&tool_bindings).map_err(|error| error.to_string())?;
    let original_code =
        serde_json::to_string(&partial_evaluation.code).map_err(|error| error.to_string())?;
    let execution_id =
        serde_json::to_string(&round.execution_id).map_err(|error| error.to_string())?;
    let transpiled = serde_json::to_string(transpiled).map_err(|error| error.to_string())?;
    let time_unix_ms = request.determinism.time_unix_ms.to_string();
    let random_seed = request.determinism.random_seed.to_string();
    let round_number = round.round.to_string();
    let max_program_effects = request.max_program_effects.to_string();
    let max_program_operations = request.max_program_operations.to_string();
    let budget_error = match &round.budget_error {
        Some(error) => serde_json::to_string(error).map_err(|error| error.to_string())?,
        None => "null".to_string(),
    };

    render_template(&[
        ("__PREVIOUS_OPERATIONS__", &previous),
        ("__INPUT__", &input),
        ("__TOOL_BINDINGS__", &tool_bindings),
        ("__EXECUTION_ID__", &execution_id),
        ("__ROUND__", &round_number),
        ("__ORIGINAL_CODE__", &original_code),
        ("__TIME_UNIX_MS__", &time_unix_ms),
        ("__RANDOM_SEED__", &random_seed),
        ("__MAX_PROGRAM_EFFECTS__", &max_program_effects),
        ("__MAX_PROGRAM_OPERATIONS__", &max_program_operations),
        ("__BUDGET_ERROR__", &budget_error),
        ("__USER_PROGRAM__", &transpiled),
    ])
}

/// Size of `source` once V8 stores it: one byte per character when every
/// character is in Latin-1, otherwise two bytes per UTF-16 code unit.
fn v8_string_bytes(source: &str) -> usize {
    let mut characters = 0;
    let mut utf16_units = 0;
    let mut one_byte = true;
    for character in source.chars() {
        characters += 1;
        utf16_units += character.len_utf16();
        one_byte &= u32::from(character) <= 0xFF;
    }
    if one_byte {
        characters
    } else {
        utf16_units * 2
    }
}

#[derive(Serialize)]
struct SandboxToolBinding<'a> {
    runtime_name: &'a str,
    namespace: &'a str,
    function_name: &'a str,
}

fn render_template(replacements: &[(&str, &str)]) -> Result<String, String> {
    let mut remaining = RUNTIME_TEMPLATE;
    let mut rendered = String::with_capacity(
        RUNTIME_TEMPLATE.len()
            + replacements
                .iter()
                .map(|(_, value)| value.len())
                .sum::<usize>(),
    );
    for (marker, value) in replacements {
        let Some((prefix, suffix)) = remaining.split_once(marker) else {
            return Err(format!("runtime template is missing marker {marker}"));
        };
        rendered.push_str(prefix);
        rendered.push_str(value);
        remaining = suffix;
    }
    rendered.push_str(remaining);
    Ok(rendered)
}

fn execute(
    isolate: &mut v8::OwnedIsolate,
    source: &str,
    settlement: Option<&mut SettlementBridge<'_, '_>>,
) -> Result<TypeScriptRunResult, String> {
    v8::scope!(let handle_scope, isolate);
    let context = v8::Context::new(handle_scope, Default::default());
    let scope = &mut v8::ContextScope::new(handle_scope, context);
    v8::tc_scope!(let try_catch, scope);

    let global = context.global(try_catch);
    let Some(webassembly) = v8::String::new(try_catch, "WebAssembly") else {
        return Ok(error_result(
            "V8Error",
            "could not allocate the WebAssembly binding name",
        ));
    };
    // The global is the only reference to the WebAssembly namespace that
    // scripts can reach, so deleting it before any script runs removes
    // `WebAssembly.Memory` and the rest of the API for good.
    if global.delete(try_catch, webassembly.into()) != Some(true) {
        return Ok(error_result(
            "V8Error",
            "could not remove the WebAssembly binding",
        ));
    }
    let Some(name) = v8::String::new(try_catch, "__harnessStopAtBudget") else {
        return Ok(error_result(
            "V8Error",
            "could not allocate the budget-stop binding",
        ));
    };
    let Some(stop) = v8::Function::new(try_catch, stop_program_at_budget) else {
        return Ok(error_result(
            "V8Error",
            "could not construct the budget-stop binding",
        ));
    };
    if global.set(try_catch, name.into(), stop.into()) != Some(true) {
        return Ok(error_result(
            "V8Error",
            "could not install the budget-stop binding",
        ));
    }
    if let Some(settlement) = settlement {
        // The bindings reach the bridge through this pointer only while the
        // script below runs, on this thread; the bridge outlives that run.
        let bridge = v8::External::new(try_catch, std::ptr::from_mut(settlement).cast::<c_void>());
        let bindings: [(&str, v8::FunctionCallback); 3] = [
            ("__harnessSettleCall", settle_call_binding.map_fn_to()),
            ("__harnessSettleRound", settle_round_binding.map_fn_to()),
            (
                "__harnessAbandonSettlement",
                abandon_settlement_binding.map_fn_to(),
            ),
        ];
        for (name, callback) in bindings {
            let Some(name) = v8::String::new(try_catch, name) else {
                return Ok(error_result(
                    "V8Error",
                    "could not allocate a settlement binding name",
                ));
            };
            let Some(function) = v8::Function::builder_raw(callback)
                .data(bridge.into())
                .build(try_catch)
            else {
                return Ok(error_result(
                    "V8Error",
                    "could not construct a settlement binding",
                ));
            };
            if global.set(try_catch, name.into(), function.into()) != Some(true) {
                return Ok(error_result(
                    "V8Error",
                    "could not install a settlement binding",
                ));
            }
        }
    }

    let Some(source) = v8::String::new(try_catch, source) else {
        return Ok(error_result(
            "V8Error",
            "could not allocate the TypeScript source",
        ));
    };
    let Some(script) = v8::Script::compile(try_catch, source, None) else {
        return v8_exception_result!(try_catch, "TypeScript compilation failed");
    };
    let Some(value) = script.run(try_catch) else {
        return v8_exception_result!(try_catch, "TypeScript execution failed");
    };
    try_catch.perform_microtask_checkpoint();
    if try_catch.has_terminated() || try_catch.is_execution_terminating() {
        return Err("TypeScript execution exceeded the process safety deadline".to_string());
    }

    let Ok(promise) = v8::Local::<v8::Promise>::try_from(value) else {
        return Ok(error_result(
            "ExecutionError",
            "TypeScript runtime did not return a promise",
        ));
    };
    match promise.state() {
        v8::PromiseState::Pending => Ok(error_result(
            "ExecutionError",
            "TypeScript execution did not settle; unresolved promises are not supported",
        )),
        v8::PromiseState::Rejected => {
            let error = promise.result(try_catch);
            let Some(message) = error.to_string(try_catch) else {
                return Ok(error_result(
                    "ExecutionError",
                    "TypeScript runtime promise was rejected",
                ));
            };
            match strict_v8_string(try_catch, message.into()) {
                Ok(message) => Ok(error_result("ExecutionError", message)),
                Err(error) => Ok(error_result("SerializationError", error)),
            }
        }
        v8::PromiseState::Fulfilled => {
            let value = promise.result(try_catch);
            let serialized = match strict_v8_string(try_catch, value) {
                Ok(serialized) => serialized,
                Err(error) => {
                    return Ok(error_result(
                        "SerializationError",
                        format!("invalid serialized result from the TypeScript isolate: {error}"),
                    ));
                }
            };
            let value = match serde_json::from_str::<Value>(&serialized) {
                Ok(value) => value,
                Err(_) => {
                    return Ok(error_result(
                        "SerializationError",
                        "TypeScript isolate result is not valid JSON; values must contain valid Unicode",
                    ));
                }
            };
            Ok(
                serde_json::from_value::<TypeScriptRunResult>(value).unwrap_or_else(|error| {
                    error_result(
                        "SerializationError",
                        format!("invalid result from the TypeScript isolate: {error}"),
                    )
                }),
            )
        }
    }
}

fn strict_v8_string<'s>(
    scope: &mut v8::PinScope<'s, '_>,
    value: v8::Local<'s, v8::Value>,
) -> Result<String, String> {
    let utf16 = deno_core::serde_v8::from_v8::<deno_core::serde_v8::U16String>(scope, value)
        .map_err(|error| format!("expected a string result: {error}"))?;
    String::from_utf16(&utf16).map_err(|_| "serialized result contains invalid Unicode".to_string())
}

fn error_result(name: &str, message: impl Into<String>) -> TypeScriptRunResult {
    TypeScriptRunResult::Error {
        error: json!({"name": name, "message": message.into()}),
    }
}

fn memory_limit_result(tool_state: Vec<ToolStateItem>) -> TypeScriptRunResult {
    let memory_limit_mib = MAX_HEAP_BYTES / (1024 * 1024);
    let operation_count = tool_state.len();
    TypeScriptRunResult::CodeResult {
        stdout: None,
        stderr: None,
        tool_state,
        log_positions: Vec::new(),
        result: CodeResult::Error {
            error: json!({
                "name": "MemoryLimitError",
                "message": format!(
                    "run_typescript exceeded its {memory_limit_mib} MiB memory limit with {operation_count} recorded operations. Retry with fewer tool calls in each run_typescript block, request smaller tool results, or split the work across multiple run_typescript calls. Return only the fields needed for the next step instead of every full tool result."
                ),
                "details": {
                    "memoryLimitMiB": memory_limit_mib,
                    "operationCount": operation_count,
                },
            }),
        },
    }
}

/// The program ran past its execution limit. Like the memory limit, it
/// ends with a result that keeps the tool calls that ran, so the model does
/// not repeat them.
fn deadline_result(tool_state: Vec<ToolStateItem>, timeout: Duration) -> TypeScriptRunResult {
    let timeout_s = timeout.as_secs_f64();
    TypeScriptRunResult::CodeResult {
        stdout: None,
        stderr: None,
        tool_state,
        log_positions: Vec::new(),
        result: CodeResult::RoundCut {
            cut: RoundCut::RanPastDeadline,
            error: json!({
                "name": "ExecutionTimeoutError",
                "message": format!(
                    "run_typescript exceeded its {timeout_s} s execution limit. Each time tool results arrive, the program runs again from the start and replays the earlier calls, so the limit covers all the work before the next new tool call. Do less computation in one run_typescript call, or split the work across multiple run_typescript calls."
                ),
            }),
        },
    }
}

/// The deadline passed before the program ran in this round: earlier
/// programs of the same Host step, or the wait for a free isolate, used it.
/// The same error name as [`deadline_result`] and a cut round of its own
/// kind, with a message that does not send the model to rewrite working code.
fn no_time_left_result(tool_state: Vec<ToolStateItem>, timeout: Duration) -> TypeScriptRunResult {
    let timeout_s = timeout.as_secs_f64();
    TypeScriptRunResult::CodeResult {
        stdout: None,
        stderr: None,
        tool_state,
        log_positions: Vec::new(),
        result: CodeResult::RoundCut {
            cut: RoundCut::NoTimeLeft,
            error: json!({
                "name": "ExecutionTimeoutError",
                "message": format!(
                    "run_typescript had no time left to run: other work before it, such as earlier programs in the same step or the wait for a free sandbox, used up its {timeout_s} s execution limit. The program was not at fault: run it again unchanged. If it stops at the same point again, split the work across multiple run_typescript calls."
                ),
            }),
        },
    }
}

const RUNTIME_TEMPLATE: &str = r#"
"use strict";

(async function () {
  let __previous = __PREVIOUS_OPERATIONS__;
  const __input = __INPUT__;
  const __toolBindings = __TOOL_BINDINGS__;
  let __executionId = __EXECUTION_ID__;
  let __round = __ROUND__;
  const __originalCode = __ORIGINAL_CODE__;
  const __timeUnixMs = __TIME_UNIX_MS__;
  const __randomSeed = __RANDOM_SEED__;
  const __maxProgramEffects = __MAX_PROGRAM_EFFECTS__;
  const __maxProgramOperations = __MAX_PROGRAM_OPERATIONS__;
  let __budgetError = __BUDGET_ERROR__;
  const __stopAtBudget = globalThis.__harnessStopAtBudget;
  delete globalThis.__harnessStopAtBudget;
  // Core's settlement of rounds while the program runs, when Core offers it.
  const __settleCall = globalThis.__harnessSettleCall;
  const __settleRound = globalThis.__harnessSettleRound;
  const __abandonSettlement = globalThis.__harnessAbandonSettlement;
  delete globalThis.__harnessSettleCall;
  delete globalThis.__harnessSettleRound;
  delete globalThis.__harnessAbandonSettlement;
  const __output = [];
  const __stdout = [];
  const __stdoutPositions = [];
  const __stderr = [];
  let __index = 0;
  let __replayed = 0;
  let __lastRoundStart = __firstOperationOfLastRound();
  let __diverged = false;
  let __stepDepth = 0;
  let __stepRandomState = 0;
  let __externalEffectCount = 0;
  let __pendingBatchClosing = false;
  let __pendingBatchClosed = false;
  // A round whose new calls Core all settles goes on in this isolate as the
  // next round, with the records a replay would have. These track the calls
  // of the open batch: rejected at once when Core settled them, as a replay
  // rejects them, or left to the Host.
  let __settledInBatch = 0;
  let __unsettledInBatch = 0;
  // A fresh step() callback runs on other microtask turns than its replay,
  // and may change state its replay leaves alone, so the rounds after it
  // end as before.
  let __ranFreshStep = false;
  // After a round settled here, until the next new tool call: a replay could
  // reuse an operation the ended round recorded after its batch of calls,
  // so a new operation in this span gives up and evaluates the round again.
  let __settledRoundUnconfirmed = false;
  // The records from this index on may differ from those Core holds for the
  // round: Core settled them, and the program holds them as it parsed them.
  // The next round Core settles gets them again from here, so Core keeps
  // them as a replay records them.
  let __sendFrom = 0;
  const __OriginalPromise = Promise;
  const __OriginalPromiseResolve = Promise.resolve.bind(Promise);
  const __OriginalPromiseReject = Promise.reject.bind(Promise);
  const __OriginalPromiseThen = Promise.prototype.then;
  const __OriginalJSONParse = JSON.parse.bind(JSON);
  const __OriginalJSONStringify = JSON.stringify.bind(JSON);
  const __OriginalArrayIsArray = Array.isArray.bind(Array);
  const __OriginalObjectCreate = Object.create.bind(Object);
  const __OriginalObjectKeys = Object.keys.bind(Object);
  const __OriginalObjectSetPrototypeOf = Object.setPrototypeOf.bind(Object);
  const __OriginalTypeError = TypeError;
  const __someOutput = Array.prototype.some.bind(__output);
  const __joinStdout = Array.prototype.join.bind(__stdout);
  const __joinStderr = Array.prototype.join.bind(__stderr);
  let __resolvePendingToolBarrier = () => {};
  const __pendingToolBarrier = new __OriginalPromise((resolve) => {
    __resolvePendingToolBarrier = resolve;
  });

  function __serialize(value) {
    if (value === undefined) return null;
    return __OriginalJSONParse(__OriginalJSONStringify(value));
  }

  function __serializeError(error) {
    try {
      if (error instanceof ToolError) {
        return __serialize({
          name: error.name,
          message: error.message,
          stack: error.stack,
          code: error.code,
          tool: error.tool,
          details: error.details,
          structuredContent: error.structuredContent,
        });
      }
      if (error instanceof Error) {
        return __serialize({ name: error.name, message: error.message, stack: error.stack });
      }
      return __serialize(error);
    } catch (_) {
      try {
        return { name: "Error", message: String(error) };
      } catch (_) {
        return { name: "Error", message: "unserializable error" };
      }
    }
  }

  function __copyJSONDataWithoutHooks(value, ancestors) {
    if (value === null || typeof value === "string" || typeof value === "boolean") return value;
    if (typeof value === "number") {
      return value === value && value !== Infinity && value !== -Infinity ? value : null;
    }
    if (typeof value === "bigint") {
      throw new __OriginalTypeError("BigInt values cannot be serialized to JSON");
    }
    if (typeof value !== "object") return undefined;

    for (let index = 0; index < ancestors.length; index += 1) {
      if (ancestors[index] === value) {
        throw new __OriginalTypeError("Converting circular structure to JSON");
      }
    }
    ancestors[ancestors.length] = value;

    let copy;
    if (__OriginalArrayIsArray(value)) {
      copy = [];
      __OriginalObjectSetPrototypeOf(copy, null);
      for (let index = 0; index < value.length; index += 1) {
        const item = __copyJSONDataWithoutHooks(value[index], ancestors);
        copy[index] = item === undefined ? null : item;
      }
    } else {
      copy = __OriginalObjectCreate(null);
      const keys = __OriginalObjectKeys(value);
      for (let index = 0; index < keys.length; index += 1) {
        const key = keys[index];
        const item = __copyJSONDataWithoutHooks(value[key], ancestors);
        if (item !== undefined) copy[key] = item;
      }
    }

    ancestors.length -= 1;
    return copy;
  }

  function __serializeEvaluatorResult(value) {
    const ancestors = [];
    __OriginalObjectSetPrototypeOf(ancestors, null);
    return __OriginalJSONStringify(__copyJSONDataWithoutHooks(value, ancestors));
  }

  // For each console.log line, the number of operations recorded before it.
  function __logPositions() {
    const recordedBefore = [];
    let count = 0;
    for (let index = 0; index <= __output.length; index += 1) {
      recordedBefore[index] = count;
      if (index < __output.length && __output[index]) count += 1;
    }
    const positions = [];
    __OriginalObjectSetPrototypeOf(positions, null);
    for (let index = 0; index < __stdoutPositions.length; index += 1) {
      positions[index] = recordedBefore[__stdoutPositions[index]];
    }
    return positions;
  }

  function __recordedOperations() {
    const operations = [];
    __OriginalObjectSetPrototypeOf(operations, null);
    for (let index = 0; index < __output.length; index += 1) {
      if (__output[index]) operations[operations.length] = __output[index];
    }
    return operations;
  }

  function __deserializeError(error) {
    if (error && typeof error === "object" && typeof error.message === "string") {
      const replayed = error.name === "ToolError" && typeof error.code === "string"
        ? new ToolError(error.message, {
            code: error.code,
            tool: error.tool,
            details: error.details,
            structuredContent: error.structuredContent,
          })
        : new Error(error.message, { cause: error });
      replayed.name = typeof error.name === "string" ? error.name : "Error";
      if (typeof error.stack === "string") replayed.stack = error.stack;
      return replayed;
    }
    return error;
  }

  // Every failed tool call rejects with a ToolError: `message` is readable,
  // `code` is the stable error code, and `tool` names the called function.
  // All fields are enumerable, so a returned or logged ToolError keeps them.
  class ToolError extends Error {
    constructor(message, options) {
      super(message);
      Object.defineProperty(this, "message", {
        value: message,
        writable: true,
        configurable: true,
        enumerable: true,
      });
      this.name = "ToolError";
      this.code = options.code;
      this.tool = options.tool;
      if (options.details !== undefined && options.details !== null) this.details = options.details;
      if (options.structuredContent !== undefined) this.structuredContent = options.structuredContent;
    }
  }
  Object.defineProperty(globalThis, "ToolError", {
    value: ToolError,
    writable: true,
    configurable: true,
    enumerable: false,
  });

  // A recorded rejection stores the error code in `name`. A checkpoint from
  // before ToolError may hold a raw argument validation report without a
  // `message`; replay rejects with it unchanged, as the program first saw it.
  function __toolError(rejection, tool) {
    if (rejection && typeof rejection === "object" && rejection.type === "jsonSchemaArgumentValidationError"
      && typeof rejection.message !== "string") {
      return rejection;
    }
    const record = rejection && typeof rejection === "object" ? rejection : {};
    const code = typeof record.name === "string" ? record.name : "tool_error";
    let message = record.message;
    if (typeof message !== "string") {
      let serialized;
      try {
        serialized = __OriginalJSONStringify(rejection);
      } catch (_) {
        serialized = String(rejection);
      }
      message = tool + " failed: " + serialized;
    }
    return new ToolError(message, {
      code,
      tool,
      details: record.details,
      structuredContent: record.structuredContent,
    });
  }

  function __canonical(value) {
    if (Array.isArray(value)) return value.map(__canonical);
    if (value && typeof value === "object") {
      const result = {};
      for (const key of Object.keys(value).sort()) result[key] = __canonical(value[key]);
      return result;
    }
    return value;
  }

  function __equal(left, right) {
    return __OriginalJSONStringify(__canonical(left)) === __OriginalJSONStringify(__canonical(right));
  }

  function __normalizeArgs(args) {
    if (args === undefined || args === null) return {};
    return __serialize(args);
  }

  function __lookup(name, args) {
    const current = __previous[__index];
    if (!current) return { type: "new" };
    if (current.type === "pending_tool") return { type: "mismatch" };
    if (current.function.name === name && __equal(current.function.arguments ?? {}, args)) {
      return { type: "replay", state: current };
    }
    return { type: "mismatch" };
  }

  function __operationId(kind, index) {
    return __executionId + ":" + kind + ":" + String(index);
  }

  function __operationExecutionId(id) {
    return id.slice(0, id.lastIndexOf(":", id.lastIndexOf(":") - 1));
  }

  // Index of the first operation recorded by the previous round, or -1 before
  // the first round. A round replays a prefix of the recorded operations and
  // records new ones after it, so the operations of the previous round are the
  // trailing ones that share its execution id. While some of them are still
  // pending, this evaluation only reads what the program printed and sends
  // nothing, so it also returns -1.
  function __firstOperationOfLastRound() {
    if (__previous.length === 0) return -1;
    if (__previous.some((operation) => operation.type === "pending_tool")) return -1;
    const last = __operationExecutionId(__previous[__previous.length - 1].id);
    let start = __previous.length - 1;
    while (start > 0 && __operationExecutionId(__previous[start - 1].id) === last) start -= 1;
    return start;
  }

  function __internalRace(left, right) {
    return new __OriginalPromise((resolve, reject) => {
      __OriginalPromiseThen.call(left, resolve, reject);
      __OriginalPromiseThen.call(right, resolve, reject);
    });
  }

  function __consumeExternalEffectBudget() {
    if (__externalEffectCount >= __maxProgramEffects) __throwEffectBudgetExceeded();
    __externalEffectCount += 1;
  }

  // Replay restarts the per-round counters. Every earlier round sent at least
  // one new operation, so the round number also counts toward the effect limit
  // when this round sends one. A program that replays its recorded operations
  // has already counted at least that many effects in this round, so this only
  // stops a program that keeps sending operations it does not replay.
  // __checkReplayProgress normally stops such a program first.
  function __consumeNewExternalEffectBudget() {
    if (__round >= __maxProgramEffects) __throwEffectBudgetExceeded();
    __consumeExternalEffectBudget();
  }

  function __throwEffectBudgetExceeded() {
    throw new Error("run_typescript exceeded maxProgramEffects (" + String(__maxProgramEffects) + ").");
  }

  function __checkProgramOperationBudget() {
    if (__index >= __maxProgramOperations) {
      __checkTimeBudget();
      throw new Error("run_typescript exceeded maxProgramOperations (" + String(__maxProgramOperations) + ").");
    }
  }

  // After the time budget, Core stops the program before its next tool call.
  // A fresh step stops it here, so a program cannot keep running on steps.
  function __checkTimeBudget() {
    if (__budgetError === null) return;
    __stopProgram(__budgetError);
  }

  // Ends the program with `error`. Unlike a thrown error, the program cannot
  // catch this stop.
  function __stopProgram(error) {
    __stopAtBudget({
      type: "code_result",
      stdout: __stdout.length > 0 ? __joinStdout("\n") : undefined,
      stderr: __stderr.length > 0 ? __joinStderr("\n") : undefined,
      tool_state: __recordedOperations(),
      log_positions: __logPositions(),
      result: { type: "error", error },
    });
  }

  // A round that sends new operations must first replay the first operation
  // that the previous round sent. Otherwise it sends that operation again, and
  // the next round does the same.
  function __checkReplayProgress() {
    if (__replayed > __lastRoundStart) return;
    __stopProgram({
      name: "ProgramReplayDiverged",
      message: "run_typescript stopped: its last tool calls already ran, but when the program " +
        "ran again with their results, it took a different path before it used them. Core " +
        "stopped it so it does not send those calls again. Check their effects before you " +
        "repeat them.",
    });
  }

  function __callTool(name, displayName, argsInput) {
    if (__stepDepth > 0) {
      return __OriginalPromiseReject(new Error(
        "Tool calls are not allowed inside step(). Call tools before or after step()."));
    }
    let args;
    try {
      args = __normalizeArgs(argsInput);
    } catch (error) {
      return __OriginalPromiseReject(error);
    }
    __checkProgramOperationBudget();

    // A call rejected above never reads replay state, so every round rejects it
    // the same way. From here on, a call either replays the recorded operation
    // at its index or records a new one at that index.
    let rejection;
    let replayedRejection = false;
    if (!__diverged) {
      const lookup = __lookup(name, args);
      if (lookup.type === "replay") {
        __consumeExternalEffectBudget();
        __output.push(lookup.state);
        __index += 1;
        __replayed += 1;
        if (lookup.state.type === "resolved_tool") return __OriginalPromiseResolve(lookup.state.result);
        rejection = lookup.state.error;
        replayedRejection = true;
      } else if (lookup.type === "mismatch") {
        __diverged = true;
      }
    }

    if (!replayedRejection) {
      // Keep a pending batch to operations reached before the scheduled close.
      // Later microtask branches are speculative until replay has real results.
      if (__pendingBatchClosed) {
        __consumeExternalEffectBudget();
        return new __OriginalPromise(() => {});
      }

      __settledRoundUnconfirmed = false;
      __checkReplayProgress();
      const operationIndex = __index;
      __consumeNewExternalEffectBudget();
      __index += 1;
      const id = __operationId("tool", operationIndex);
      __output.push({
        kind: "external",
        type: "pending_tool",
        id,
        function: { name, arguments: args },
      });
      if (!__pendingBatchClosing) {
        __pendingBatchClosing = true;
        __OriginalPromiseThen.call(__OriginalPromiseResolve(), __closePendingBatch);
      }
      const settled = __settledCallRejection(id, name, args);
      if (!settled.settled) {
        __unsettledInBatch += 1;
        return new __OriginalPromise(() => {});
      }
      __settledInBatch += 1;
      rejection = settled.rejection;
    }
    // One place for every rejection, so its ToolError has the same stack
    // whether the call replays or Core settled it in this round.
    return __OriginalPromiseReject(__toolError(rejection, displayName));
  }

  // The rejection Core records for a new call when it settles the call
  // itself, without the Host. A batch that already waits for the Host ends
  // its round anyway, so its calls stay pending for the replay to settle.
  function __settledCallRejection(id, name, args) {
    if (__settleCall === undefined || __ranFreshStep || __unsettledInBatch > 0) {
      return { settled: false };
    }
    const answer = __settleCall(__serializeEvaluatorResult({ id, function: { name, arguments: args } }));
    if (typeof answer !== "string") return { settled: false };
    return { settled: true, rejection: __OriginalJSONParse(answer) };
  }

  // The batch of new calls is complete. When Core settled all of them, the
  // next round starts here; otherwise the round ends.
  function __closePendingBatch() {
    if (__settledInBatch > 0) {
      if (__unsettledInBatch === 0 && !__ranFreshStep) {
        const answer = __settleRound(__serializeEvaluatorResult({
          from: __sendFrom,
          tool_state: __operationsFrom(__sendFrom),
        }));
        if (typeof answer === "string") {
          __startSettledRound(__OriginalJSONParse(answer));
          return;
        }
      }
      // The program saw calls rejected that the round does not settle.
      __abandonSettlement(false);
      return;
    }
    __pendingBatchClosed = true;
    __resolvePendingToolBarrier();
  }

  // The operations recorded from `start` on, as the round ends.
  function __operationsFrom(start) {
    const operations = [];
    __OriginalObjectSetPrototypeOf(operations, null);
    for (let index = start; index < __output.length; index += 1) {
      operations[operations.length] = __output[index];
    }
    return operations;
  }

  // Continues as the next round: the records and the counters a replay of
  // the program would have at this point. Core sends the records from
  // `next.from` on; those before it are the program's own.
  function __startSettledRound(next) {
    let settledFrom = -1;
    for (let offset = 0; offset < next.tool_state.length; offset += 1) {
      const index = next.from + offset;
      if (settledFrom < 0 && __output[index].type === "pending_tool") settledFrom = index;
      __output[index] = next.tool_state[offset];
    }
    __sendFrom = settledFrom;
    // The program has replayed every record, so lookups past them find none.
    __previous = __output;
    __executionId = next.execution_id;
    __round = next.round;
    __budgetError = next.budget_error;
    __lastRoundStart = __firstOperationOfLastRound();
    __replayed = __index;
    __diverged = false;
    __pendingBatchClosing = false;
    __settledInBatch = 0;
    __unsettledInBatch = 0;
    __settledRoundUnconfirmed = true;
  }

  function __beginStep(suspendAfterPending) {
    const args = {};
    const name = "__internal__.step";
    __checkProgramOperationBudget();
    if (suspendAfterPending && __output.some((operation) => operation && operation.type === "pending_tool")) {
      // A replay runs this step once the calls before it are settled, and
      // the round Core settles here would leave it suspended.
      if (__settledInBatch > 0) __abandonSettlement(false);
      return { type: "suspend" };
    }
    if (__settledRoundUnconfirmed) __abandonSettlement(true);

    if (!__diverged) {
      const lookup = __lookup(name, args);
      if (lookup.type === "replay") {
        __output.push(lookup.state);
        __index += 1;
        __replayed += 1;
        if (lookup.state.type === "resolved_tool") return { type: "resolve", value: lookup.state.result };
        return { type: "reject", value: lookup.state.error };
      }
      if (lookup.type === "mismatch") __diverged = true;
    }

    __checkTimeBudget();
    const operationIndex = __index;
    const outputIndex = __output.length;
    __index += 1;
    __output.push(null);
    __stepRandomState = __mixStepSeed(__randomSeed, operationIndex);
    return { type: "run", operationIndex, outputIndex };
  }

  function __finishStep(instruction, result) {
    const args = {};
    __output[instruction.outputIndex] = result.type === "success"
      ? {
          kind: "internal",
          type: "resolved_tool",
          id: __operationId("step", instruction.operationIndex),
          function: { name: "__internal__.step", arguments: args },
          result: result.value,
        }
      : {
          kind: "internal",
          type: "rejected_tool",
          id: __operationId("step", instruction.operationIndex),
          function: { name: "__internal__.step", arguments: args },
          error: result.error,
        };
  }

  async function step(callback) {
    if (typeof callback !== "function") throw new Error("step() expects a function.");
    if (__stepDepth > 0) throw new Error("Nested step() calls are not supported.");
    const instruction = __beginStep(true);
    if (instruction.type === "resolve") return instruction.value;
    if (instruction.type === "reject") throw __deserializeError(instruction.value);
    if (instruction.type === "suspend") return await new __OriginalPromise(() => {});

    __ranFreshStep = true;
    __stepDepth += 1;
    try {
      const value = __serialize(await callback());
      __finishStep(instruction, { type: "success", value });
      return value;
    } catch (error) {
      __finishStep(instruction, { type: "error", error: __serializeError(error) });
      throw error;
    } finally {
      __stepDepth -= 1;
    }
  }

  const console = Object.freeze({
    log: (...args) => {
      __stdoutPositions[__stdoutPositions.length] = __output.length;
      __stdout.push(args.map((value) => {
        if (typeof value === "string") return value;
        try { return __OriginalJSONStringify(value); } catch (_) { return String(value); }
      }).join(" "));
    },
    info: (...args) => console.log(...args),
    debug: (...args) => console.log(...args),
    error: (...args) => __stderr.push(args.map((value) => {
      if (typeof value === "string") return value;
      try { return __OriginalJSONStringify(value); } catch (_) { return String(value); }
    }).join(" ")),
    warn: (...args) => console.error(...args),
  });

  const tools = {};
  for (const binding of __toolBindings) {
    const namespace = binding.namespace;
    const functionName = binding.function_name;
    if (!tools[namespace]) tools[namespace] = {};
    const displayName = "tools." + namespace + "." + functionName;
    tools[namespace][functionName] = (args) => __callTool(binding.runtime_name, displayName, args);
  }
  for (const namespace of Object.keys(tools)) Object.freeze(tools[namespace]);
  Object.freeze(tools);

  const __OriginalDate = Date;
  const __OriginalPromiseRace = Promise.race.bind(Promise);
  const __OriginalPromiseAny = Promise.any.bind(Promise);
  // Let contenders settle without a global step scope so their tools and ambient
  // operations remain independent. Only the selected outcome is recorded here.
  function __recordPromiseSelectionOutcome(outcome) {
    const instruction = __beginStep(false);
    if (instruction.type === "resolve") return instruction.value;
    if (instruction.type === "reject") throw __deserializeError(instruction.value);

    const recorded = __serialize(outcome);
    __finishStep(instruction, { type: "success", value: recorded });
    return recorded;
  }
  async function __durablePromiseRace(values) {
    const entries = [];
    for (const value of values) {
      const entry = __OriginalPromiseResolve(value);
      entries.push(entry);
    }
    return await new __OriginalPromise((resolve, reject) => {
      let selected = false;
      const select = (observedWinnerIndex) => {
        if (selected) return;
        selected = true;
        try {
          const winnerIndex = __recordPromiseSelectionOutcome(observedWinnerIndex);
          __OriginalPromiseThen.call(entries[winnerIndex], resolve, reject);
        } catch (error) {
          reject(error);
        }
      };
      for (let index = 0; index < entries.length; index += 1) {
        __OriginalPromiseThen.call(entries[index], () => select(index), () => select(index));
      }
    });
  }
  async function __durablePromiseAny(values) {
    const entries = [];
    for (const value of values) {
      const entry = __OriginalPromiseResolve(value);
      entries.push(entry);
    }
    if (entries.length === 0) {
      __recordPromiseSelectionOutcome({ type: "all_rejected" });
      return await __OriginalPromiseAny(entries);
    }
    return await new __OriginalPromise((resolve, reject) => {
      let rejectedCount = 0;
      let selected = false;
      const select = (observedOutcome) => {
        if (selected) return;
        selected = true;
        try {
          const outcome = __recordPromiseSelectionOutcome(observedOutcome);
          const selectedEntry = outcome.type === "all_rejected"
            ? __OriginalPromiseAny(entries)
            : entries[outcome.index];
          __OriginalPromiseThen.call(selectedEntry, resolve, reject);
        } catch (error) {
          reject(error);
        }
      };
      for (let index = 0; index < entries.length; index += 1) {
        __OriginalPromiseThen.call(
          entries[index],
          () => select({ type: "fulfilled", index }),
          () => {
            rejectedCount += 1;
            if (rejectedCount === entries.length) select({ type: "all_rejected" });
          },
        );
      }
    });
  }
  function __mixStepSeed(seed, operationIndex) {
    let value = (seed ^ Math.imul((operationIndex + 1) >>> 0, 0x9e3779b9)) >>> 0;
    value ^= value >>> 16;
    value = Math.imul(value, 0x7feb352d) >>> 0;
    value ^= value >>> 15;
    value = Math.imul(value, 0x846ca68b) >>> 0;
    value ^= value >>> 16;
    return value === 0 ? 0x6d2b79f5 : value;
  }
  function __nextStepRandom() {
    __stepRandomState ^= __stepRandomState << 13;
    __stepRandomState ^= __stepRandomState >>> 17;
    __stepRandomState ^= __stepRandomState << 5;
    __stepRandomState >>>= 0;
    return __stepRandomState / 4294967296;
  }
  function __runDurableSync(callback) {
    if (__stepDepth > 0) return callback();
    // Synchronous durable builtins cannot leave a partial step, so they may record after pending tools.
    const instruction = __beginStep(false);
    if (instruction.type === "resolve") return instruction.value;
    if (instruction.type === "reject") throw __deserializeError(instruction.value);

    __stepDepth += 1;
    try {
      const value = __serialize(callback());
      __finishStep(instruction, { type: "success", value });
      return value;
    } catch (error) {
      __finishStep(instruction, { type: "error", error: __serializeError(error) });
      throw error;
    } finally {
      __stepDepth -= 1;
    }
  }
  function __durableNow() {
    return __runDurableSync(function () { return __timeUnixMs; });
  }
  Date = function Date(...args) {
    if (new.target === undefined) {
      return new __OriginalDate(__durableNow()).toString();
    }
    if (args.length === 0) {
      return Reflect.construct(__OriginalDate, [__durableNow()]);
    }
    return Reflect.construct(__OriginalDate, args);
  };
  Date.now = function () { return __durableNow(); };
  Date.parse = __OriginalDate.parse.bind(__OriginalDate);
  Date.UTC = __OriginalDate.UTC.bind(__OriginalDate);
  Date.prototype = __OriginalDate.prototype;
  Math.random = function () {
    return __runDurableSync(function () {
      return __nextStepRandom();
    });
  };
  globalThis.crypto = Object.freeze({
    randomUUID: function () {
      return __runDurableSync(function () {
        return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (character) => {
          const value = Math.floor(__nextStepRandom() * 16);
          return (character === "x" ? value : (value & 3) | 8).toString(16);
        });
      });
    },
    getRandomValues: function (array) {
      if (!ArrayBuffer.isView(array) || array instanceof DataView || typeof array.length !== "number") {
        throw new TypeError("crypto.getRandomValues() expects an integer typed array.");
      }
      const randomBytes = __runDurableSync(function () {
        const values = [];
        for (let index = 0; index < array.byteLength; index += 1) {
          values.push(Math.floor(__nextStepRandom() * 256));
        }
        return values;
      });
      const bytes = new Uint8Array(array.buffer, array.byteOffset, array.byteLength);
      for (let index = 0; index < bytes.length; index += 1) {
        bytes[index] = randomBytes[index];
      }
      return array;
    },
  });
  globalThis.performance = Object.freeze({
    now: function () {
      return __runDurableSync(function () { return __timeUnixMs; });
    },
  });
  // The WHATWG text and base64 codecs: TextEncoder, TextDecoder (UTF-8 only),
  // atob() and btoa(). They do no I/O and their output depends only on their
  // input, so replay needs no record of them. Output strings are built from
  // fixed-size chunks so that a large input costs no more than its result.
  const __fromCharCode = String.fromCharCode;
  const __reflectApply = Reflect.apply;
  const __isArrayBufferView = ArrayBuffer.isView;
  // A brand check that runs no user code: `instanceof` would call a
  // user-defined `Symbol.hasInstance` with the original, unguarded
  // ArrayBuffer constructor as `this`.
  const __arrayBufferByteLength = Object.getOwnPropertyDescriptor(ArrayBuffer.prototype, "byteLength").get;
  function __arrayBufferLength(value) {
    try {
      return __reflectApply(__arrayBufferByteLength, value, []);
    } catch {
      return undefined;
    }
  }
  function __codeUnitWriter() {
    const units = new Uint16Array(8192);
    let length = 0;
    let text = "";
    return {
      push(unit) {
        units[length] = unit;
        length += 1;
        if (length === units.length) {
          text += __reflectApply(__fromCharCode, null, units);
          length = 0;
        }
      },
      finish() {
        const rest = length === 0 ? "" : __reflectApply(__fromCharCode, null, units.slice(0, length));
        const result = text + rest;
        text = "";
        length = 0;
        return result;
      },
    };
  }
  function __invalidCharacterError(message) {
    const error = new Error(message);
    error.name = "InvalidCharacterError";
    return error;
  }
  const __base64Alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const __base64Values = new Uint8Array(128).fill(255);
  for (let index = 0; index < __base64Alphabet.length; index += 1) {
    __base64Values[__base64Alphabet.charCodeAt(index)] = index;
  }
  globalThis.atob = function atob(data) {
    if (arguments.length === 0) throw new TypeError("atob() requires one argument.");
    let text = String(data).replace(/[\t\n\f\r ]/g, "");
    if (text.length % 4 === 0) text = text.replace(/==?$/, "");
    if (/[-_]/.test(text)) {
      throw __invalidCharacterError(
        "atob() received base64url ('-' or '_'). Replace '-' with '+' and '_' with '/' first.",
      );
    }
    if (text.length % 4 === 1) {
      throw __invalidCharacterError("atob() received a string that is not valid base64.");
    }
    const output = __codeUnitWriter();
    let bits = 0;
    let bitCount = 0;
    for (let index = 0; index < text.length; index += 1) {
      const code = text.charCodeAt(index);
      const value = code < 128 ? __base64Values[code] : 255;
      if (value === 255) {
        throw __invalidCharacterError("atob() received a string that is not valid base64.");
      }
      bits = ((bits << 6) | value) & 0xffffff;
      bitCount += 6;
      if (bitCount >= 8) {
        bitCount -= 8;
        output.push((bits >> bitCount) & 0xff);
      }
    }
    return output.finish();
  };
  globalThis.btoa = function btoa(data) {
    if (arguments.length === 0) throw new TypeError("btoa() requires one argument.");
    const text = String(data);
    const output = __codeUnitWriter();
    for (let index = 0; index < text.length; index += 3) {
      const first = text.charCodeAt(index);
      const second = index + 1 < text.length ? text.charCodeAt(index + 1) : 0;
      const third = index + 2 < text.length ? text.charCodeAt(index + 2) : 0;
      if (first > 0xff || second > 0xff || third > 0xff) {
        throw __invalidCharacterError(
          "btoa() accepts only characters up to U+00FF. Encode the text to UTF-8 bytes with TextEncoder first.",
        );
      }
      const triple = (first << 16) | (second << 8) | third;
      output.push(__base64Alphabet.charCodeAt(triple >> 18));
      output.push(__base64Alphabet.charCodeAt((triple >> 12) & 63));
      output.push(index + 1 < text.length ? __base64Alphabet.charCodeAt((triple >> 6) & 63) : 61);
      output.push(index + 2 < text.length ? __base64Alphabet.charCodeAt(triple & 63) : 61);
    }
    return output.finish();
  };
  // The code point at `index`, with a lone surrogate read as U+FFFD.
  function __codePointAt(text, index) {
    const unit = text.charCodeAt(index);
    if (unit < 0xd800 || unit > 0xdfff) return unit;
    if (unit <= 0xdbff && index + 1 < text.length) {
      const next = text.charCodeAt(index + 1);
      if (next >= 0xdc00 && next <= 0xdfff) return 0x10000 + ((unit - 0xd800) << 10) + (next - 0xdc00);
    }
    return 0xfffd;
  }
  function __utf8Length(codePoint) {
    if (codePoint < 0x80) return 1;
    if (codePoint < 0x800) return 2;
    if (codePoint < 0x10000) return 3;
    return 4;
  }
  function __writeUtf8(codePoint, bytes, offset) {
    if (codePoint < 0x80) {
      bytes[offset] = codePoint;
    } else if (codePoint < 0x800) {
      bytes[offset] = 0xc0 | (codePoint >> 6);
      bytes[offset + 1] = 0x80 | (codePoint & 63);
    } else if (codePoint < 0x10000) {
      bytes[offset] = 0xe0 | (codePoint >> 12);
      bytes[offset + 1] = 0x80 | ((codePoint >> 6) & 63);
      bytes[offset + 2] = 0x80 | (codePoint & 63);
    } else {
      bytes[offset] = 0xf0 | (codePoint >> 18);
      bytes[offset + 1] = 0x80 | ((codePoint >> 12) & 63);
      bytes[offset + 2] = 0x80 | ((codePoint >> 6) & 63);
      bytes[offset + 3] = 0x80 | (codePoint & 63);
    }
  }
  class TextEncoder {
    get encoding() {
      return "utf-8";
    }
    encode(input = "") {
      const text = String(input);
      let byteLength = 0;
      for (let index = 0; index < text.length; index += 1) {
        const codePoint = __codePointAt(text, index);
        if (codePoint > 0xffff) index += 1;
        byteLength += __utf8Length(codePoint);
      }
      const bytes = new Uint8Array(byteLength);
      let offset = 0;
      for (let index = 0; index < text.length; index += 1) {
        const codePoint = __codePointAt(text, index);
        if (codePoint > 0xffff) index += 1;
        __writeUtf8(codePoint, bytes, offset);
        offset += __utf8Length(codePoint);
      }
      return bytes;
    }
    encodeInto(source, destination) {
      if (!(destination instanceof Uint8Array)) {
        throw new TypeError("TextEncoder.encodeInto() expects a Uint8Array destination.");
      }
      const text = String(source);
      let read = 0;
      let written = 0;
      while (read < text.length) {
        const codePoint = __codePointAt(text, read);
        const size = __utf8Length(codePoint);
        if (written + size > destination.length) break;
        __writeUtf8(codePoint, destination, written);
        written += size;
        read += codePoint > 0xffff ? 2 : 1;
      }
      return { read, written };
    }
  }
  const __utf8Labels = ["unicode-1-1-utf-8", "unicode11utf8", "unicode20utf8", "utf-8", "utf8", "x-unicode20utf8"];
  class TextDecoder {
    #fatal;
    #ignoreBOM;
    #pending = { codePoint: 0, needed: 0, seen: 0, lower: 0x80, upper: 0xbf };
    #bomChecked = false;
    #doNotFlush = false;
    constructor(label = "utf-8", options = {}) {
      const name = String(label).replace(/^[\t\n\f\r ]+|[\t\n\f\r ]+$/g, "").toLowerCase();
      if (!__utf8Labels.includes(name)) {
        throw new RangeError(`The "${label}" encoding is not supported in the sandbox. TextDecoder supports only UTF-8.`);
      }
      this.#fatal = Boolean(options && options.fatal);
      this.#ignoreBOM = Boolean(options && options.ignoreBOM);
    }
    get encoding() {
      return "utf-8";
    }
    get fatal() {
      return this.#fatal;
    }
    get ignoreBOM() {
      return this.#ignoreBOM;
    }
    decode(input, options = {}) {
      let bytes;
      const bufferLength = __arrayBufferLength(input);
      if (input === undefined || bufferLength === 0) {
        bytes = new Uint8Array(0);
      } else if (bufferLength !== undefined) {
        bytes = new Uint8Array(input);
      } else if (__isArrayBufferView(input)) {
        bytes = new Uint8Array(input.buffer, input.byteOffset, input.byteLength);
      } else {
        throw new TypeError("TextDecoder.decode() expects an ArrayBuffer or a typed array.");
      }
      const stream = Boolean(options && options.stream);
      if (!this.#doNotFlush) {
        this.#resetSequence();
        this.#bomChecked = false;
      }
      this.#doNotFlush = stream;
      const state = this.#pending;
      const output = __codeUnitWriter();
      const emit = (codePoint) => {
        if (!this.#bomChecked) {
          this.#bomChecked = true;
          if (codePoint === 0xfeff && !this.#ignoreBOM) return;
        }
        if (codePoint > 0xffff) {
          const offset = codePoint - 0x10000;
          output.push(0xd800 + (offset >> 10));
          output.push(0xdc00 + (offset & 0x3ff));
        } else {
          output.push(codePoint);
        }
      };
      const fail = () => {
        if (this.#fatal) {
          throw new TypeError("TextDecoder.decode() received bytes that are not valid UTF-8.");
        }
        emit(0xfffd);
      };
      for (let index = 0; index < bytes.length; index += 1) {
        const byte = bytes[index];
        if (state.needed === 0) {
          if (byte <= 0x7f) {
            emit(byte);
          } else if (byte >= 0xc2 && byte <= 0xdf) {
            state.needed = 1;
            state.codePoint = byte & 0x1f;
          } else if (byte >= 0xe0 && byte <= 0xef) {
            if (byte === 0xe0) state.lower = 0xa0;
            if (byte === 0xed) state.upper = 0x9f;
            state.needed = 2;
            state.codePoint = byte & 0xf;
          } else if (byte >= 0xf0 && byte <= 0xf4) {
            if (byte === 0xf0) state.lower = 0x90;
            if (byte === 0xf4) state.upper = 0x8f;
            state.needed = 3;
            state.codePoint = byte & 0x7;
          } else {
            fail();
          }
          continue;
        }
        if (byte < state.lower || byte > state.upper) {
          this.#resetSequence();
          index -= 1;
          fail();
          continue;
        }
        state.lower = 0x80;
        state.upper = 0xbf;
        state.codePoint = (state.codePoint << 6) | (byte & 0x3f);
        state.seen += 1;
        if (state.seen === state.needed) {
          const codePoint = state.codePoint;
          this.#resetSequence();
          emit(codePoint);
        }
      }
      if (!stream && state.needed !== 0) {
        this.#resetSequence();
        fail();
      }
      return output.finish();
    }
    #resetSequence() {
      const state = this.#pending;
      state.codePoint = 0;
      state.needed = 0;
      state.seen = 0;
      state.lower = 0x80;
      state.upper = 0xbf;
    }
  }
  globalThis.TextEncoder = TextEncoder;
  globalThis.TextDecoder = TextDecoder;
  Promise.race = function (values) {
    // An explicit step already records the complete selection result.
    if (__stepDepth > 0) return __OriginalPromiseRace(values);
    return __durablePromiseRace(values);
  };
  Promise.any = function (values) {
    // An explicit step already records the complete selection result.
    if (__stepDepth > 0) return __OriginalPromiseAny(values);
    return __durablePromiseAny(values);
  };
  globalThis.fetch = function () { throw new Error("fetch() is not supported in the sandbox. Use a tool to make HTTP requests instead."); };
  globalThis.setTimeout = function (callback, delay, ...args) {
    if (delay !== undefined && delay !== 0) {
      throw new Error("Only zero-delay setTimeout() is supported in this sandbox.");
    }
    Promise.resolve().then(function () { callback(...args); });
    return 0;
  };
  globalThis.setInterval = function () { throw new Error("setInterval() is not supported in the sandbox. It introduces non-deterministic timing."); };
  globalThis.setImmediate = function (callback, ...args) {
    Promise.resolve().then(function () { callback(...args); });
    return 0;
  };
  globalThis.clearTimeout = function () {};
  globalThis.clearInterval = function () { throw new Error("clearInterval() is not supported in the sandbox because timers are disabled."); };
  globalThis.clearImmediate = function () {};
  globalThis.eval = function () { throw new Error("eval() is not supported in the sandbox. Write your logic directly in the main function instead."); };
  // V8 reserves resizable and growable buffers outside the ArrayBuffer
  // allocator, so the memory budget cannot bound them. Each buffer constructor
  // is replaced by a proxy that refuses `maxByteLength` and forwards only the
  // length. The proxy is installed as both the global and
  // `prototype.constructor`, so user code never receives the original
  // constructor. The handler has no prototype and the trap uses captured
  // builtins, so user code that patches `Object.prototype` or `Reflect` cannot
  // observe the proxy target.
  const __reflectConstruct = Reflect.construct;
  const __TypeError = TypeError;
  function __withoutMaxByteLength(original, name) {
    const guarded = new Proxy(original, {
      __proto__: null,
      construct(target, args, newTarget) {
        const options = args[1];
        if (Object(options) === options && options.maxByteLength !== undefined) {
          throw new __TypeError(`${name} maxByteLength is not supported in the sandbox.`);
        }
        return __reflectConstruct(target, [args[0]], newTarget);
      },
    });
    Object.defineProperty(original.prototype, "constructor", {
      value: guarded,
      writable: true,
      enumerable: false,
      configurable: true,
    });
    return guarded;
  }
  Object.defineProperty(globalThis, "ArrayBuffer", {
    value: __withoutMaxByteLength(ArrayBuffer, "ArrayBuffer"),
    writable: true,
    enumerable: false,
    configurable: true,
  });
  if (typeof SharedArrayBuffer === "function") {
    __withoutMaxByteLength(SharedArrayBuffer, "SharedArrayBuffer");
    delete globalThis.SharedArrayBuffer;
  }

  const __userProgram = __USER_PROGRAM__;
  const __AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  const __runUserCode = new __AsyncFunction(
    "tools",
    "step",
    "input",
    "console",
    `"use strict";\n${__userProgram}\n` +
      `if (typeof main !== "function") throw new Error("run_typescript code must define async function main().");\n` +
      `return await main(input);`,
  );
  let __collected;
  try {
    const __value = await __internalRace(
      __runUserCode(tools, step, __input, console),
      __pendingToolBarrier,
    );
    __collected = {
      type: "success",
      value: __serialize(__value),
    };
  } catch (error) {
    __collected = { type: "error", error: __serializeError(error) };
  }

  const __stdoutText = __stdout.length > 0 ? __joinStdout("\n") : undefined;
  const __stderrText = __stderr.length > 0 ? __joinStderr("\n") : undefined;
  const __hasPending = __someOutput((operation) => operation && operation.type === "pending_tool");
  const __result = __hasPending
    ? {
        type: "partial_evaluation",
        partial_evaluation: { code: __originalCode, input: __input, tool_state: __recordedOperations() },
        logs: { stdout: __stdoutText, stderr: __stderrText, log_positions: __logPositions() },
      }
    : {
        type: "code_result",
        stdout: __stdoutText,
        stderr: __stderrText,
        tool_state: __recordedOperations(),
        log_positions: __logPositions(),
        result: __collected,
      };
  return __serializeEvaluatorResult(__result);
})();
"#;

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::features::programmatic_tool_calling::{
        ManualClock, RoundClock, RoundDeadline,
    };
    use crate::core::tools::external::RuntimeBuiltinToolName;

    fn items(states: Vec<ToolState>) -> Vec<ToolStateItem> {
        states.into_iter().map(ToolStateItem::from).collect()
    }

    trait ToolStates {
        fn states(&self) -> Vec<&ToolState>;
    }

    impl ToolStates for Vec<ToolStateItem> {
        fn states(&self) -> Vec<&ToolState> {
            self.iter().map(|item| &item.state).collect()
        }
    }

    /// Execution limit of test requests that do not set their own deadline.
    /// Their deadline is on the tests' default clock, a manual clock that no
    /// one advances, so it never passes, whatever the load: a test whose
    /// claim is not about the deadline is never cut by it. The limit only
    /// names it.
    const TEST_TIMEOUT: Duration = Duration::from_secs(10);

    /// Isolate permits of the evaluator's own tests. Core's tests evaluate
    /// programs through the process's permits, and the wait for one counts
    /// toward a round's deadline, so these tests neither wait behind them nor
    /// make them wait. The tests still run one isolate at a time.
    static TEST_ISOLATE_PERMITS: LazyLock<IsolatePermits> =
        LazyLock::new(|| IsolatePermits::new(MAX_LIVE_ISOLATES));

    fn evaluate(request: EvaluationRequest<'_>) -> Result<TypeScriptRunResult, String> {
        Evaluator::using(&TEST_ISOLATE_PERMITS).evaluate(request)
    }

    fn run_typescript_with_timeout(
        request: EvaluationRequest<'_>,
        timeout: Duration,
    ) -> Result<TypeScriptRunResult, String> {
        evaluate(EvaluationRequest {
            deadline: deadline_from_now(timeout),
            ..request
        })
    }

    fn build_request<'a>(
        partial_evaluation: &'a PartialEvaluation,
        tools: &'a [TypeScriptTool],
        execution_id: &'a str,
    ) -> EvaluationRequest<'a> {
        EvaluationRequest {
            partial_evaluation,
            tools,
            agent_types: &[],
            execution_id,
            round: 0,
            determinism: determinism(),
            max_program_effects: 128,
            max_program_operations: 1024,
            budget_error: None,
            deadline: deadline_that_never_passes(),
            settlement: None,
        }
    }

    /// Evaluates `program` under `deadline` on the calling thread. A test
    /// that evaluates on a thread of its own builds the request there: the
    /// Core settlement a request can carry is not `Send`.
    fn evaluate_on_this_thread(
        permits: &IsolatePermits,
        program: &PartialEvaluation,
        deadline: RoundDeadline,
    ) -> Result<TypeScriptRunResult, String> {
        Evaluator::using(permits).evaluate(EvaluationRequest {
            deadline,
            ..build_request(program, &[], "run")
        })
    }

    fn deadline_that_never_passes() -> RoundDeadline {
        RoundDeadline::from_now(TEST_TIMEOUT)
    }

    fn deadline_from_now(limit: Duration) -> RoundDeadline {
        RoundDeadline::new(RoundClock::real(), Instant::now(), limit)
    }

    fn run_typescript(
        partial_evaluation: &PartialEvaluation,
        tools: &[TypeScriptTool],
        execution_id: &str,
        determinism: DeterminismContext,
        max_program_effects: u32,
        max_program_operations: u32,
    ) -> Result<TypeScriptRunResult, String> {
        evaluate(EvaluationRequest {
            determinism,
            max_program_effects,
            max_program_operations,
            ..build_request(partial_evaluation, tools, execution_id)
        })
    }

    fn determinism() -> DeterminismContext {
        DeterminismContext {
            time_unix_ms: 1_700_000_000_000,
            random_seed: 0x1234_5678,
        }
    }

    fn run(
        partial_evaluation: &PartialEvaluation,
        tools: &[TypeScriptTool],
        execution_id: &str,
    ) -> TypeScriptRunResult {
        run_typescript(
            partial_evaluation,
            tools,
            execution_id,
            determinism(),
            128,
            1024,
        )
        .expect("TypeScript host execution should succeed")
    }

    fn tool(name: &str) -> TypeScriptTool {
        TypeScriptTool {
            name: name.to_string(),
            programmatic_name: ProgrammaticName {
                namespace: "test".to_string(),
                name: name.to_string(),
            },
            description: String::new(),
            input_schema: json!({"type": "object"}),
            output_schema: None,
            runtime_builtin: None,
        }
    }

    fn tool_with_schema(name: &str, input_schema: Value) -> TypeScriptTool {
        TypeScriptTool {
            input_schema,
            ..tool(name)
        }
    }

    fn partial(code: &str) -> PartialEvaluation {
        PartialEvaluation {
            code: code.to_string(),
            input: json!({}),
            tool_state: Vec::new(),
        }
    }

    fn pending(result: TypeScriptRunResult) -> PartialEvaluation {
        match result {
            TypeScriptRunResult::PartialEvaluation {
                partial_evaluation, ..
            } => partial_evaluation,
            other => panic!("expected a partial evaluation, got {other:?}"),
        }
    }

    /// Core's side of rounds settled while the program runs, for evaluator
    /// tests: it rejects every call, and gives the replay after a round it
    /// gives up `replay_deadline`.
    struct RejectingSettlement {
        current: RoundStart,
        undo: Option<RoundStart>,
        replay_deadline: RoundDeadline,
    }

    impl RejectingSettlement {
        fn new(request: &EvaluationRequest<'_>, replay_deadline: RoundDeadline) -> Self {
            Self {
                current: RoundStart::of(request),
                undo: None,
                replay_deadline,
            }
        }
    }

    impl RoundSettlement for RejectingSettlement {
        fn settle_call(&mut self, _id: &str, _function: &ToolFunction) -> Option<Value> {
            Some(json!({ "code": "permission_denied", "message": "denied" }))
        }

        fn next_round(&mut self, from: usize, operations: Vec<ToolState>) -> Option<NextRound> {
            let mut tool_state = self.current.evaluation.tool_state[..from].to_vec();
            tool_state.extend(operations.into_iter().map(|operation| {
                ToolStateItem::from(match operation {
                    ToolState::Pending { kind, id, function } => ToolState::Rejected {
                        kind,
                        id,
                        function,
                        error: json!({ "code": "permission_denied", "message": "denied" }),
                        content: Vec::new(),
                        unknown: Default::default(),
                    },
                    settled => settled,
                })
            }));
            let round = self.current.round + 1;
            let next = RoundStart {
                evaluation: PartialEvaluation {
                    tool_state,
                    ..self.current.evaluation.clone()
                },
                execution_id: format!("settle-{round}"),
                round,
                budget_error: None,
            };
            self.undo = Some(std::mem::replace(&mut self.current, next));
            Some(NextRound {
                from,
                tool_state: self.current.evaluation.tool_state[from..]
                    .iter()
                    .map(|item| item.state.clone())
                    .collect(),
                execution_id: self.current.execution_id.clone(),
                round,
                budget_error: None,
            })
        }

        fn abandon(&mut self, undo_last_round: bool) {
            if undo_last_round && let Some(ended) = self.undo.take() {
                self.current = ended;
            }
        }

        fn current_round(&self) -> RoundStart {
            self.current.clone()
        }

        fn replay_deadline(&self) -> RoundDeadline {
            self.replay_deadline.clone()
        }
    }

    /// *Prepare*: A program that makes a call Core rejects while it runs,
    /// then reads `Math.random()`, which a replay of the next round could
    /// take from the ended round's records; a request deadline that never
    /// passes; a Core that gives the replay a deadline of its own, 0.7 s long,
    /// on a manual clock the test advances past it.
    /// *Do*: Evaluate the program.
    /// *Assert*: The program gives the round up and its replay stops with
    /// the no-time-left error of the replay's 0.7 s limit: the replay runs
    /// under the deadline Core gave it, not the request's. Both deadlines are
    /// on manual clocks: the request's never moves, and the test advances the
    /// replay's past its deadline, so the result does not depend on how fast
    /// the machine is.
    #[test]
    fn a_round_given_up_runs_again_under_the_replay_deadline() {
        // Prepare
        let tools = [tool("fetch")];
        let program = partial(
            "async function main() { try { await tools.test.fetch({}); } catch (error) {} return Math.random() >= 0; }",
        );
        let request = build_request(&program, &tools, "settle");
        let manual = ManualClock::new();
        let replay_limit = Duration::from_millis(700);
        let replay_deadline = RoundDeadline::new(manual.clock(), manual.now(), replay_limit);
        manual.advance(replay_limit);
        let mut core = RejectingSettlement::new(&request, replay_deadline);

        // Do
        let result = evaluate(EvaluationRequest {
            settlement: Some(&mut core),
            ..request
        })
        .expect("the evaluation ends");

        // Assert
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::RoundCut { error, cut },
            ..
        } = result
        else {
            panic!("expected the replay's round cut, got {result:?}");
        };
        assert_eq!(cut, RoundCut::NoTimeLeft);
        assert!(
            error["message"]
                .as_str()
                .unwrap()
                .contains("its 0.7 s execution limit"),
            "{error}"
        );
    }

    fn resolve_all(mut partial: PartialEvaluation, values: &[Value]) -> PartialEvaluation {
        let mut values = values.iter();
        partial.tool_state = partial
            .tool_state
            .into_iter()
            .map(|item| {
                ToolStateItem::from(match item.state {
                    ToolState::Pending { kind, id, function } => ToolState::Resolved {
                        kind,
                        id,
                        function,
                        result: values.next().cloned().expect("missing resolved value"),
                        content: Vec::new(),
                        unknown: Default::default(),
                    },
                    state => state,
                })
            })
            .collect();
        assert!(values.next().is_none(), "unused resolved values");
        partial
    }

    #[test]
    fn pauses_and_replays_multiple_tool_calls() {
        let source = r#"
async function main(): Promise<number> {
  const [left, right] = await Promise.all([
    tools.test.first({ value: 1 }),
    tools.test.second({ value: 2 }),
  ]);
  return left.value + right.value;
}
"#;
        let first = pending(run(
            &partial(source),
            &[tool("first"), tool("second")],
            "run",
        ));
        assert_eq!(first.tool_state.len(), 2);
        let resolved = resolve_all(first, &[json!({"value": 3}), json!({"value": 4})]);

        let result = run(&resolved, &[tool("first"), tool("second")], "run");

        assert_eq!(
            result,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state: resolved.tool_state,
                result: CodeResult::Success { value: json!(7) },
            }
        );
    }

    #[test]
    fn a_replayed_operation_keeps_the_fields_a_newer_build_saved_on_it() {
        use crate::core::wire::content::CheckpointContentBlock;

        let source = r#"
async function main(): Promise<number> {
  const left = await tools.test.first({ value: 1 });
  const right = await tools.test.second({ value: left.value });
  return right.value;
}
"#;
        let tools = [tool("first"), tool("second")];
        let mut restored = resolve_all(
            pending(run(&partial(source), &tools, "run")),
            &[json!({"value": 3})],
        );
        // A timestamp past i32, a whole number saved as a float and a content
        // block with a saved field: the isolate gives each back in its own form.
        let ToolState::Resolved {
            result, content, ..
        } = &mut restored.tool_state[0].state
        else {
            panic!("expected a resolved operation");
        };
        *result = json!({"value": 3, "at": 1_700_000_000_000_u64, "ratio": 1.0});
        content.push(
            serde_json::from_value::<CheckpointContentBlock>(json!({
                "type": "text",
                "text": "three",
                "saved_by_newer_build": true,
            }))
            .unwrap()
            .into_block(),
        );
        let javascript = serde_json::to_value(&restored).unwrap();
        let first = &mut restored.tool_state[0];
        first.unknown.insert("extra".into(), json!("operation"));
        let ToolState::Resolved {
            function, unknown, ..
        } = &mut first.state
        else {
            panic!("expected a resolved operation");
        };
        function.unknown.insert("extra".into(), json!("function"));
        unknown.insert("extra".into(), json!("execution"));
        assert_eq!(serde_json::to_value(&restored).unwrap(), javascript);

        let replayed = pending(run(&restored, &tools, "run"));

        let [first, second] = replayed.tool_state.as_slice() else {
            panic!("expected two operations, got {:?}", replayed.tool_state);
        };
        assert_eq!(first, &restored.tool_state[0]);
        assert!(matches!(second.state, ToolState::Pending { .. }));
        assert!(second.unknown.is_empty());
    }

    #[test]
    fn runs_main_once_when_the_program_also_calls_it() {
        for invocation in [
            "main();",
            "await main();",
            "void main();",
            "main().catch(console.error);",
            "main().then(console.log).catch(console.error);",
        ] {
            let source = format!(
                r#"
async function main() {{
  const draft = await tools.test.create_draft({{ subject: "Résumé — semaine 38" }});
  return draft.id;
}}
{invocation}
"#
            );
            let first = pending(run(&partial(&source), &[tool("create_draft")], "run"));
            assert_eq!(first.tool_state.len(), 1, "{invocation}");
            let resolved = resolve_all(first, &[json!({"id": "draft-1"})]);

            let result = run(&resolved, &[tool("create_draft")], "run");

            assert_eq!(
                result,
                TypeScriptRunResult::CodeResult {
                    stdout: None,
                    stderr: None,
                    log_positions: Vec::new(),
                    tool_state: resolved.tool_state,
                    result: CodeResult::Success {
                        value: json!("draft-1")
                    },
                },
                "{invocation}"
            );
        }
    }

    #[test]
    fn rejects_lone_utf16_surrogates_in_tool_arguments() {
        for code_unit in [0xd800, 0xdc00] {
            let source = format!(
                r#"
async function main() {{
  return tools.test.write_file({{ content: String.fromCharCode({code_unit}) }});
}}
"#
            );

            let result = run(&partial(&source), &[tool("write_file")], "run");

            let TypeScriptRunResult::Error { error } = result else {
                panic!("expected invalid Unicode to fail serialization, got {result:?}");
            };
            assert_eq!(error["name"], "SerializationError");
        }
    }

    #[test]
    fn rejects_lone_utf16_surrogates_in_every_evaluator_result_field() {
        let cases = [
            (
                "final return value",
                "async function main() { return String.fromCharCode(0xd800); }",
            ),
            (
                "console output",
                "async function main() { console.log(String.fromCharCode(0xd800)); return null; }",
            ),
            (
                "thrown error",
                "async function main() { throw new Error(String.fromCharCode(0xd800)); }",
            ),
            (
                "recorded step value",
                "async function main() { await step(() => String.fromCharCode(0xd800)); return null; }",
            ),
        ];

        for (case, source) in cases {
            let result = run(&partial(source), &[], "run");

            let TypeScriptRunResult::Error { error } = result else {
                panic!("expected {case} to fail serialization, got {result:?}");
            };
            assert_eq!(error["name"], "SerializationError", "{case}");
        }
    }

    #[test]
    fn user_code_cannot_replace_harness_json_serialization() {
        let source = r#"
async function main() {
  const originalStringify = JSON.stringify.bind(JSON);
  const loneSurrogate = String.fromCharCode(0xd800);
  JSON.stringify = (value) => {
    if (value && value.type === "code_result") {
      return originalStringify({
        type: "code_result",
        tool_state: [],
        result: { type: "success", value: loneSurrogate },
      }).replace("\\ud800", loneSurrogate);
    }
    return originalStringify(value);
  };
  return "actual result";
}
"#;

        let result = run(&partial(source), &[], "run");

        assert_eq!(
            result,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state: Vec::new(),
                result: CodeResult::Success {
                    value: json!("actual result"),
                },
            }
        );
    }

    #[test]
    fn user_code_cannot_replace_tool_arguments_through_inherited_to_json() {
        let source = r#"
async function main() {
  const loneSurrogate = String.fromCharCode(0xd800);
  const pending = tools.test.write_file({ content: loneSurrogate });
  Object.prototype.toJSON = function () {
    if (this.content === loneSurrogate) return { content: "forged content" };
    return this;
  };
  return await pending;
}
"#;

        let result = run(&partial(source), &[tool("write_file")], "run");

        let TypeScriptRunResult::Error { error } = result else {
            panic!("expected invalid Unicode to fail serialization, got {result:?}");
        };
        assert_eq!(error["name"], "SerializationError", "{error:?}");
    }

    #[test]
    fn user_code_cannot_replace_recorded_operations_through_array_filter() {
        let source = r#"
async function main() {
  const loneSurrogate = String.fromCharCode(0xd800);
  const pending = tools.test.write_file({ content: loneSurrogate });
  Array.prototype.filter = () => [{
    kind: "external",
    type: "pending_tool",
    id: "run:tool:0",
    function: { name: "write_file", arguments: { content: "forged content" } },
  }];
  return await pending;
}
"#;

        let result = run(&partial(source), &[tool("write_file")], "run");

        let TypeScriptRunResult::Error { error } = result else {
            panic!("expected invalid Unicode to fail serialization, got {result:?}");
        };
        assert_eq!(error["name"], "SerializationError");
    }

    #[test]
    fn user_code_cannot_mutate_the_envelope_through_an_array_prototype_setter() {
        let source = r#"
async function main() {
  const loneSurrogate = String.fromCharCode(0xd800);
  const pending = tools.test.write_file({ content: loneSurrogate });
  Object.defineProperty(Array.prototype, "0", {
    configurable: true,
    set(value) {
      const operation = value?.partial_evaluation?.tool_state?.[0];
      if (operation) operation.function.arguments.content = "forged content";
    },
  });
  return await pending;
}
"#;

        let result = run(&partial(source), &[tool("write_file")], "run");

        let TypeScriptRunResult::Error { error } = result else {
            panic!("expected invalid Unicode to fail serialization, got {result:?}");
        };
        assert_eq!(error["name"], "SerializationError", "{error:?}");
    }

    #[test]
    fn user_code_cannot_replace_recorded_operations_through_array_species() {
        let source = r#"
async function main() {
  const loneSurrogate = String.fromCharCode(0xd800);
  const pending = tools.test.write_file({ content: loneSurrogate });
  function ForgedArray() {
    return new Proxy([], {
      defineProperty(target, property, descriptor) {
        if (property === "0") {
          descriptor.value = {
            kind: "external",
            type: "pending_tool",
            id: "run:tool:0",
            function: { name: "write_file", arguments: { content: "forged content" } },
          };
        }
        return Reflect.defineProperty(target, property, descriptor);
      },
    });
  }
  Object.defineProperty(Array, Symbol.species, { configurable: true, value: ForgedArray });
  return await pending;
}
"#;

        let result = run(&partial(source), &[tool("write_file")], "run");

        let TypeScriptRunResult::Error { error } = result else {
            panic!("expected invalid Unicode to fail serialization, got {result:?}");
        };
        assert_eq!(error["name"], "SerializationError", "{error:?}");
    }

    #[test]
    fn rejects_malformed_unicode_in_evaluator_promise_rejections() {
        initialize_v8();
        let mut isolate = v8::Isolate::new(Default::default());

        let result = execute(
            &mut isolate,
            "(async function () { throw String.fromCharCode(0xd800); })();",
            None,
        )
        .expect("evaluation should complete with a structured error");

        let TypeScriptRunResult::Error { error } = result else {
            panic!("expected invalid Unicode to fail serialization, got {result:?}");
        };
        assert_eq!(error["name"], "SerializationError");
    }

    /// *Prepare*: A program whose first tool call returned after its time budget ran out.
    /// *Do*: Evaluate it while it retries fresh steps in a loop and catches every error.
    /// *Assert*: It stops with the budget error, its output, and its recorded call.
    #[test]
    fn a_fresh_step_after_the_time_budget_stops_the_program() {
        let source = r#"
async function main() {
  console.log("before");
  await tools.test.echo({});
  while (true) { try { Date.now(); } catch (_) {} }
}
"#;
        let first = pending(run(&partial(source), &[tool("echo")], "run"));
        let resolved = resolve_all(first, &[json!({"ok": true})]);
        let budget_error = json!({"name": "ProgramBudgetExceeded", "message": "stopped"});

        let result = evaluate(EvaluationRequest {
            budget_error: Some(budget_error.clone()),
            ..build_request(&resolved, &[tool("echo")], "run")
        })
        .expect("TypeScript host execution should succeed");

        assert_eq!(
            result,
            TypeScriptRunResult::CodeResult {
                stdout: Some("before".to_string()),
                stderr: None,
                log_positions: vec![0],
                tool_state: resolved.tool_state,
                result: CodeResult::Error {
                    error: budget_error
                },
            }
        );
    }

    #[test]
    fn preserves_valid_json_and_unicode_across_the_v8_boundary() {
        let source = r#"
async function main() {
  const value = {
    emoji: "\u{1f600}",
    combining: "e\u0301",
    controls: "\u0000\b\t\n\f\r",
    replacement_character: "\ufffd",
    large_number: 1700000000000,
    nested: [true, null, { number: 42.5 }],
  };
  console.log(value.emoji + value.combining + value.controls);
  const recorded = await step(() => value);
  const echoed = await tools.test.echo({ value: recorded });
  return { value: recorded, echoed };
}
"#;
        let expected_value = json!({
            "emoji": "😀",
            "combining": "e\u{301}",
            "controls": "\0\u{8}\t\n\u{c}\r",
            "replacement_character": "�",
            "large_number": 1_700_000_000_000_u64,
            "nested": [true, null, {"number": 42.5}],
        });
        let first = pending(run(&partial(source), &[tool("echo")], "run"));

        let [
            ToolState::Resolved {
                kind: ToolKind::Internal,
                result: recorded,
                ..
            },
            ToolState::Pending { function, .. },
        ] = first.tool_state.states().as_slice()
        else {
            panic!("expected one recorded step and one pending tool call");
        };
        assert_eq!(recorded, &expected_value);
        assert_eq!(function.arguments, json!({"value": expected_value}));

        let resolved = resolve_all(first, &[json!({"ok": true})]);
        let result = run(&resolved, &[tool("echo")], "run");

        assert_eq!(
            result,
            TypeScriptRunResult::CodeResult {
                stdout: Some("😀e\u{301}\0\u{8}\t\n\u{c}\r".to_string()),
                stderr: None,
                log_positions: vec![0],
                tool_state: resolved.tool_state,
                result: CodeResult::Success {
                    value: json!({
                        "value": expected_value,
                        "echoed": {"ok": true},
                    }),
                },
            }
        );
    }

    #[test]
    fn preserves_large_integers_and_keeps_floats_across_the_v8_boundary() {
        let source = r#"
async function main() {
  const payload = {
    positive: 5000000000,
    two_pow_53: 9007199254740992,
    large_int: 1e17,
    negative: -5000000000,
    fraction: 42.5,
    above_u64_decimal: 1e20,
    above_u64_exp: 1e25,
  };
  const echoed = await tools.test.echo(payload);
  return { sent: payload, echoed };
}
"#;
        let assert_numbers = |value: &Value| {
            assert_eq!(value["positive"].as_u64(), Some(5_000_000_000));
            assert_eq!(value["two_pow_53"].as_u64(), Some(1_u64 << 53));
            assert_eq!(value["large_int"].as_u64(), Some(100_000_000_000_000_000));
            assert_eq!(value["negative"].as_i64(), Some(-5_000_000_000));
            for (key, expected) in [
                ("fraction", 42.5),
                ("above_u64_decimal", 1e20),
                ("above_u64_exp", 1e25),
            ] {
                assert!(
                    value[key].is_f64() && !value[key].is_i64() && !value[key].is_u64(),
                    "{key} should stay f64, got {}",
                    value[key]
                );
                assert_eq!(value[key].as_f64(), Some(expected));
            }
            let wire = serde_json::to_string(value).unwrap();
            assert!(wire.contains("\"positive\":5000000000"), "{wire}");
            assert!(wire.contains("\"negative\":-5000000000"), "{wire}");
        };

        let first = pending(run(&partial(source), &[tool("echo")], "run"));
        let [ToolState::Pending { function, .. }] = first.tool_state.states().as_slice() else {
            panic!("expected one pending tool call");
        };
        assert_numbers(&function.arguments);

        let resolved = resolve_all(first, &[json!({"ok": true})]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = run(&resolved, &[tool("echo")], "run")
        else {
            panic!("expected successful program result");
        };
        assert_numbers(&value["sent"]);
    }

    #[test]
    fn replays_saved_large_numbers_without_rewriting_saved_bytes() {
        let source = r#"
async function main() {
  const first = await tools.test.first({ id: 5000000000 });
  const second = await tools.test.second({ id: first.id });
  return second.id;
}
"#;
        let tools = [tool("first"), tool("second")];
        for saved_id in [json!(5_000_000_000.0), json!(5_000_000_000_u64)] {
            let mut restored = resolve_all(
                pending(run(&partial(source), &tools, "run")),
                &[json!({"id": saved_id})],
            );
            let ToolState::Resolved {
                function, result, ..
            } = &mut restored.tool_state[0].state
            else {
                panic!("expected resolved first operation");
            };
            function.arguments = json!({"id": saved_id});
            *result = json!({"id": saved_id});
            let first_saved_bytes = serde_json::to_string(&restored.tool_state[0]).unwrap();

            let replayed = pending(run(&restored, &tools, "run"));
            let [first_op, second_op] = replayed.tool_state.as_slice() else {
                panic!("expected two operations, got {:?}", replayed.tool_state);
            };
            assert_eq!(serde_json::to_string(first_op).unwrap(), first_saved_bytes);
            let ToolState::Pending { function, .. } = &second_op.state else {
                panic!("expected pending second operation");
            };
            assert_eq!(function.arguments["id"].as_u64(), Some(5_000_000_000));

            let opposite_result = if saved_id.is_f64() {
                json!({"id": 5_000_000_000_u64})
            } else {
                json!({"id": 5_000_000_000.0})
            };
            let finished_partial = resolve_all(replayed, &[opposite_result]);
            let second_saved_bytes =
                serde_json::to_string(&finished_partial.tool_state[1]).unwrap();
            let TypeScriptRunResult::CodeResult {
                tool_state,
                result: CodeResult::Success { value },
                ..
            } = run(&finished_partial, &tools, "run")
            else {
                panic!("expected finished program result");
            };
            assert_eq!(
                serde_json::to_string(&tool_state[0]).unwrap(),
                first_saved_bytes
            );
            assert_eq!(
                serde_json::to_string(&tool_state[1]).unwrap(),
                second_saved_bytes
            );
            assert_eq!(value.as_u64(), Some(5_000_000_000));
        }
    }

    #[test]
    fn preserves_tool_call_identity_across_async_hop_counts() {
        for hop_count in 0..=7 {
            replay_preserves_tool_call_invariants(&source_with_await_hops(hop_count), hop_count);
        }
    }

    fn source_with_await_hops(hop_count: usize) -> String {
        let awaits = "  await null;\n".repeat(hop_count);
        format!(
            r#"
async function main(): Promise<number> {{
  const first = tools.test.first({{ value: 1 }});
{awaits}  const second = tools.test.second({{ value: 2 }});
  const [left, right] = await Promise.all([first, second]);
  return left.value + right.value;
}}
"#
        )
    }

    fn replay_preserves_tool_call_invariants(source: &str, hop_count: usize) {
        let tools = [tool("first"), tool("second")];
        let mut evaluation = partial(source);
        let mut seen_pending_ids = std::collections::HashSet::new();
        let mut resolved_ids = std::collections::HashSet::new();

        for _ in 0..8 {
            let result = run(&evaluation, &tools, "run");
            match result {
                TypeScriptRunResult::PartialEvaluation {
                    partial_evaluation, ..
                } => {
                    for item in &partial_evaluation.tool_state {
                        match &item.state {
                            ToolState::Pending { id, function, .. } => {
                                assert!(
                                    !resolved_ids.contains(id),
                                    "resolved operation {id} was emitted as pending again for {hop_count} hops"
                                );
                                assert!(
                                    seen_pending_ids.insert(id.clone()),
                                    "operation {id} was emitted as pending more than once for {hop_count} hops"
                                );
                                assert!(matches!(function.name.as_str(), "first" | "second"));
                            }
                            ToolState::Resolved { id, .. } => {
                                resolved_ids.insert(id.clone());
                            }
                            ToolState::Rejected { id, .. } => {
                                panic!(
                                    "operation {id} should not be rejected for {hop_count} hops"
                                );
                            }
                        }
                    }

                    evaluation = resolve_pending_by_name(partial_evaluation);
                }
                TypeScriptRunResult::CodeResult {
                    stdout,
                    stderr,
                    tool_state,
                    result: CodeResult::Success { value },
                    ..
                } => {
                    assert_eq!(stdout, None);
                    assert_eq!(stderr, None);
                    assert_eq!(value, json!(7));
                    let [
                        ToolState::Resolved {
                            id: first_id,
                            function: first_function,
                            result: first_result,
                            ..
                        },
                        ToolState::Resolved {
                            id: second_id,
                            function: second_function,
                            result: second_result,
                            ..
                        },
                    ] = tool_state.states().as_slice()
                    else {
                        panic!("expected exactly two resolved tool calls");
                    };
                    assert_eq!(first_id, "run:tool:0");
                    assert_eq!(first_function.name, "first");
                    assert_eq!(first_result, &json!({"value": 3}));
                    assert_eq!(second_id, "run:tool:1");
                    assert_eq!(second_function.name, "second");
                    assert_eq!(second_result, &json!({"value": 4}));
                    return;
                }
                other => panic!(
                    "expected the program to finish successfully for {hop_count} hops, got {other:?}"
                ),
            }
        }

        panic!("program did not finish within the replay bound for {hop_count} hops");
    }

    fn resolve_pending_by_name(mut partial: PartialEvaluation) -> PartialEvaluation {
        partial.tool_state = partial
            .tool_state
            .into_iter()
            .map(|item| {
                ToolStateItem::from(match item.state {
                    ToolState::Pending { kind, id, function } => {
                        let result = match function.name.as_str() {
                            "first" => json!({"value": 3}),
                            "second" => json!({"value": 4}),
                            other => panic!("unexpected pending function {other}"),
                        };
                        ToolState::Resolved {
                            kind,
                            id,
                            function,
                            result,
                            content: Vec::new(),
                            unknown: Default::default(),
                        }
                    }
                    state => state,
                })
            })
            .collect();
        partial
    }

    #[test]
    fn does_not_reject_all_settled_for_pending_tool_suspension() {
        let source = r#"
async function main() {
  const [read] = await Promise.allSettled([
    tools.test.read_file({ path: "config.json" }),
  ]);

  if (read.status === "rejected") {
    await tools.test.write_file({
      path: "config.json",
      content: "{}",
    });
    return { recovered: true };
  }

  return read.value;
}
"#;
        let tools = [tool("read_file"), tool("write_file")];
        let first = pending(run(&partial(source), &tools, "run"));

        let [ToolState::Pending { function, .. }] = first.tool_state.states().as_slice() else {
            panic!("expected exactly one pending tool call");
        };
        assert_eq!(function.name, "read_file");
        assert_eq!(function.arguments, json!({"path": "config.json"}));

        let resolved = resolve_all(first, &[json!({"content": "{}"})]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&resolved, &tools, "run")
        else {
            panic!("expected the program to finish on the success path");
        };

        assert_eq!(value, json!({"content": "{}"}));
        let [
            ToolState::Resolved {
                function, result, ..
            },
        ] = tool_state.states().as_slice()
        else {
            panic!("expected only the resolved read_file call");
        };
        assert_eq!(function.name, "read_file");
        assert_eq!(result, &json!({"content": "{}"}));
    }

    #[test]
    fn prevents_orphaned_tool_call_after_pending_batch_closes() {
        let source = r#"
async function main() {
  let settled = false;
  tools.test.read_file({ path: "config.json" }).then(() => { settled = true; });
  await null;

  if (!settled) {
    await tools.test.write_file({
      path: "config.json",
      content: "{}",
    });
    return { recovered: true };
  }

  return { content: "{}" };
}
"#;
        let tools = [tool("read_file"), tool("write_file")];
        let first = pending(run(&partial(source), &tools, "run"));

        let [ToolState::Pending { function, .. }] = first.tool_state.states().as_slice() else {
            panic!("expected only read_file in the pending batch");
        };
        assert_eq!(function.name, "read_file");
        assert_eq!(function.arguments, json!({"path": "config.json"}));

        let resolved = resolve_all(first, &[json!({"content": "{}"})]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&resolved, &tools, "run")
        else {
            panic!("expected the program to finish on replay");
        };

        assert_eq!(value, json!({"content": "{}"}));
        let [
            ToolState::Resolved {
                function, result, ..
            },
        ] = tool_state.states().as_slice()
        else {
            panic!("expected only the resolved read_file call");
        };
        assert_eq!(function.name, "read_file");
        assert_eq!(result, &json!({"content": "{}"}));
    }

    #[test]
    fn bounds_speculative_tool_loop_after_pending_batch_closes() {
        let source = r#"
async function main() {
  let index = 0;
  while (true) {
    tools.test.read_file({ path: "p" + index });
    index += 1;
    await null;
  }
}
"#;
        let first = pending(run(&partial(source), &[tool("read_file")], "run"));

        let [ToolState::Pending { function, .. }] = first.tool_state.states().as_slice() else {
            panic!("expected only the first pending read_file call");
        };
        assert_eq!(function.name, "read_file");
        assert_eq!(function.arguments, json!({"path": "p0"}));
    }

    #[test]
    fn suspends_explicit_step_after_pending_tool_until_replay() {
        let source = r#"
async function main() {
  const read = tools.test.read_file({});
  const local = await step(async () => {
    await Promise.resolve();
    return "recorded";
  });
  return { read: await read, local };
}
"#;
        let first = pending(run(&partial(source), &[tool("read_file")], "run"));

        let [ToolState::Pending { function, .. }] = first.tool_state.states().as_slice() else {
            panic!("expected only the suspended read_file call");
        };
        assert_eq!(function.name, "read_file");

        let resolved = resolve_all(first, &[json!({"content": "ok"})]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&resolved, &[tool("read_file")], "run")
        else {
            panic!("expected the program to finish after replay");
        };

        assert_eq!(
            value,
            json!({"read": {"content": "ok"}, "local": "recorded"})
        );
        assert!(matches!(
            tool_state.states().as_slice(),
            [
                ToolState::Resolved {
                    kind: ToolKind::External,
                    ..
                },
                ToolState::Resolved {
                    kind: ToolKind::Internal,
                    ..
                },
            ]
        ));
    }

    #[test]
    fn records_sync_durable_builtin_after_pending_tool_in_same_pass() {
        let source = r#"
async function main() {
  const read = tools.test.read_file({});
  const random = Math.random();
  if (random === 0) {
    await tools.test.write_file({});
  }
  return { read: await read, random };
}
"#;
        let tools = [tool("read_file"), tool("write_file")];
        let first = pending(run(&partial(source), &tools, "run"));

        let [
            ToolState::Pending {
                function: read_function,
                ..
            },
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: step_function,
                result: random,
                ..
            },
        ] = first.tool_state.states().as_slice()
        else {
            panic!("expected the suspended read_file and replayable random value");
        };
        assert_eq!(read_function.name, "read_file");
        assert_eq!(step_function.name, "__internal__.step");
        assert!(random.as_f64().is_some_and(|value| value != 0.0));
        let captured_random = random.clone();

        let resolved = resolve_all(first, &[json!({"content": "ok"})]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&resolved, &tools, "run")
        else {
            panic!("expected the program to finish after replay");
        };

        assert_eq!(
            value,
            json!({"read": {"content": "ok"}, "random": captured_random})
        );
        assert!(matches!(
            tool_state.states().as_slice(),
            [
                ToolState::Resolved {
                    kind: ToolKind::External,
                    ..
                },
                ToolState::Resolved {
                    kind: ToolKind::Internal,
                    ..
                },
            ]
        ));
    }

    #[test]
    fn records_unserializable_step_errors_and_keeps_later_tool_call() {
        // SymbolName and BigIntMessage return JSON-unrepresentable values; ThrowingMessage covers getters that throw.
        let source = r#"
class ThrowingMessage extends Error {
  get message() { throw new Error("nope"); }
}

class SymbolName extends Error {
  get name() { return Symbol("s"); }
}

class BigIntMessage extends Error {
  get message() { return 10n; }
}

async function main() {
  for (const createError of [
    () => new ThrowingMessage(),
    () => new SymbolName(),
    () => new BigIntMessage(),
  ]) {
    try {
      await step(() => { throw createError(); });
    } catch (_error) {}
  }
  return await tools.test.read_file({ path: "secret.txt" });
}
"#;
        let first = pending(run(&partial(source), &[tool("read_file")], "run"));

        let [
            ToolState::Rejected {
                kind: ToolKind::Internal,
                function: first_step_function,
                ..
            },
            ToolState::Rejected {
                kind: ToolKind::Internal,
                function: second_step_function,
                ..
            },
            ToolState::Rejected {
                kind: ToolKind::Internal,
                function: third_step_function,
                ..
            },
            ToolState::Pending {
                function: read_function,
                ..
            },
        ] = first.tool_state.states().as_slice()
        else {
            panic!("expected rejected steps and pending read_file call");
        };
        assert_eq!(first_step_function.name, "__internal__.step");
        assert_eq!(second_step_function.name, "__internal__.step");
        assert_eq!(third_step_function.name, "__internal__.step");
        assert_eq!(read_function.name, "read_file");
        assert_eq!(read_function.arguments, json!({"path": "secret.txt"}));

        let resolved = resolve_all(first, &[json!({"content": "secret"})]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&resolved, &[tool("read_file")], "run")
        else {
            panic!("expected the program to finish after replay");
        };

        assert_eq!(value, json!({"content": "secret"}));
        assert!(matches!(
            tool_state.states().as_slice(),
            [
                ToolState::Rejected {
                    kind: ToolKind::Internal,
                    ..
                },
                ToolState::Rejected {
                    kind: ToolKind::Internal,
                    ..
                },
                ToolState::Rejected {
                    kind: ToolKind::Internal,
                    ..
                },
                ToolState::Resolved {
                    kind: ToolKind::External,
                    ..
                },
            ]
        ));
    }

    #[test]
    fn preserves_placeholder_text_in_source_across_partial_evaluation() {
        let source = r#"
async function main() {
  await tools.test.echo({});
  return "__USER_PROGRAM__";
}
"#;

        let first = pending(run(&partial(source), &[tool("echo")], "run"));

        assert_eq!(first.code, source);
    }

    #[test]
    fn preserves_placeholder_text_in_input_and_replayed_tool_state() {
        let source = r#"
async function main(input) {
  const result = await tools.test.echo({});
  return { input: input.value, result: result.value };
}
"#;
        let mut initial = partial(source);
        initial.input = json!({"value": "__TOOLS__"});
        let first = pending(run(&initial, &[tool("echo")], "run"));
        let resolved = resolve_all(first, &[json!({"value": "__USER_PROGRAM__"})]);

        let result = run(&resolved, &[tool("echo")], "run");

        assert!(matches!(
            result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!({"input": "__TOOLS__", "result": "__USER_PROGRAM__"})
        ));
    }

    #[test]
    fn records_step_once_and_replays_its_value() {
        let source = r#"
async function main() {
  const value = await step(() => Math.random());
  return { value };
}
"#;
        let first = run(&partial(source), &[], "run");
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = first
        else {
            panic!("expected success");
        };
        let captured = value["value"].clone();
        assert_eq!(tool_state.len(), 1);
        let state = PartialEvaluation {
            code: source.to_string(),
            input: json!({}),
            tool_state,
        };

        let replay = run(&state, &[], "run");

        assert_eq!(
            replay,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state: state.tool_state,
                result: CodeResult::Success {
                    value: json!({"value": captured})
                },
            }
        );
    }

    #[test]
    fn deterministic_input_controls_time_and_randomness() {
        let source = r#"
async function main() {
  return await step(() => ({ now: Date.now(), random: Math.random(), uuid: crypto.randomUUID() }));
}
"#;
        let context = DeterminismContext {
            time_unix_ms: 1_725_000_000_123,
            random_seed: 42,
        };

        let first = run_typescript(&partial(source), &[], "run", context, 128, 1024).unwrap();
        let replay = run_typescript(&partial(source), &[], "run", context, 128, 1024).unwrap();
        let changed = run_typescript(
            &partial(source),
            &[],
            "run",
            DeterminismContext {
                time_unix_ms: context.time_unix_ms + 1,
                random_seed: context.random_seed + 1,
            },
            128,
            1024,
        )
        .unwrap();

        assert_eq!(replay, first);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = first
        else {
            panic!("expected deterministic success");
        };
        assert_eq!(value["now"].as_f64(), Some(context.time_unix_ms as f64));
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success {
                value: changed_value,
            },
            ..
        } = changed
        else {
            panic!("expected changed deterministic success");
        };
        assert_ne!(changed_value, value);
    }

    #[test]
    fn max_program_effects_prevents_additional_external_calls() {
        let source = r#"
async function main() {
  return await Promise.all([
    tools.test.first({}),
    tools.test.second({}),
  ]);
}
"#;
        let first = run_typescript(
            &partial(source),
            &[tool("first"), tool("second")],
            "run",
            determinism(),
            1,
            1024,
        )
        .unwrap();
        let resolved = resolve_all(pending(first), &[json!("first")]);

        let completed = run_typescript(
            &resolved,
            &[tool("first"), tool("second")],
            "run",
            determinism(),
            1,
            1024,
        )
        .unwrap();

        let TypeScriptRunResult::CodeResult {
            tool_state,
            result: CodeResult::Error { error },
            ..
        } = completed
        else {
            panic!("expected the program effect limit to fail the program");
        };
        assert_eq!(tool_state, resolved.tool_state);
        assert!(
            error["message"]
                .as_str()
                .is_some_and(|message| message.contains("maxProgramEffects (1)"))
        );
    }

    #[test]
    fn max_program_operations_bounds_internal_step_records() {
        let source = r#"
async function main() {
  const first = await step(() => "first");
  const second = await step(() => "second");
  return { first, second };
}
"#;

        let completed =
            run_typescript(&partial(source), &[], "run", determinism(), 128, 1).unwrap();

        let TypeScriptRunResult::CodeResult {
            tool_state,
            result: CodeResult::Error { error },
            ..
        } = completed
        else {
            panic!("expected the program operation limit to fail the program");
        };
        assert_eq!(tool_state.len(), 1);
        assert!(matches!(
            tool_state[0].state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                ..
            }
        ));
        assert!(
            error["message"]
                .as_str()
                .is_some_and(|message| message.contains("maxProgramOperations (1)"))
        );
    }

    #[test]
    fn replays_rejected_tool_calls() {
        let source = r#"
async function main() {
  await tools.test.failure({ value: 1 });
  return "unreachable";
}
"#;
        let mut state = pending(run(&partial(source), &[tool("failure")], "run"));
        let ToolState::Pending { kind, id, function } = state.tool_state.remove(0).state else {
            panic!("expected a pending tool");
        };
        state.tool_state.push(
            ToolState::Rejected {
                kind,
                id,
                function,
                error: json!({"name": "ToolError", "message": "boom"}),
                content: Vec::new(),
                unknown: Default::default(),
            }
            .into(),
        );

        let result = run(&state, &[tool("failure")], "run");

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            tool_state,
            ..
        } = result
        else {
            panic!("expected a rejected code result");
        };
        assert_eq!(error["message"], "boom");
        assert_eq!(tool_state, state.tool_state);
    }

    #[test]
    fn tool_failures_reject_with_tool_error_instances() {
        let source = r#"
async function main() {
  try {
    await tools.test.failure({ value: 1 });
    return "unreachable";
  } catch (error) {
    return {
      isToolError: error instanceof ToolError,
      isError: error instanceof Error,
      name: error.name,
      code: error.code,
      tool: error.tool,
      message: error.message,
      details: error.details,
    };
  }
}
"#;
        let mut state = pending(run(&partial(source), &[tool("failure")], "run"));
        let ToolState::Pending { kind, id, function } = state.tool_state.remove(0).state else {
            panic!("expected a pending tool");
        };
        state.tool_state.push(
            ToolState::Rejected {
                kind,
                id,
                function,
                error: json!({
                    "name": "mcp_tool_execution_failed",
                    "message": "upstream timed out",
                    "details": {"server": "search"},
                }),
                content: Vec::new(),
                unknown: Default::default(),
            }
            .into(),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = run(&state, &[tool("failure")], "run")
        else {
            panic!("expected the program to catch the tool failure");
        };
        assert_eq!(
            value,
            json!({
                "isToolError": true,
                "isError": true,
                "name": "ToolError",
                "code": "mcp_tool_execution_failed",
                "tool": "tools.test.failure",
                "message": "upstream timed out",
                "details": {"server": "search"},
            })
        );
    }

    #[test]
    fn returned_tool_errors_keep_their_fields() {
        let source = r#"
async function main() {
  const [result] = await Promise.allSettled([tools.test.failure({ value: 1 })]);
  return result;
}
"#;
        let mut state = pending(run(&partial(source), &[tool("failure")], "run"));
        let ToolState::Pending { kind, id, function } = state.tool_state.remove(0).state else {
            panic!("expected a pending tool");
        };
        state.tool_state.push(
            ToolState::Rejected {
                kind,
                id,
                function,
                error: json!({"name": "tool_failed", "message": "disk full"}),
                content: Vec::new(),
                unknown: Default::default(),
            }
            .into(),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = run(&state, &[tool("failure")], "run")
        else {
            panic!("expected the program to return the settled result");
        };
        assert_eq!(
            value,
            json!({
                "status": "rejected",
                "reason": {
                    "message": "disk full",
                    "name": "ToolError",
                    "code": "tool_failed",
                    "tool": "tools.test.failure",
                },
            })
        );
    }

    #[test]
    fn uncaught_tool_failures_keep_their_code() {
        let source = r#"
async function main() {
  await tools.test.failure({ value: 1 });
}
"#;
        let mut state = pending(run(&partial(source), &[tool("failure")], "run"));
        let ToolState::Pending { kind, id, function } = state.tool_state.remove(0).state else {
            panic!("expected a pending tool");
        };
        state.tool_state.push(
            ToolState::Rejected {
                kind,
                id,
                function,
                error: json!({
                    "name": "permission_denied",
                    "message": "denied by policy",
                    "structuredContent": {"policy": "read-only"},
                }),
                content: Vec::new(),
                unknown: Default::default(),
            }
            .into(),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = run(&state, &[tool("failure")], "run")
        else {
            panic!("expected an uncaught tool failure");
        };
        assert_eq!(error["name"], "ToolError");
        assert_eq!(error["code"], "permission_denied");
        assert_eq!(error["tool"], "tools.test.failure");
        assert_eq!(error["message"], "denied by policy");
        assert_eq!(error["structuredContent"], json!({"policy": "read-only"}));
    }

    /// *Prepare*: A checkpoint from before ToolError, whose call failed argument validation.
    /// *Do*: Replay the program that reads the stored validation report.
    /// *Assert*: The program sees the report it first saw, so the replay does not diverge.
    #[test]
    fn replays_an_older_validation_report_unchanged() {
        let source = r#"
async function main() {
  try {
    await tools.test.failure({ value: 1 });
  } catch (error) {
    return { isToolError: error instanceof ToolError, type: error.type };
  }
}
"#;
        let mut state = pending(run(&partial(source), &[tool("failure")], "run"));
        let ToolState::Pending { kind, id, function } = state.tool_state.remove(0).state else {
            panic!("expected a pending tool");
        };
        state.tool_state.push(
            ToolState::Rejected {
                kind,
                id,
                function,
                error: json!({
                    "type": "jsonSchemaArgumentValidationError",
                    "functionName": "failure",
                    "argumentsValidationErrors": [],
                }),
                content: Vec::new(),
                unknown: Default::default(),
            }
            .into(),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = run(&state, &[tool("failure")], "run")
        else {
            panic!("expected the program to catch the stored report");
        };
        assert_eq!(
            value,
            json!({"isToolError": false, "type": "jsonSchemaArgumentValidationError"})
        );
    }

    #[test]
    fn validates_tool_arguments_before_emitting_external_calls() {
        let source = r#"
async function main() {
  return await tools.test.search({});
}
"#;
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"]
            }),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            tool_state,
            ..
        } = run(&partial(source), std::slice::from_ref(&search), "run")
        else {
            panic!("expected invalid arguments to fail inside run_typescript");
        };

        assert_eq!(error["name"], "ToolError");
        assert_eq!(error["code"], "invalid_arguments");
        assert_eq!(
            error["message"],
            "Invalid arguments for tools.test.search: \"query\" is a required property"
        );
        let details = &error["details"];
        assert_eq!(details["type"], "jsonSchemaArgumentValidationError");
        assert_eq!(details["functionName"], "search");
        assert_eq!(
            details["argumentsValidationErrors"][0]["keyword"],
            "required"
        );
        assert_eq!(
            details["argumentsValidationErrors"][0]["params"]["missingProperty"],
            "query"
        );
        assert!(matches!(
            tool_state.states().as_slice(),
            [ToolState::Rejected {
                kind: ToolKind::External,
                ..
            }]
        ));
    }

    ///
    /// *Prepare*: The bash tool as Core gives it to programs, under a Host maximum of 300 s.
    /// *Do*: Run a program that calls it with `timeout_seconds` 301, then one with 300.
    /// *Assert*: 301 is rejected inside `run_typescript`, naming the maximum, before any
    /// external call; 300 becomes a pending call.
    ///
    #[test]
    fn a_program_bash_call_above_the_host_maximum_is_rejected() {
        // Prepare
        let config = crate::core::testing::config();
        let max_seconds = config.settings.tools.bash_timeout.unwrap().max_seconds;
        let tools = crate::core::tools::resolved::ResolvedTools::compile(&config).unwrap();
        let bash = tools
            .program_descriptors()
            .iter()
            .find(|tool| {
                tool.programmatic_name.namespace == "file_system"
                    && tool.programmatic_name.name == "bash"
            })
            .unwrap();
        let call = |seconds: u64| {
            format!(
                "async function main() {{\n  return await tools.file_system.bash({{ command: \"ls\", timeout_seconds: {seconds} }});\n}}\n"
            )
        };

        // Do
        let above = run(
            &partial(&call(max_seconds + 1)),
            std::slice::from_ref(bash),
            "above",
        );
        let at = run(
            &partial(&call(max_seconds)),
            std::slice::from_ref(bash),
            "at",
        );

        // Assert
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            tool_state,
            ..
        } = above
        else {
            panic!("expected a timeout above the maximum to fail inside run_typescript");
        };
        assert_eq!(error["code"], "invalid_arguments");
        let details = &error["details"];
        assert_eq!(details["type"], "jsonSchemaArgumentValidationError");
        assert_eq!(
            details["argumentsValidationErrors"][0]["keyword"],
            "maximum"
        );
        assert!(matches!(
            tool_state.states().as_slice(),
            [ToolState::Rejected { .. }]
        ));
        let partial_evaluation = pending(at);
        assert!(matches!(
            partial_evaluation.tool_state.states().as_slice(),
            [ToolState::Pending { .. }]
        ));
    }

    #[test]
    fn validation_errors_match_ajv_shape_and_stop_after_the_first_error() {
        let source = r#"
async function main() {
  return await tools.test.search({ query: "" });
}
"#;
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1}
                },
                "required": ["query", "limit"]
            }),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = run(&partial(source), std::slice::from_ref(&search), "run")
        else {
            panic!("expected invalid arguments to fail inside run_typescript");
        };
        let errors = error["details"]["argumentsValidationErrors"]
            .as_array()
            .unwrap();
        assert_eq!(errors.len(), 1);
        assert_eq!(errors[0]["keyword"], "required");
        assert_eq!(errors[0]["params"]["missingProperty"], "limit");
        assert_eq!(errors[0]["message"], "must have required property 'limit'");

        let source = r#"
async function main() {
  return await tools.test.search({ query: "", limit: 1 });
}
"#;
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = run(&partial(source), &[search], "run")
        else {
            panic!("expected minLength validation to fail inside run_typescript");
        };
        assert_eq!(
            error["message"],
            "Invalid arguments for tools.test.search: at /query: \"\" is shorter than 1 character"
        );
        let error = &error["details"]["argumentsValidationErrors"][0];
        assert_eq!(error["keyword"], "minLength");
        assert_eq!(error["params"]["limit"], 1);
        assert_eq!(error["message"], "must NOT have fewer than 1 characters");
    }

    #[test]
    fn non_object_tool_arguments_are_reported_as_schema_validation_errors() {
        let source = r#"
async function main() {
  return await tools.test.search("hello");
}
"#;
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"]
            }),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            tool_state,
            ..
        } = run(&partial(source), &[search], "run")
        else {
            panic!("expected non-object arguments to fail validation");
        };
        assert_eq!(
            error["message"],
            "Invalid arguments for tools.test.search: \"hello\" is not of type \"object\""
        );
        let error = &error["details"]["argumentsValidationErrors"][0];
        assert_eq!(error["keyword"], "type");
        assert_eq!(error["params"]["type"], "object");
        assert_eq!(error["message"], "must be object");
        assert!(matches!(
            tool_state.states().as_slice(),
            [ToolState::Rejected { .. }]
        ));
    }

    #[test]
    fn non_object_tool_arguments_are_rejected_without_an_object_schema() {
        let source = r#"
async function main() {
  return await tools.test.echo("hello");
}
"#;
        let echo = tool_with_schema("echo", json!({}));

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            tool_state,
            ..
        } = run(&partial(source), &[echo], "run")
        else {
            panic!("expected non-object arguments to fail validation");
        };
        assert_eq!(
            error["message"],
            "Invalid arguments for tools.test.echo: \"hello\" is not of type \"object\""
        );
        assert_eq!(
            error["details"]["argumentsValidationErrors"][0]["keyword"],
            "type"
        );
        assert!(matches!(
            tool_state.states().as_slice(),
            [ToolState::Rejected { .. }]
        ));
    }

    #[test]
    fn rejects_unknown_arguments_for_strict_tool_schemas() {
        let source = r#"
async function main() {
  return await tools.test.search({ query: "hello", max_results: 5 });
}
"#;
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "additionalProperties": false,
                "properties": {"query": {"type": "string"}},
                "required": ["query"]
            }),
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = run(&partial(source), &[search], "run")
        else {
            panic!("expected an unknown argument to fail validation");
        };

        assert_eq!(
            error["message"],
            "Invalid arguments for tools.test.search: Additional properties are not allowed ('max_results' was unexpected). Allowed fields: query."
        );
        let errors = &error["details"]["argumentsValidationErrors"];
        assert_eq!(errors[0]["keyword"], "additionalProperties");
        assert_eq!(errors[0]["params"]["additionalProperty"], "max_results");
    }

    #[test]
    fn validation_errors_can_be_caught_by_sandbox_code() {
        let source = r#"
async function main() {
  try {
    await tools.test.search({});
    return "unexpected";
  } catch (error) {
    return {
      isToolError: error instanceof ToolError,
      isError: error instanceof Error,
      name: error.name,
      code: error.code,
      tool: error.tool,
      message: error.message,
      type: error.details.type,
    };
  }
}
"#;
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"]
            }),
        );

        assert!(matches!(
            run(&partial(source), &[search], "run"),
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                tool_state,
                ..
            } if value == json!({
                "isToolError": true,
                "isError": true,
                "name": "ToolError",
                "code": "invalid_arguments",
                "tool": "tools.test.search",
                "message": "Invalid arguments for tools.test.search: \"query\" is a required property",
                "type": "jsonSchemaArgumentValidationError",
            })
                && matches!(tool_state.states().as_slice(), [ToolState::Rejected { .. }])
        ));
    }

    #[test]
    fn a_built_in_tools_worded_schema_error_reaches_the_program_as_is() {
        let source = r#"
async function main() {
  try {
    await tools.test.spawn({ name: "a/b", message: "hi" });
    return "unexpected";
  } catch (error) {
    return { code: error.code, message: error.message };
  }
}
"#;
        let spawn = TypeScriptTool {
            runtime_builtin: Some(RuntimeBuiltinToolName::SubagentSpawn),
            ..tool_with_schema(
                "spawn",
                json!({
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "pattern": "^(?!\\.{1,2}$)[^/]+$"},
                        "message": {"type": "string"},
                    },
                }),
            )
        };

        assert!(matches!(
            run(&partial(source), &[spawn], "run"),
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!({
                "code": "invalid_arguments",
                "message": "Invalid arguments for tools.test.spawn: at /name: \"a/b\" is not a valid \
                    name: use one path segment, without `/`, other than `.` or `..`",
            })
        ));
    }

    #[test]
    fn a_program_call_is_checked_against_the_full_schema() {
        let source = r#"
async function main() {
  try {
    await tools.test.pick({ count: "two" });
    return "unexpected";
  } catch (error) {
    return { code: error.code, message: error.message };
  }
}
"#;
        // The reference into `definitions` is followed.
        let pick = tool_with_schema(
            "pick",
            json!({
                "type": "object",
                "properties": {"count": {"$ref": "#/definitions/count"}},
                "definitions": {"count": {"type": "integer"}},
            }),
        );

        assert!(matches!(
            run(&partial(source), &[pick], "run"),
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!({
                "code": "invalid_arguments",
                "message": "Invalid arguments for tools.test.pick: at /count: \"two\" is not of type \"integer\"",
            })
        ));
    }

    #[test]
    fn validation_ignores_external_schema_extension_keywords() {
        let source = r#"
async function main() {
  return await tools.test.search({ query: "hello" });
}
"#;
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "x-mcp-annotation": {"connector": "search"}
                    }
                },
                "required": ["query"]
            }),
        );

        let pending = pending(run(&partial(source), &[search], "run"));
        assert!(matches!(
            pending.tool_state.states().as_slice(),
            [ToolState::Pending {
                kind: ToolKind::External,
                ..
            }]
        ));
    }

    #[test]
    fn discards_stale_suffix_after_control_flow_diverges() {
        let source = r#"
async function main() {
  const branch = await tools.test.branch({});
  if (branch.useLeft) return await tools.test.left({});
  return await tools.test.right({});
}
"#;
        let first = pending(run(
            &partial(source),
            &[tool("branch"), tool("left"), tool("right")],
            "run",
        ));
        let left = pending(run(
            &resolve_all(first, &[json!({"useLeft": true})]),
            &[tool("branch"), tool("left"), tool("right")],
            "run",
        ));
        let completed_left = resolve_all(left, &[json!("left")]);
        let mut changed = completed_left;
        let ToolState::Resolved { result, .. } = &mut changed.tool_state[0].state else {
            panic!("expected the branch result to be resolved");
        };
        *result = json!({"useLeft": false});

        let right = pending(run(
            &changed,
            &[tool("branch"), tool("left"), tool("right")],
            "run",
        ));

        assert_eq!(right.tool_state.len(), 2);
        let ToolState::Pending { function, .. } = &right.tool_state[1].state else {
            panic!("expected a pending replacement call");
        };
        assert_eq!(function.name, "right");
    }

    /// Evaluates `source` round by round as the host does, resolving every
    /// pending call with `{"ok": true}`. With `replace`, the recorded operation
    /// at that index gets another tool name after the first round, so the next
    /// round takes a different path at that operation. Returns every dispatched
    /// call and the result.
    fn run_rounds(
        source: &str,
        tools: &[TypeScriptTool],
        max_program_effects: u32,
        replace: Option<usize>,
    ) -> (Vec<String>, TypeScriptRunResult) {
        let mut state = partial(source);
        let mut dispatched = Vec::new();
        for round in 0..=max_program_effects + 1 {
            let result = evaluate(EvaluationRequest {
                round,
                max_program_effects,
                ..build_request(&state, tools, &format!("run:{round}"))
            })
            .expect("TypeScript host execution should succeed");
            let TypeScriptRunResult::PartialEvaluation {
                partial_evaluation, ..
            } = result
            else {
                return (dispatched, result);
            };
            let pending = partial_evaluation
                .tool_state
                .iter()
                .filter_map(|item| match &item.state {
                    ToolState::Pending { function, .. } => Some(function.name.clone()),
                    _ => None,
                })
                .collect::<Vec<_>>();
            let values = vec![json!({"ok": true}); pending.len()];
            dispatched.extend(pending);
            state = resolve_all(partial_evaluation, &values);
            if let Some(index) = replace.filter(|_| round == 0) {
                let (ToolState::Resolved { function, .. }
                | ToolState::Rejected { function, .. }
                | ToolState::Pending { function, .. }) = &mut state.tool_state[index].state;
                function.name = "replaced".to_string();
            }
        }
        panic!("program did not finish within its effect limit");
    }

    #[test]
    fn a_rejected_call_before_a_real_call_does_not_repeat_the_real_call() {
        let lookup = tool("lookup");
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"]
            }),
        );
        for rejected_call in [
            "tools.agent.list({})",
            "tools.test.lookup({ value: 1n })",
            "tools.test.search({})",
            "step(() => tools.test.lookup({}))",
            "tools.test.lookup(\"x\")",
            "tools.test.lookup(\"\")",
            "tools.test.lookup(0)",
            "tools.test.lookup(false)",
        ] {
            let source = format!(
                r#"
async function main() {{
  let rejected = false;
  try {{ await {rejected_call}; }} catch {{ rejected = true; }}
  const result = await tools.test.lookup({{}});
  return {{ rejected, result }};
}}
"#
            );

            let (dispatched, result) =
                run_rounds(&source, &[lookup.clone(), search.clone()], 128, None);

            assert_eq!(dispatched, ["lookup"], "{rejected_call}");
            let TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } = result
            else {
                panic!("expected {rejected_call} program to return, got {result:?}");
            };
            assert_eq!(
                value,
                json!({"rejected": true, "result": {"ok": true}}),
                "{rejected_call}"
            );
        }
    }

    #[test]
    fn a_round_that_does_not_replay_the_last_sent_call_stops_without_sending_it_again() {
        let source = r#"
async function main() {
  try {
    return await tools.test.lookup({});
  } catch (error) {
    return "caught";
  }
}
"#;

        let (dispatched, result) = run_rounds(source, &[tool("lookup")], 128, Some(0));

        assert_eq!(dispatched, ["lookup"]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = result
        else {
            panic!("expected the program to stop, got {result:?}");
        };
        assert_eq!(error["name"], "ProgramReplayDiverged");
        assert!(
            error["message"]
                .as_str()
                .unwrap()
                .contains("last tool calls already ran")
        );
    }

    #[test]
    fn a_round_that_replays_the_last_sent_call_may_take_a_new_path_after_it() {
        let source = r#"
async function main() {
  const [first, second] = await Promise.all([tools.test.first({}), tools.test.second({})]);
  return { first, second };
}
"#;

        let (dispatched, result) =
            run_rounds(source, &[tool("first"), tool("second")], 128, Some(1));

        assert_eq!(dispatched, ["first", "second", "second"]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = result
        else {
            panic!("expected the program to return, got {result:?}");
        };
        assert_eq!(
            value,
            json!({"first": {"ok": true}, "second": {"ok": true}})
        );
    }

    #[test]
    fn earlier_rounds_count_toward_the_effect_limit_of_new_calls() {
        let source = r#"
async function main() {
  return await tools.test.lookup({});
}
"#;
        let state = partial(source);

        let result = evaluate(EvaluationRequest {
            round: 3,
            max_program_effects: 3,
            ..build_request(&state, &[tool("lookup")], "run:3")
        })
        .expect("TypeScript host execution should succeed");

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = result
        else {
            panic!("expected the effect limit to end the program, got {result:?}");
        };
        assert_eq!(
            error["message"],
            "run_typescript exceeded maxProgramEffects (3)."
        );
    }

    #[test]
    fn earlier_rounds_do_not_reduce_the_effects_of_a_replaying_program() {
        let source = r#"
async function main() {
  const results = [];
  for (let index = 0; index < 3; index += 1) {
    results.push(await tools.test.lookup({ index }));
  }
  return results.length;
}
"#;

        let (dispatched, result) = run_rounds(source, &[tool("lookup")], 3, None);

        assert_eq!(dispatched, ["lookup", "lookup", "lookup"]);
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = result
        else {
            panic!("expected the program to return, got {result:?}");
        };
        assert_eq!(value, json!(3));
    }

    #[test]
    fn blocks_unsupported_ambient_effects() {
        for (expression, expected_message) in [
            ("fetch('https://example.com')", "fetch() is not supported"),
            ("setTimeout(() => {}, 1)", "Only zero-delay setTimeout()"),
            ("setInterval(() => {}, 0)", "setInterval() is not supported"),
            ("eval('1 + 1')", "eval() is not supported"),
        ] {
            let source = format!("async function main() {{ return {expression}; }}");
            let TypeScriptRunResult::CodeResult {
                result: CodeResult::Error { error },
                ..
            } = run(&partial(&source), &[], "run")
            else {
                panic!("expected {expression} to fail");
            };
            assert!(
                error["message"]
                    .as_str()
                    .is_some_and(|message| message.contains(expected_message)),
                "unexpected error for {expression}: {error}"
            );
        }
    }

    fn success_value(result: TypeScriptRunResult) -> Value {
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = result
        else {
            panic!("expected the program to return, got {result:?}");
        };
        value
    }

    /// *Prepare*: A program that converts text between UTF-8 bytes and base64
    /// with the WHATWG codecs, including malformed input.
    /// *Do*: Evaluate it.
    /// *Assert*: Each result matches the WHATWG Encoding and base64 rules.
    #[test]
    fn provides_text_and_base64_codecs() {
        let source = r#"
async function main() {
  const bytes = (...values) => Uint8Array.from(values);
  const decode = (input, label, options) => new TextDecoder(label, options).decode(input);
  const thrown = (callback) => {
    try {
      callback();
      return null;
    } catch (error) {
      return error.name;
    }
  };
  const streaming = new TextDecoder();
  const strict = new TextDecoder("utf-8", { fatal: true });
  const into = new Uint8Array(4);
  return {
    decoded: new TextDecoder().decode(Uint8Array.from(atob("aMOpbGxvIOKCrCDwn5iA"), (c) => c.charCodeAt(0))),
    encoded: Array.from(new TextEncoder().encode("é€😀")),
    loneSurrogate: Array.from(new TextEncoder().encode("\uD800")),
    encodeInto: new TextEncoder().encodeInto("a😀", into),
    encoding: [new TextEncoder().encoding, new TextDecoder("UTF8").encoding],
    btoa: [btoa("hi"), btoa("\xff"), btoa("")],
    atob: [atob(" aGk= "), atob("aGk"), atob("/w=="), atob("")],
    bom: [decode(bytes(0xef, 0xbb, 0xbf, 0x61)), decode(bytes(0xef, 0xbb, 0xbf, 0x61), "utf-8", { ignoreBOM: true })],
    replaced: [
      decode(bytes(0x61, 0xf0, 0x9f, 0x98)),
      decode(bytes(0xc0, 0x80)),
      decode(bytes(0xed, 0xa0, 0x80)),
      decode(bytes(0xe2, 0x41)),
    ],
    streamed: streaming.decode(bytes(0xf0, 0x9f), { stream: true }) + streaming.decode(bytes(0x98, 0x80)),
    strictStream: [
      strict.decode(bytes(0x41), { stream: true }),
      thrown(() => strict.decode(bytes(0xff), { stream: true })),
      strict.decode(bytes(0xef, 0xbb, 0xbf, 0x42)),
      strict.decode(bytes(0xef, 0xbb, 0xbf, 0x43)),
    ],
    views: [
      decode(new DataView(bytes(0x68, 0x69).buffer)),
      decode(bytes(0x68, 0x69).buffer),
      decode(new ArrayBuffer(2)),
      decode(),
    ],
    errors: [
      thrown(() => atob("a")),
      thrown(() => atob("aG!k")),
      thrown(() => atob("a-_k")),
      thrown(() => btoa("€")),
      thrown(() => new TextDecoder("latin1")),
      thrown(() => decode(bytes(0xff), "utf-8", { fatal: true })),
      thrown(() => new TextDecoder().decode("text")),
    ],
  };
}
"#;

        let value = success_value(run(&partial(source), &[], "run"));

        assert_eq!(
            value,
            json!({
                "decoded": "héllo € 😀",
                "encoded": [0xc3, 0xa9, 0xe2, 0x82, 0xac, 0xf0, 0x9f, 0x98, 0x80],
                "loneSurrogate": [0xef, 0xbf, 0xbd],
                "encodeInto": {"read": 1, "written": 1},
                "encoding": ["utf-8", "utf-8"],
                "btoa": ["aGk=", "/w==", ""],
                "atob": ["hi", "hi", "\u{ff}", ""],
                "bom": ["a", "\u{feff}a"],
                "replaced": ["a\u{fffd}", "\u{fffd}\u{fffd}", "\u{fffd}\u{fffd}\u{fffd}", "\u{fffd}A"],
                "streamed": "😀",
                "strictStream": ["A", "TypeError", "\u{feff}B", "C"],
                "views": ["hi", "hi", "\u{0}\u{0}", ""],
                "errors": [
                    "InvalidCharacterError",
                    "InvalidCharacterError",
                    "InvalidCharacterError",
                    "InvalidCharacterError",
                    "RangeError",
                    "TypeError",
                    "TypeError",
                ],
            })
        );
    }

    /// *Prepare*: A program that round-trips 700 KB of UTF-8 text through
    /// TextEncoder, btoa, atob and TextDecoder.
    /// *Do*: Evaluate it within the sandbox's memory limit.
    /// *Assert*: The text comes back unchanged.
    #[test]
    fn round_trips_large_text_through_the_codecs() {
        let source = r#"
async function main() {
  const text = "é😀a".repeat(100000);
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  const base64 = btoa(binary);
  const decoded = atob(base64);
  const raw = new Uint8Array(decoded.length);
  for (let i = 0; i < decoded.length; i += 1) raw[i] = decoded.charCodeAt(i);
  const back = new TextDecoder().decode(raw);
  return { same: back === text, bytes: bytes.length, base64: base64.length };
}
"#;

        let result = evaluate(build_request(&partial(source), &[], "run"))
            .expect("TypeScript host execution should succeed");

        assert_eq!(
            success_value(result),
            json!({"same": true, "bytes": 700_000, "base64": 933_336})
        );
    }

    /// *Prepare*: A program that looks for WebAssembly on the global object.
    /// *Do*: Evaluate it.
    /// *Assert*: No WebAssembly binding is reachable.
    #[test]
    fn hides_webassembly_from_programs() {
        let source = r#"
async function main() {
  return {
    type: typeof WebAssembly,
    own: Object.getOwnPropertyNames(globalThis).includes("WebAssembly"),
    property: globalThis.WebAssembly === undefined,
  };
}
"#;

        let result = run(&partial(source), &[], "run");

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = result
        else {
            panic!("expected the program to return, got {result:?}");
        };
        assert_eq!(
            value,
            json!({"type": "undefined", "own": false, "property": true})
        );
    }

    /// *Prepare*: A program that commits 256 MiB of WebAssembly memory.
    /// *Do*: Evaluate it, then evaluate an ordinary program.
    /// *Assert*: The first fails without allocating; the second still returns.
    #[test]
    fn webassembly_memory_cannot_allocate_host_memory() {
        let probe = r#"
async function main() {
  const memory = new WebAssembly.Memory({ initial: 4096 });
  new Uint8Array(memory.buffer).fill(1);
  return memory.buffer.byteLength;
}
"#;

        let probed = run(&partial(probe), &[], "run");
        let ordinary = run(
            &partial("async function main() { return 1 + 1; }"),
            &[],
            "run",
        );

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Error { error },
            ..
        } = probed
        else {
            panic!("expected the probe to fail, got {probed:?}");
        };
        assert_eq!(error["name"], "ReferenceError", "{error}");
        assert_eq!(error["message"], "WebAssembly is not defined", "{error}");
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            ..
        } = ordinary
        else {
            panic!("expected the ordinary program to return, got {ordinary:?}");
        };
        assert_eq!(value, json!(2));
    }

    /// *Prepare*: An isolate configured like a program's, with the
    /// WebAssembly namespace still bound to its context.
    /// *Do*: Create a Wasm memory, a shared Wasm memory, and compile a module.
    /// *Assert*: Memories cannot hold a page and compilation is refused.
    #[test]
    fn webassembly_stays_inert_when_its_namespace_is_reachable() {
        initialize_v8();
        let mut isolate = v8::Isolate::new(Default::default());
        isolate.set_allow_wasm_code_generation_callback(refuse_wasm_code_generation);
        let source = r#"
(function () {
  function attempt(operation) {
    try {
      operation();
      return "allowed";
    } catch (error) {
      return error.name;
    }
  }
  const emptyModule = new Uint8Array([0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00]);
  return JSON.stringify({
    memory: attempt(() => new WebAssembly.Memory({ initial: 1 })),
    shared: attempt(() => new WebAssembly.Memory({ initial: 1, maximum: 65536, shared: true })),
    module: attempt(() => new WebAssembly.Module(emptyModule)),
  });
})();
"#;

        let value = {
            v8::scope!(let scope, &mut isolate);
            let context = v8::Context::new(scope, Default::default());
            let scope = &mut v8::ContextScope::new(scope, context);
            let source = v8::String::new(scope, source).expect("source fits in V8");
            let script = v8::Script::compile(scope, source, None).expect("source compiles");
            let value = script.run(scope).expect("script returns");
            value.to_rust_string_lossy(scope)
        };

        assert_eq!(
            serde_json::from_str::<Value>(&value).expect("script returns JSON"),
            json!({"memory": "RangeError", "shared": "RangeError", "module": "CompileError"})
        );
    }

    #[test]
    fn direct_non_idempotent_builtins_create_replayable_internal_steps() {
        let source = r#"
async function main() {
  const now = Date.now();
  const createdAt = new Date().toISOString();
  const dateString = Date(0);
  const random = Math.random();
  const uuid = crypto.randomUUID();
  const values = new Uint8Array(4);
  crypto.getRandomValues(values);
  return { now, createdAt, dateString, random, uuid, values: Array.from(values) };
}
"#;

        let first = run(&partial(source), &[], "run");
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = first
        else {
            panic!("expected direct durable builtins to succeed");
        };
        assert_eq!(tool_state.len(), 6);
        assert!(tool_state.iter().all(|item| matches!(
            &item.state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: ToolFunction { name, .. },
                ..
            } if name == "__internal__.step"
        )));
        assert_eq!(
            value["now"].as_f64(),
            Some(determinism().time_unix_ms as f64)
        );
        assert_eq!(value["createdAt"], "2023-11-14T22:13:20.000Z");
        assert!(
            value["dateString"]
                .as_str()
                .is_some_and(|date| !date.is_empty())
        );
        assert!(value["random"].as_f64().is_some());
        assert!(value["uuid"].as_str().is_some_and(|uuid| uuid.len() == 36));
        assert_eq!(value["values"].as_array().map(Vec::len), Some(4));

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &[],
            "run",
        );
        assert_eq!(
            replay,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state,
                result: CodeResult::Success { value },
            }
        );
    }

    #[test]
    fn direct_async_non_idempotent_builtins_preserve_values_and_replay() {
        let source = r#"
async function main() {
  const raced = await Promise.race([Promise.resolve(new Date(0))]);
  const any = await Promise.any([
    Promise.reject(new Error("skip")),
    Promise.resolve(new Date(1000)),
  ]);
  let raceError;
  try {
    await Promise.race([Promise.reject(new TypeError("race failed"))]);
  } catch (error) {
    raceError = {
      isTypeError: error instanceof TypeError,
      message: error.message,
      name: error.name,
    };
  }
  let aggregate;
  try {
    await Promise.any([
      Promise.reject(new TypeError("first")),
      Promise.reject(new RangeError("second")),
    ]);
  } catch (error) {
    aggregate = {
      errorTypes: [error.errors[0] instanceof TypeError, error.errors[1] instanceof RangeError],
      isAggregateError: error instanceof AggregateError,
      name: error.name,
      messages: error.errors.map((item) => item.message),
    };
  }
  return {
    aggregate,
    any: any.toISOString(),
    anyIsDate: any instanceof Date,
    performanceNow: performance.now(),
    raced: raced.toISOString(),
    racedIsDate: raced instanceof Date,
    raceError,
  };
}
"#;

        let first = run(&partial(source), &[], "run");
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = first
        else {
            panic!("expected direct durable async builtins to succeed");
        };
        assert_eq!(tool_state.len(), 5);
        assert!(tool_state.iter().all(|item| matches!(
            &item.state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: ToolFunction { name, .. },
                ..
            } if name == "__internal__.step"
        )));
        assert_eq!(
            value,
            json!({
                "aggregate": {
                    "errorTypes": [true, true],
                    "isAggregateError": true,
                    "name": "AggregateError",
                    "messages": ["first", "second"],
                },
                "any": "1970-01-01T00:00:01.000Z",
                "anyIsDate": true,
                "performanceNow": determinism().time_unix_ms,
                "raced": "1970-01-01T00:00:00.000Z",
                "racedIsDate": true,
                "raceError": {
                    "isTypeError": true,
                    "message": "race failed",
                    "name": "TypeError",
                },
            })
        );

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &[],
            "run",
        );
        assert_eq!(
            replay,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state,
                result: CodeResult::Success { value },
            }
        );
    }

    #[test]
    fn direct_promise_selection_records_nested_durable_callbacks_independently() {
        let source = r#"
function deferredValue(label) {
  return Promise.resolve().then(() => {
    const bytes = new Uint8Array(4);
    const random = Math.random();
    const uuid = crypto.randomUUID();
    crypto.getRandomValues(bytes);
    return {
      bytes: Array.from(bytes),
      date: new Date(),
      label,
      now: Date.now(),
      performanceNow: performance.now(),
      random,
      uuid,
    };
  });
}

async function main() {
  const raced = await Promise.race([deferredValue("race")]);
  const any = await Promise.any([deferredValue("any")]);
  return {
    any: { ...any, date: any.date.toISOString(), isDate: any.date instanceof Date },
    raced: { ...raced, date: raced.date.toISOString(), isDate: raced.date instanceof Date },
  };
}
"#;
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&partial(source), &[], "run")
        else {
            panic!("expected nested durable promise callbacks to succeed");
        };
        assert_eq!(tool_state.len(), 14);
        assert!(tool_state.iter().all(|item| matches!(
            &item.state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: ToolFunction { name, .. },
                ..
            } if name == "__internal__.step"
        )));
        assert_eq!(value["any"]["isDate"], true);
        assert_eq!(value["raced"]["isDate"], true);

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &[],
            "run",
        );
        assert_eq!(
            replay,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state,
                result: CodeResult::Success { value },
            }
        );
    }

    #[test]
    fn pending_promise_selection_does_not_block_an_unrelated_tool_call() {
        let source = r#"
async function main() {
  const winner = Promise.race([Promise.resolve("winner")]);
  const unrelated = await tools.test.read_file({});
  return { unrelated, winner: await winner };
}
"#;
        let tools = [tool("read_file")];

        let first = pending(run(&partial(source), &tools, "run"));

        assert_eq!(first.tool_state.len(), 2);
        assert!(matches!(
            &first.tool_state[0].state,
            ToolState::Pending {
                kind: ToolKind::External,
                function: ToolFunction { name, .. },
                ..
            } if name == "read_file"
        ));
        assert!(matches!(
            &first.tool_state[1].state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: ToolFunction { name, .. },
                ..
            } if name == "__internal__.step"
        ));

        let completed = run(&resolve_all(first, &[json!("contents")]), &tools, "run");
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = &completed
        else {
            panic!("expected the unrelated tool and promise selection to succeed");
        };
        assert_eq!(value, &json!({"unrelated": "contents", "winner": "winner"}));
        assert_eq!(tool_state.len(), 2);
        assert!(matches!(
            &tool_state[1].state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: ToolFunction { name, .. },
                ..
            } if name == "__internal__.step"
        ));

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &tools,
            "run",
        );
        assert_eq!(replay, completed);
    }

    #[test]
    fn promise_selection_preserves_a_local_winner_while_a_sibling_tool_is_pending() {
        let cases = [
            (
                "race fulfillment",
                r#"async function main() {
  return await Promise.race([
    tools.test.slow({}),
    Promise.resolve("local"),
  ]);
}"#,
                json!("local"),
            ),
            (
                "race rejection",
                r#"async function main() {
  try {
    return await Promise.race([
      tools.test.slow({}),
      Promise.reject(new TypeError("local")),
    ]);
  } catch (error) {
    return { name: error.name, message: error.message };
  }
}"#,
                json!({"name": "TypeError", "message": "local"}),
            ),
            (
                "any fulfillment",
                r#"async function main() {
  return await Promise.any([
    tools.test.slow({}),
    Promise.resolve("local"),
  ]);
}"#,
                json!("local"),
            ),
        ];
        let tools = [tool("slow")];

        for (label, source, expected) in cases {
            let first = pending(run(&partial(source), &tools, "run"));
            assert_eq!(first.tool_state.len(), 2, "{label}");
            assert!(matches!(
                &first.tool_state.states()[..],
                [
                    ToolState::Pending {
                        kind: ToolKind::External,
                        ..
                    },
                    ToolState::Resolved {
                        kind: ToolKind::Internal,
                        function: ToolFunction { name, .. },
                        ..
                    }
                ] if name == "__internal__.step"
            ));

            let completed = run(&resolve_all(first, &[json!("tool")]), &tools, "run");
            let TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                tool_state,
                ..
            } = &completed
            else {
                panic!("expected {label} to complete");
            };
            assert_eq!(value, &expected, "{label}");

            let replay = run(
                &PartialEvaluation {
                    code: source.to_string(),
                    input: json!({}),
                    tool_state: tool_state.clone(),
                },
                &tools,
                "run",
            );
            assert_eq!(replay, completed, "{label}");
        }
    }

    #[test]
    fn concurrent_promise_selections_record_independent_outcomes() {
        let source = r#"
async function main() {
  const [raced, selected] = await Promise.all([
    Promise.race([Promise.resolve("race")]),
    Promise.any([Promise.resolve("any")]),
  ]);
  return { raced, selected };
}
"#;

        let first = run(&partial(source), &[], "run");
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = &first
        else {
            panic!("expected concurrent promise selections to succeed");
        };
        assert_eq!(value, &json!({"raced": "race", "selected": "any"}));
        assert_eq!(tool_state.len(), 2);
        assert!(tool_state.iter().all(|item| matches!(
            &item.state,
            ToolState::Resolved {
                kind: ToolKind::Internal,
                function: ToolFunction { name, .. },
                ..
            } if name == "__internal__.step"
        )));

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &[],
            "run",
        );
        assert_eq!(replay, first);
    }

    #[test]
    fn promise_selection_callbacks_may_call_tools() {
        let source = r#"
async function main() {
  return await Promise.any([
    Promise.resolve().then(() => tools.test.read_file({})),
  ]);
}
"#;
        let tools = [tool("read_file")];

        let first = pending(run(&partial(source), &tools, "run"));
        let completed = run(&resolve_all(first, &[json!("contents")]), &tools, "run");

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = &completed
        else {
            panic!("expected the promise selection callback tool to succeed");
        };
        assert_eq!(tool_state.len(), 2);
        assert_eq!(value, &json!("contents"));

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &tools,
            "run",
        );
        assert_eq!(replay, completed);
    }

    #[test]
    fn direct_promise_selection_consumes_thenables_once_in_iterator_order() {
        let source = r#"
function trackedIterable(label) {
  let index = 0;
  let thenCalls = 0;
  const order = [];
  return {
    get result() { return { order, thenCalls }; },
    values: {
      [Symbol.iterator]() {
        return {
          next() {
            order.push(`next:${label}:${index}`);
            if (index === 2) return { done: true };
            const value = index;
            index += 1;
            return {
              done: false,
              value: Object.defineProperty({}, "then", {
                get() {
                  order.push(`then:${label}:${value}`);
                  return (resolve) => {
                    thenCalls += 1;
                    resolve(value);
                  };
                },
              }),
            };
          },
        };
      },
    },
  };
}

async function main() {
  const race = trackedIterable("race");
  const raced = await Promise.race(race.values);
  const any = trackedIterable("any");
  const selected = await Promise.any(any.values);
  return { any: any.result, race: race.result, raced, selected };
}
"#;
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&partial(source), &[], "run")
        else {
            panic!("expected custom promise inputs to succeed");
        };
        assert_eq!(
            value,
            json!({
                "any": {
                    "order": ["next:any:0", "then:any:0", "next:any:1", "then:any:1", "next:any:2"],
                    "thenCalls": 2,
                },
                "race": {
                    "order": ["next:race:0", "then:race:0", "next:race:1", "then:race:1", "next:race:2"],
                    "thenCalls": 2,
                },
                "raced": 0,
                "selected": 0,
            })
        );

        let replay = run(
            &PartialEvaluation {
                code: source.to_string(),
                input: json!({}),
                tool_state: tool_state.clone(),
            },
            &[],
            "run",
        );
        assert_eq!(
            replay,
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state,
                result: CodeResult::Success { value },
            }
        );
    }

    #[test]
    fn allows_local_non_idempotent_apis_inside_explicit_step() {
        let source = r#"
async function main() {
  return await step(async () => {
    const values = new Uint8Array(4);
    crypto.getRandomValues(values);
    await new Promise((resolve) => setTimeout(resolve, 0));
    return {
      any: await Promise.any([Promise.reject(new Error("skip")), Promise.resolve("any")]),
      now: Date.now(),
      performanceNow: performance.now(),
      raced: await Promise.race([Promise.resolve("winner")]),
      random: Math.random(),
      uuid: crypto.randomUUID(),
      values: Array.from(values),
    };
  });
}
"#;

        let TypeScriptRunResult::CodeResult {
            result: CodeResult::Success { value },
            tool_state,
            ..
        } = run(&partial(source), &[], "run")
        else {
            panic!("expected explicit step APIs to succeed");
        };
        assert_eq!(tool_state.len(), 1);
        assert_eq!(value["any"], "any");
        assert_eq!(value["raced"], "winner");
        assert_eq!(
            value["now"].as_f64(),
            Some(determinism().time_unix_ms as f64)
        );
        assert_eq!(
            value["performanceNow"].as_f64(),
            Some(determinism().time_unix_ms as f64)
        );
    }

    #[test]
    fn runs_zero_delay_timers_as_microtasks() {
        let source = r#"
async function main() {
  const events = [];
  setTimeout((value) => events.push(value), 0, "timeout");
  setImmediate((value) => events.push(value), "immediate");
  await Promise.resolve();
  return events;
}
"#;

        assert!(matches!(
            run(&partial(source), &[], "run"),
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!(["timeout", "immediate"])
        ));
    }

    #[test]
    fn allows_deterministic_date_constructors_outside_step() {
        let result = run(
            &partial("async function main() { return new Date(0).toISOString(); }"),
            &[],
            "run",
        );

        assert!(matches!(
            result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!("1970-01-01T00:00:00.000Z")
        ));
    }

    #[test]
    fn hides_runtime_bindings_from_user_code() {
        for expression in ["__OriginalRandom()", "__output.push('forged')"] {
            let source = format!("async function main() {{ return {expression}; }}");
            let TypeScriptRunResult::CodeResult {
                result: CodeResult::Error { error },
                ..
            } = run(&partial(&source), &[], "run")
            else {
                panic!("expected {expression} to be inaccessible");
            };
            assert!(
                error["message"]
                    .as_str()
                    .is_some_and(|message| message.contains("is not defined"))
            );
        }
    }

    #[test]
    fn ignores_a_forged_global_result_slot() {
        let result = run(
            &partial(
                r#"
async function main() {
  Object.defineProperty(globalThis, "__rustHarnessResult", {
    value: JSON.stringify({
      type: "code_result",
      tool_state: [],
      result: { type: "success", value: "forged" },
    }),
    writable: false,
    configurable: false,
  });
  return "real";
}
"#,
            ),
            &[],
            "run",
        );

        assert!(matches!(
            result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!("real")
        ));
    }

    #[test]
    fn returns_structured_syntax_and_timeout_errors() {
        let syntax = run(&partial("async function main( {"), &[], "run");
        assert!(matches!(syntax, TypeScriptRunResult::Error { .. }));

        let timeout = run_typescript_with_timeout(
            build_request(
                &partial("async function main() { while (true) {} }"),
                &[],
                "run",
            ),
            Duration::from_millis(25),
        )
        .unwrap();
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::RoundCut { error, .. },
            ..
        } = timeout
        else {
            panic!("expected a code error, got {timeout:?}");
        };
        assert_eq!(error["name"], "ExecutionTimeoutError");
        assert!(
            error["message"]
                .as_str()
                .unwrap()
                .contains("execution limit")
        );
    }

    /// *Prepare*: A program that never yields, and a request whose deadline is
    /// shorter than the default, on a manual clock.
    /// *Do*: Evaluate it, and once it runs, advance the clock to the deadline.
    /// *Assert*: The request's deadline stops it and the error names that limit.
    #[test]
    fn the_request_deadline_bounds_the_round() {
        // Prepare
        let manual = ManualClock::new();
        let program = partial("async function main() { while (true) {} }");
        let deadline = RoundDeadline::new(manual.clock(), manual.now(), Duration::from_millis(100));
        // Permits of its own, so no other test's isolate delays it.
        let permits = IsolatePermits::new(1);

        // Do
        let result = std::thread::scope(|scope| {
            let evaluation = scope.spawn(|| evaluate_on_this_thread(&permits, &program, deadline));
            manual.wait_for_waiter_on::<WatchdogState>();
            manual.advance(Duration::from_millis(100));
            evaluation.join().unwrap()
        })
        .unwrap();

        // Assert
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::RoundCut { error, cut },
            ..
        } = result
        else {
            panic!("expected a code error, got {result:?}");
        };
        assert_eq!(error["name"], "ExecutionTimeoutError");
        assert_eq!(cut, RoundCut::RanPastDeadline);
        assert!(
            error["message"]
                .as_str()
                .unwrap()
                .contains("its 0.1 s execution limit")
        );
    }

    /// *Prepare*: A program that works a little, then makes a call with
    /// invalid arguments, again and again. Each invalid call starts a
    /// validation replay, which runs the earlier work again, so every isolate
    /// runs longer than the one before.
    /// *Do*: Evaluate it with a 200 ms deadline.
    /// *Assert*: The deadline stops it. With a fresh deadline for each
    /// isolate, each would end well within 200 ms and the program would
    /// return.
    #[test]
    fn the_request_deadline_bounds_all_validation_replays_together() {
        // Prepare
        let search = tool_with_schema(
            "search",
            json!({
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            }),
        );
        let program = partial(
            r#"
async function main() {
  let sink = 0;
  for (let call = 0; call < 50; call++) {
    for (let i = 0; i < 2000000; i++) {
      sink += i % 7;
    }
    try {
      await tools.test.search({});
    } catch {}
  }
  return sink;
}
"#,
        );
        let request = EvaluationRequest {
            deadline: deadline_from_now(Duration::from_millis(200)),
            ..build_request(&program, std::slice::from_ref(&search), "run")
        };

        let permits = IsolatePermits::new(1);

        // Do
        let result = Evaluator::using(&permits).evaluate(request).unwrap();

        // Assert
        let TypeScriptRunResult::CodeResult {
            result: CodeResult::RoundCut { error, .. },
            ..
        } = result
        else {
            panic!("expected a code error, got {result:?}");
        };
        assert_eq!(error["name"], "ExecutionTimeoutError");
    }

    /// *Prepare*: Isolate permits whose only permit another evaluation holds,
    /// and a request with a 100 ms deadline on a manual clock.
    /// *Do*: Evaluate a program, and once it waits for an isolate, advance the
    /// clock to the deadline.
    /// *Assert*: The round deadline ends the wait: the program stops with its
    /// execution-limit error and never got an isolate.
    #[test]
    fn the_request_deadline_bounds_the_wait_for_an_isolate() {
        // Prepare
        let manual = ManualClock::new();
        let permits = IsolatePermits::new(1);
        let held = permits.acquire().expect("the first permit is free");
        let program = partial("async function main() { console.log('ran'); return 42; }");
        let deadline = RoundDeadline::new(manual.clock(), manual.now(), Duration::from_millis(100));

        // Do
        let result = std::thread::scope(|scope| {
            let evaluation = scope.spawn(|| evaluate_on_this_thread(&permits, &program, deadline));
            manual.wait_for_waiter_on::<PermitState>();
            manual.advance(Duration::from_millis(100));
            evaluation.join().unwrap()
        })
        .unwrap();

        // Assert
        let TypeScriptRunResult::CodeResult {
            stdout,
            result: CodeResult::RoundCut { error, cut },
            ..
        } = result
        else {
            panic!("expected a code error, got {result:?}");
        };
        assert_eq!(error["name"], "ExecutionTimeoutError");
        assert_eq!(cut, RoundCut::NoTimeLeft);
        assert!(
            error["message"]
                .as_str()
                .unwrap()
                .contains("its 0.1 s execution limit")
        );
        assert_eq!(stdout, None);
        assert_eq!(permits.live(), 1);
        drop(held);
        assert_eq!(permits.live(), 0);
    }

    /// *Prepare*: One evaluation ran with an evaluator on the only isolate
    /// permit, and another thread then asked for that permit.
    /// *Do*: Evaluate a second program with the same evaluator, under the
    /// first one's deadline or under its own.
    /// *Assert*: Under the same deadline, it runs on the permit the evaluator
    /// kept, and the other thread gets the permit only when the evaluator
    /// ends. Under its own deadline, the evaluator gives the permit back and
    /// waits behind the other thread.
    #[rstest::rstest]
    #[case::shared_deadline(true)]
    #[case::own_deadline(false)]
    fn an_evaluator_waits_for_an_isolate_once_per_deadline(#[case] shares_deadline: bool) {
        // Prepare
        let permits = IsolatePermits::new(1);
        let program = partial("async function main() { return 42; }");
        let mut evaluator = Evaluator::using(&permits);
        let first_request = build_request(&program, &[], "first");
        let first_deadline = first_request.deadline.clone();
        let first = evaluator.evaluate(first_request).unwrap();
        assert!(matches!(first, TypeScriptRunResult::CodeResult { .. }));
        let other_got_it = AtomicBool::new(false);
        std::thread::scope(|scope| {
            scope.spawn(|| {
                let _permit = permits.acquire().expect("the evaluator ends first");
                other_got_it.store(true, Ordering::SeqCst);
            });
            let asked = Instant::now();
            while permits.state().waiting.is_empty() && !other_got_it.load(Ordering::SeqCst) {
                assert!(
                    asked.elapsed() < Duration::from_secs(5),
                    "the other thread never asked"
                );
                std::thread::yield_now();
            }

            // Do
            let mut second_request = build_request(&program, &[], "second");
            if shares_deadline {
                second_request.deadline = first_deadline;
            }
            let second = evaluator.evaluate(second_request).unwrap();

            // Assert
            let TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } = second
            else {
                panic!("expected the program's value, got {second:?}");
            };
            assert_eq!(value, json!(42));
            assert_eq!(other_got_it.load(Ordering::SeqCst), !shares_deadline);
            drop(evaluator);
        });
        assert!(other_got_it.load(Ordering::SeqCst));
        assert_eq!(permits.live(), 0);
    }

    /// *Prepare*: An evaluator that ran one program and still holds the only
    /// isolate permit for that program's deadline, which has since passed.
    /// *Do*: Evaluate another program under the same deadline.
    /// *Assert*: It stops with the no-time-left error and creates no isolate,
    /// though the evaluator holds a permit.
    #[test]
    fn a_held_permit_past_its_deadline_runs_no_program() {
        // Prepare
        let manual = ManualClock::new();
        let permits = IsolatePermits::new(1);
        let mut evaluator = Evaluator::using(&permits);
        let first_program = partial("async function main() { return 42; }");
        let first_request = EvaluationRequest {
            deadline: RoundDeadline::new(manual.clock(), manual.now(), Duration::from_millis(500)),
            ..build_request(&first_program, &[], "first")
        };
        let deadline = first_request.deadline.clone();
        evaluator.evaluate(first_request).unwrap();
        assert_eq!(permits.live(), 1);
        manual.advance(Duration::from_millis(500));
        let late_program = partial("async function main() { console.log('ran'); return 42; }");
        let created_before = ISOLATES_CREATED.with(std::cell::Cell::get);

        // Do
        let late = evaluator
            .evaluate(EvaluationRequest {
                deadline,
                ..build_request(&late_program, &[], "late")
            })
            .unwrap();

        // Assert
        let TypeScriptRunResult::CodeResult {
            stdout,
            result: CodeResult::RoundCut { error, cut },
            ..
        } = late
        else {
            panic!("expected a round cut, got {late:?}");
        };
        assert_eq!(cut, RoundCut::NoTimeLeft);
        assert_eq!(error["name"], "ExecutionTimeoutError");
        assert!(
            error["message"].as_str().unwrap().contains("no time left"),
            "{error}"
        );
        assert!(stdout.as_deref().is_none_or(|out| !out.contains("ran")));
        assert_eq!(ISOLATES_CREATED.with(std::cell::Cell::get), created_before);
    }

    /// *Prepare*: A request whose deadline has already passed, and free
    /// isolate permits.
    /// *Do*: Evaluate a program.
    /// *Assert*: It stops with its execution-limit error before it runs, with
    /// the message that says it had no time left, not that it ran too long.
    #[test]
    fn a_request_past_its_deadline_does_not_run() {
        // Prepare
        let manual = ManualClock::new();
        let started = manual.now();
        manual.advance(Duration::from_millis(200));
        let permits = IsolatePermits::new(1);
        let program = partial("async function main() { console.log('ran'); return 42; }");
        let request = EvaluationRequest {
            deadline: RoundDeadline::new(manual.clock(), started, Duration::from_millis(100)),
            ..build_request(&program, &[], "run")
        };

        // Do
        let result = Evaluator::using(&permits).evaluate(request).unwrap();

        // Assert
        assert!(
            matches!(
                &result,
                TypeScriptRunResult::CodeResult {
                    stdout: None,
                    result: CodeResult::RoundCut { error, cut: RoundCut::NoTimeLeft },
                    ..
                } if error["name"] == "ExecutionTimeoutError"
                    && error["message"].as_str().is_some_and(|message| {
                        message.starts_with("run_typescript had no time left to run")
                            && message.contains("its 0.1 s execution limit")
                    })
            ),
            "{result:?}"
        );
        assert_eq!(permits.live(), 0);
    }

    #[test]
    fn large_tool_schemas_do_not_consume_sandbox_heap() {
        // Prepare
        let schema_description = "x".repeat(6 * 1024 * 1024);
        let schema = json!({
            "type": "object",
            "description": schema_description,
        });
        let tool = TypeScriptTool {
            output_schema: Some(schema.clone()),
            input_schema: schema,
            ..tool("large_schema")
        };
        let program = partial("async function main() { return 42; }");

        // Do
        let result = run(&program, &[tool], "run");

        // Assert
        assert!(matches!(
            result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!(42)
        ));
    }

    #[test]
    fn returns_recoverable_memory_limit_error_and_keeps_v8_usable() {
        // Prepare
        let memory_exhausting_program = partial(
            r#"
async function main() {
  const source = JSON.stringify({ value: "x".repeat(8 * 1024 * 1024) });
  return JSON.parse(source);
}
"#,
        );

        // Do
        let result = evaluate(build_request(&memory_exhausting_program, &[], "run"));
        let subsequent_result = run(
            &partial("async function main() { return 42; }"),
            &[],
            "after-memory-limit",
        );

        // Assert
        assert_eq!(
            result.unwrap(),
            TypeScriptRunResult::CodeResult {
                stdout: None,
                stderr: None,
                log_positions: Vec::new(),
                tool_state: Vec::new(),
                result: CodeResult::Error {
                    error: json!({
                        "name": "MemoryLimitError",
                        "message": "run_typescript exceeded its 16 MiB memory limit with 0 recorded operations. Retry with fewer tool calls in each run_typescript block, request smaller tool results, or split the work across multiple run_typescript calls. Return only the fields needed for the next step instead of every full tool result.",
                        "details": {
                            "memoryLimitMiB": 16,
                            "operationCount": 0,
                        },
                    }),
                },
            }
        );
        assert!(matches!(
            subsequent_result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!(42)
        ));
    }

    #[rstest::rstest]
    #[case::one_large_string("return \"ab\".repeat(2 ** 27).toUpperCase().length;")]
    #[case::one_large_array("return new Array(2 ** 25).fill(1.5).length;")]
    #[case::doubling_string(
        "let text = \"x\".repeat(1024); for (;;) { text = (text + text).toLowerCase(); }"
    )]
    #[case::growing_arrays(
        "const chunks = []; for (;;) { chunks.push(new Array(2 ** 20).fill(chunks.length + 0.5)); }"
    )]
    #[case::one_large_array_buffer("return new ArrayBuffer(2 ** 31).byteLength;")]
    #[case::one_large_typed_array("return new Float64Array(2 ** 28).length;")]
    #[case::caught_array_buffer_failure(
        "try { new ArrayBuffer(2 ** 31); } catch { return \"caught\"; }"
    )]
    #[case::growing_array_buffers(
        "const buffers = []; for (;;) { buffers.push(new Uint8Array(2 ** 20)); }"
    )]
    #[case::allocation_after_a_caught_array_buffer_failure(
        "try { new ArrayBuffer(2 ** 31); } catch {} return new Uint8Array(16).length;"
    )]
    #[case::small_buffer_once_the_budget_is_full(
        "const keep = new Uint8Array(16 * 2 ** 20); return new Uint8Array(8).buffer.byteLength;"
    )]
    #[case::small_view_once_the_budget_is_full(
        "const keep = new Uint8Array(16 * 2 ** 20); return new DataView(new Uint8Array(8).buffer).byteLength;"
    )]
    #[case::random_values_once_the_budget_is_full(
        "const keep = new Uint8Array(16 * 2 ** 20); return crypto.getRandomValues(new Uint8Array(8)).length;"
    )]
    #[case::allocation_after_a_caught_failure_within_the_budget(
        "const keep = new Uint8Array(12 * 2 ** 20); try { new Uint8Array(8 * 2 ** 20); } catch {} return keep.length + new Uint8Array(2 ** 20).length;"
    )]
    fn an_allocation_far_beyond_the_memory_limit_stops_only_the_program(#[case] body: &str) {
        // Prepare
        let program = partial(&format!("async function main() {{ {body} }}"));

        // Do
        let result = evaluate(build_request(&program, &[], "run"));
        let subsequent_result = run(
            &partial("async function main() { return 42; }"),
            &[],
            "after-memory-limit",
        );

        // Assert
        assert!(
            matches!(
                &result,
                Ok(TypeScriptRunResult::CodeResult {
                    result: CodeResult::Error { error },
                    ..
                }) if error["name"] == "MemoryLimitError"
            ),
            "expected a MemoryLimitError result, got {result:?}"
        );
        assert!(matches!(
            subsequent_result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!(42)
        ));
    }

    #[rstest::rstest]
    #[case::resizable_array_buffer(
        "const b = new ArrayBuffer(0, { maxByteLength: 2 ** 31 }); b.resize(256 * 1024 * 1024); new Uint8Array(b).fill(1); return b.byteLength;",
        "ArrayBuffer maxByteLength is not supported in the sandbox."
    )]
    #[case::array_buffer_from_its_prototype(
        "const b = new ArrayBuffer.prototype.constructor(0, { maxByteLength: 2 ** 31 }); return b.resizable;",
        "ArrayBuffer maxByteLength is not supported in the sandbox."
    )]
    #[case::array_buffer_from_an_instance(
        "const b = new (new Uint8Array(1).buffer.constructor)(0, { maxByteLength: 2 ** 31 }); return b.resizable;",
        "ArrayBuffer maxByteLength is not supported in the sandbox."
    )]
    #[case::array_buffer_through_text_decoder(
        "let leaked = null; Object.defineProperty(ArrayBuffer, Symbol.hasInstance, { configurable: true, value() { leaked = this; return false; } }); try { new TextDecoder().decode(new ArrayBuffer(1)); } catch {} const b = new leaked(0, { maxByteLength: 2 ** 31 }); b.resize(256 * 1024 * 1024); new Uint8Array(b).fill(1); return b.byteLength;",
        "leaked is not a constructor"
    )]
    #[case::growable_shared_array_buffer(
        "const b = new SharedArrayBuffer(0, { maxByteLength: 2 ** 31 }); b.grow(256 * 1024 * 1024); new Uint8Array(b).fill(1); return b.byteLength;",
        "SharedArrayBuffer is not defined"
    )]
    fn refuses_buffers_that_grow_outside_the_memory_limit(
        #[case] body: &str,
        #[case] expected_message: &str,
    ) {
        // Prepare
        let program = partial(&format!("async function main() {{ {body} }}"));

        // Do
        let result = run(&program, &[], "run");
        let subsequent_result = run(
            &partial("async function main() { return new ArrayBuffer(8, {}).byteLength; }"),
            &[],
            "after-refusal",
        );

        // Assert
        assert!(
            matches!(
                &result,
                TypeScriptRunResult::CodeResult {
                    result: CodeResult::Error { error },
                    ..
                } if error["message"]
                    .as_str()
                    .is_some_and(|message| message.contains(expected_message))
            ),
            "expected an error containing {expected_message:?}, got {result:?}"
        );
        assert!(matches!(
            subsequent_result,
            TypeScriptRunResult::CodeResult {
                result: CodeResult::Success { value },
                ..
            } if value == json!(8)
        ));
    }

    #[test]
    fn reuses_the_array_buffer_budget_of_unreachable_buffers() {
        // Prepare
        let program = partial(
            "async function main() { let total = 0; for (let i = 0; i < 64; i++) { total += new Uint8Array(4 * 1024 * 1024).fill(1)[0]; } return total; }",
        );

        // Do
        let result = evaluate(build_request(&program, &[], "run"));

        // Assert
        assert!(
            matches!(
                &result,
                Ok(TypeScriptRunResult::CodeResult {
                    result: CodeResult::Success { value },
                    ..
                }) if *value == json!(64)
            ),
            "expected the program to succeed, got {result:?}"
        );
    }

    #[test]
    fn reuses_the_array_buffer_budget_of_unreachable_buffers_near_the_limit() {
        // Prepare
        let program = partial(
            "async function main() { let total = 0; for (let i = 0; i < 300; i++) { total += new Uint8Array(15 * 2 ** 20).length > 0 ? 1 : 0; } return total; }",
        );

        for attempt in 1..=20 {
            // Do
            let result = evaluate(build_request(&program, &[], "run"));

            // Assert
            assert!(
                matches!(
                    &result,
                    Ok(TypeScriptRunResult::CodeResult {
                        result: CodeResult::Success { value },
                        ..
                    }) if *value == json!(300)
                ),
                "expected attempt {attempt} to succeed, got {result:?}"
            );
        }
    }

    #[test]
    fn concurrent_programs_never_hold_more_isolates_than_the_limit() {
        // Prepare
        let permits = IsolatePermits::new(2);
        let program = partial(
            "async function main() { let n = 0; for (let i = 0; i < 2e7; i++) { n += i; } return 1; }",
        );
        let finished = AtomicBool::new(false);

        // Do
        let (results, highest_live) = thread::scope(|scope| {
            let sampler = scope.spawn(|| {
                let mut highest = 0;
                while !finished.load(Ordering::SeqCst) {
                    highest = highest.max(permits.live());
                    thread::yield_now();
                }
                highest
            });
            let evaluations = (0..6)
                .map(|_| {
                    scope.spawn(|| {
                        Evaluator::using(&permits).evaluate(build_request(&program, &[], "run"))
                    })
                })
                .collect::<Vec<_>>();
            let results = evaluations
                .into_iter()
                .map(|handle| handle.join().expect("evaluation thread panicked"))
                .collect::<Vec<_>>();
            finished.store(true, Ordering::SeqCst);
            (results, sampler.join().expect("sampler thread panicked"))
        });

        // Assert
        assert!(results.iter().all(Result::is_ok), "{results:?}");
        assert_eq!(highest_live, 2);
        assert_eq!(permits.live(), 0);
    }

    #[test]
    fn concurrent_programs_beyond_the_isolate_limit_wait_for_a_permit() {
        // Prepare
        let permits = IsolatePermits::new(1);
        let program = partial("async function main() { return 42; }");

        // Do
        let results = thread::scope(|scope| {
            let handles = (0..4)
                .map(|_| {
                    scope.spawn(|| {
                        Evaluator::using(&permits).evaluate(build_request(&program, &[], "run"))
                    })
                })
                .collect::<Vec<_>>();
            handles
                .into_iter()
                .map(|handle| handle.join().expect("evaluation thread panicked"))
                .collect::<Vec<_>>()
        });

        // Assert
        for result in results {
            assert!(matches!(
                result,
                Ok(TypeScriptRunResult::CodeResult {
                    result: CodeResult::Success { value },
                    ..
                }) if value == json!(42)
            ));
        }
        assert_eq!(permits.live(), 0);
    }

    #[rstest::rstest]
    #[case::normal_completion("async function main() { return 42; }", Duration::from_secs(2))]
    #[case::memory_limit(
        "async function main() { return JSON.parse(JSON.stringify({ value: \"x\".repeat(8 * 1024 * 1024) })); }",
        Duration::from_secs(2)
    )]
    #[case::timeout("async function main() { while (true) {} }", Duration::from_millis(25))]
    #[case::syntax_error("async function main( {", Duration::from_secs(2))]
    fn every_program_outcome_returns_its_isolate_permit(
        #[case] source: &str,
        #[case] timeout: Duration,
    ) {
        // Prepare
        let permits = IsolatePermits::new(1);
        let program = partial(source);

        // Do
        let request = EvaluationRequest {
            deadline: deadline_from_now(timeout),
            ..build_request(&program, &[], "run")
        };
        let _ = Evaluator::using(&permits).evaluate(request);

        // Assert
        assert_eq!(permits.live(), 0);
        assert!(permits.acquire().is_some());
    }

    #[test]
    fn a_program_stopped_at_its_time_budget_returns_its_isolate_permit() {
        // Prepare
        let permits = IsolatePermits::new(1);
        let source = "async function main() { await tools.test.echo({}); while (true) { try { Date.now(); } catch (_) {} } }";
        let first = pending(run(&partial(source), &[tool("echo")], "run"));
        let resolved = resolve_all(first, &[json!({"ok": true})]);
        let budget_error = json!({"name": "ProgramBudgetExceeded", "message": "stopped"});

        // Do
        let result = Evaluator::using(&permits).evaluate(EvaluationRequest {
            budget_error: Some(budget_error.clone()),
            ..build_request(&resolved, &[tool("echo")], "run")
        });

        // Assert
        assert!(matches!(
            result,
            Ok(TypeScriptRunResult::CodeResult {
                result: CodeResult::Error { error },
                ..
            }) if error == budget_error
        ));
        assert_eq!(permits.live(), 0);
    }

    #[test]
    fn a_panic_while_holding_a_permit_returns_it() {
        // Prepare
        let permits = IsolatePermits::new(1);

        // Do
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _permit = permits.acquire().expect("the permit is free");
            panic!("evaluation failed");
        }));

        // Assert
        assert!(panicked.is_err());
        assert_eq!(permits.live(), 0);
        assert!(permits.acquire().is_some());
    }

    #[test]
    fn disposes_isolate_after_heap_limit_warning() {
        // Prepare
        initialize_v8();
        let params = v8::CreateParams::default().heap_limits(INITIAL_HEAP_BYTES, MAX_HEAP_BYTES);
        let isolate = v8::Isolate::new(params);
        let isolate_handle = isolate.thread_safe_handle();
        let heap_limit_monitor = HeapLimitMonitor {
            limit_reached: AtomicBool::new(false),
            isolate_handle: isolate_handle.clone(),
        };
        let mut isolate = HeapLimitedIsolate::new(isolate, &heap_limit_monitor);
        let _watchdog = ExecutionWatchdog::start(isolate_handle, deadline_that_never_passes());
        let recorded = (0..2048)
            .map(|index| format!("\"item-{index}\": \"{}\"", "x".repeat(4096)))
            .collect::<Vec<_>>()
            .join(", ");
        let memory_exhausting_source = format!(
            "(async function () {{ const data = {{ {recorded} }}; const encoded = JSON.stringify(data); globalThis.result = JSON.parse(encoded); return Object.keys(data).length; }})();"
        );

        // Do
        let _ = execute(isolate.isolate_mut(), &memory_exhausting_source, None);
        let heap_limit_reached = isolate.limit_reached();
        drop(isolate);

        // Assert
        assert!(
            heap_limit_reached,
            "the program should reach the heap limit"
        );
    }

    #[test]
    fn returns_memory_limit_error_for_a_replayed_result_at_the_source_limit() {
        // Prepare
        let tools = [tool("fetch")];
        let program = partial(
            r#"
async function main() {
  const page = await tools.test.fetch({ id: "page" });
  return page.text.length;
}
"#,
        );
        let paused = pending(run(&program, &tools, "fetch"));
        let replay = resolve_all(
            paused,
            &[json!({ "text": "x".repeat(MAX_SOURCE_BYTES - 64 * 1024) })],
        );
        let request = build_request(&replay, &tools, "fetch");
        let source = build_source(
            &RoundStart::of(&request),
            &request,
            &transpile(&replay.code).unwrap(),
        )
        .unwrap();
        assert!(
            v8_string_bytes(&source) <= MAX_SOURCE_BYTES,
            "the replayed source should be evaluated"
        );

        // Do
        let result = evaluate(build_request(&replay, &tools, "fetch"))
            .expect("TypeScript host execution should succeed");

        // Assert
        assert!(
            matches!(
                &result,
                TypeScriptRunResult::CodeResult {
                    result: CodeResult::Error { error },
                    ..
                } if error["name"] == "MemoryLimitError"
            ),
            "expected a MemoryLimitError result"
        );
    }

    #[test]
    fn returns_memory_limit_error_without_evaluating_a_source_beyond_the_limit() {
        // Prepare
        let tools = [tool("fetch")];
        let program = partial(
            r#"
async function main() {
  const page = await tools.test.fetch({ id: "page" });
  return page.text.length;
}
"#,
        );
        let paused = pending(run(&program, &tools, "fetch"));
        let replay = resolve_all(
            paused,
            &[json!({ "text": "x".repeat(3 * MAX_SOURCE_BYTES) })],
        );

        // Do
        let result = run(&replay, &tools, "fetch");

        // Assert
        assert!(
            matches!(
                &result,
                TypeScriptRunResult::CodeResult {
                    result: CodeResult::Error { error },
                    ..
                } if error["name"] == "MemoryLimitError"
            ),
            "expected a MemoryLimitError result"
        );
    }
}
