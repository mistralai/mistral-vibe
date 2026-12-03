use super::*;

const LIMIT: u32 = 3;
const READ_ERROR: &str = "notes.txt: no such file";

const BACKOFF_LOOP: &str = "async function main() { for (let i = 0; i < 6; i++) { try { await tools.file_system.read_file({ path: 'notes.txt' }); } catch (error) { await tools.self.sleep({ seconds: 1 }); } } return 'gave up'; }";

const RETRY_LOOP: &str = "async function main() { for (let i = 0; i < 6; i++) { try { await tools.file_system.read_file({ path: 'notes.txt' }); } catch (error) {} } return 'gave up'; }";

fn read_once(attempt: usize) -> String {
    format!(
        "async function main() {{ const attempt = {attempt}; return tools.file_system.read_file({{ path: 'notes.txt' }}); }}"
    )
}

fn tool_calls(action_id: &str, parts: Value) -> Value {
    let mut completion = completion(action_id, parts);
    completion["result"]["finish_reason"] = json!("tool_call");
    completion
}

fn limited_config(limit: Option<u32>) -> HarnessConfig {
    let mut config = config();
    config.settings.turn.max_iterations = None;
    config.settings.turn.max_identical_tool_failures = limit;
    config
}

struct Driver {
    session: HarnessSession,
    config: HarnessConfig,
    next_input: u64,
    tool_actions: usize,
    reads_succeed: bool,
    errors_differ: bool,
    contents_differ: bool,
    turn_id: String,
    /// The tool action before whose failure the user steers the turn.
    steer_on_read: Option<usize>,
}

impl Driver {
    fn new(limit: Option<u32>) -> Self {
        let config = limited_config(limit);
        Self {
            session: HarnessSession::create(config.clone()).expect("session creates"),
            config,
            next_input: 0,
            tool_actions: 0,
            reads_succeed: false,
            errors_differ: false,
            contents_differ: false,
            turn_id: String::new(),
            steer_on_read: None,
        }
    }

    fn apply(&mut self, command: Value) -> Value {
        self.next_input += 1;
        accepted_value(self.session.apply(input(self.next_input, command)))
    }

    fn restore(&mut self) {
        let encoded =
            serde_json::to_string(&self.session.checkpoint().expect("checkpoint captures"))
                .expect("checkpoint serializes");
        let decoded = decode_checkpoint(&encoded).expect("checkpoint decodes");
        self.session =
            HarnessSession::restore(self.config.clone(), decoded, 0).expect("checkpoint restores");
        self.next_input = 0;
    }

    fn start(&mut self, turn_id: &str) -> String {
        self.turn_id = turn_id.to_string();
        let started = self.apply(user_message(turn_id, "read the notes", "queue"));
        dispatched_action_id(&started).to_string()
    }

    fn program(&mut self, completion_id: &str, call_id: &str, source: &str) -> Ended {
        self.programs(completion_id, &[(call_id, source)])
    }

    fn programs(&mut self, completion_id: &str, programs: &[(&str, &str)]) -> Ended {
        let calls = programs
            .iter()
            .map(|(call_id, source)| Call::Program(call_id, source))
            .collect::<Vec<_>>();
        self.reply(completion_id, &calls)
    }

    fn reply(&mut self, completion_id: &str, calls: &[Call<'_>]) -> Ended {
        let calls = calls
            .iter()
            .map(|call| match call {
                Call::Program(call_id, source) => json!({
                    "type": "tool_call",
                    "id": call_id,
                    "name": "run_typescript",
                    "arguments_json": json!({"code": source}).to_string(),
                }),
                Call::Direct(call_id) => json!({
                    "type": "tool_call",
                    "id": call_id,
                    "name": "read_file",
                    "arguments_json": json!({"path": "notes.txt"}).to_string(),
                }),
            })
            .collect::<Vec<_>>();
        let reply = self.apply(tool_calls(completion_id, json!(calls)));
        self.fail_tools(reply)
    }

    fn direct(&mut self, completion_id: &str, call_id: &str) -> Ended {
        let reply = self.apply(tool_calls(
            completion_id,
            json!([{
                "type": "tool_call",
                "id": call_id,
                "name": "read_file",
                "arguments_json": json!({"path": "notes.txt"}).to_string(),
            }]),
        ));
        self.fail_tools(reply)
    }

    fn fail_tools(&mut self, mut result: Value) -> Ended {
        let mut observations = Vec::new();
        let mut pending = std::collections::VecDeque::new();
        loop {
            observations.extend(
                result["transition"]["observations"]
                    .as_array()
                    .cloned()
                    .unwrap_or_default(),
            );
            let actions = actions(&result);
            pending.extend(
                actions
                    .iter()
                    .filter(|action| action["type"] == "runtime_builtin_tool_call")
                    .cloned(),
            );
            let Some(tool) = pending.pop_front() else {
                return Ended::new(&actions, observations);
            };
            if tool["call"]["name"] == "self.sleep" {
                result = self.apply(json!({
                    "type": "tool_succeeded",
                    "action_id": tool["action_id"],
                    "call_id": tool["call_id"],
                    "result": {"type": "success", "content": [], "structured_content": {"seconds": 1}},
                }));
                continue;
            }
            self.tool_actions += 1;
            let path = tool["call"]["arguments"]["path"]
                .as_str()
                .unwrap_or_default();
            if self.reads_succeed || path == "ok.txt" {
                result = self.apply(json!({
                    "type": "tool_succeeded",
                    "action_id": tool["action_id"],
                    "call_id": tool["call_id"],
                    "result": {"type": "success", "content": [], "structured_content": {
                        "path": "notes.txt", "content": "draft", "file_size_bytes": 5,
                        "returned_bytes": 5, "offset": 0, "lines_read": 1, "was_truncated": false,
                    }},
                }));
                continue;
            }
            if self.steer_on_read == Some(self.tool_actions) {
                let turn_id = self.turn_id.clone();
                self.apply(user_message(&turn_id, "the notes are in docs/", "steer"));
            }
            let message = if self.errors_differ {
                format!("{READ_ERROR} (attempt {})", self.tool_actions)
            } else {
                READ_ERROR.to_string()
            };
            // Core keeps only non-text blocks of a program call's content, so the difference
            // goes in an attachment.
            let mut content = vec![json!({"type": "text", "text": message})];
            if self.contents_differ {
                content.push(json!({
                    "type": "resource_link",
                    "uri": format!("file:///trace-{}.log", self.tool_actions),
                    "name": "trace.log",
                }));
            }
            let failure = json!({
                "type": "tool_failed",
                "action_id": tool["action_id"],
                "call_id": tool["call_id"],
                "result": {
                    "type": "failure",
                    "content": content,
                    "error": {"code": "file_not_found", "message": message, "retryable": false, "details": null},
                },
            });
            result = self.apply(failure);
        }
    }
}

enum Call<'a> {
    Program(&'a str, &'a str),
    Direct(&'a str),
}

fn reads(paths: &[&str]) -> String {
    let reads = paths
        .iter()
        .map(|path| format!("try {{ await tools.file_system.read_file({{ path: '{path}' }}); }} catch (error) {{}}"))
        .collect::<String>();
    format!("async function main() {{ {reads} return 'done'; }}")
}

fn stored_program_calls(driver: &Driver) -> Value {
    checkpoint_value(&driver.session)
        .pointer("/turn/program_calls")
        .cloned()
        .unwrap_or(Value::Null)
}

fn actions(result: &Value) -> Vec<Value> {
    result["transition"]["next"]["directives"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|directive| directive.get("action").cloned())
        .collect()
}

#[derive(Debug, PartialEq)]
enum Ended {
    AskedAgain(String),
    Completed(Option<String>),
}

impl Ended {
    fn new(actions: &[Value], observations: Vec<Value>) -> Self {
        if let Some(completed) = observations
            .iter()
            .find(|observation| observation["type"] == "turn_completed")
        {
            return Self::Completed(completed["stop_reason"].as_str().map(str::to_string));
        }
        let llm_call = actions
            .iter()
            .find(|action| action["type"] == "llm_call")
            .expect("the turn either completes or asks the model again");
        Self::AskedAgain(llm_call["action_id"].as_str().unwrap().to_string())
    }

    fn next_completion(self) -> String {
        match self {
            Self::AskedAgain(action_id) => action_id,
            Self::Completed(stop_reason) => panic!("turn completed early: {stop_reason:?}"),
        }
    }
}

fn stopped() -> Ended {
    Ended::Completed(Some("repeated_tool_failure".to_string()))
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The model runs a program that retries the same failing read six times.
/// *Assert*: The program stops before its fourth read, and Core completes the turn with
/// `repeated_tool_failure`.
///
#[test]
fn a_program_that_retries_a_failing_call_stops_at_the_limit() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-program-retries");

    // Do
    let ended = driver.program(&completion_id, "program", RETRY_LOOP);

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 3);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The model runs a program that sleeps after each failed read, up to six reads.
/// *Assert*: The sleeps do not end the run of failures, so the program stops before its fourth
/// read.
///
#[test]
fn sleeps_between_retries_do_not_restart_the_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-backoff");

    // Do
    let ended = driver.program(&completion_id, "program", BACKOFF_LOOP);

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 3);
}

///
/// *Prepare*: A session without the setting.
/// *Do*: The model runs a program that retries the same failing read six times.
/// *Assert*: Every read runs and Core asks the model again.
///
#[test]
fn without_the_setting_a_program_runs_every_retry() {
    // Prepare
    let mut driver = Driver::new(None);
    let completion_id = driver.start("turn-no-limit");

    // Do
    let ended = driver.program(&completion_id, "program", RETRY_LOOP);

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 6);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The model runs three different programs, each reading the same missing file once.
/// *Assert*: The reads count across programs: Core asks the model again after the first two and
/// completes the turn with `repeated_tool_failure` after the third.
///
#[test]
fn failing_calls_count_across_programs() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let mut completion_id = driver.start("turn-across-programs");

    // Do
    for attempt in 1..3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &read_once(attempt),
            )
            .next_completion();
    }
    let ended = driver.program(&completion_id, "program-3", &read_once(3));

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 3);
}

///
/// *Prepare*: A session that allows three identical tool failures, in which one program's read
/// has failed.
/// *Do*: The model runs a program that retries the same read six times.
/// *Assert*: The earlier failure counts, so the program stops before its third read.
///
#[test]
fn a_program_stops_early_when_earlier_programs_failed_the_same_way() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-earlier-program");
    let completion_id = driver
        .program(&completion_id, "program-1", &read_once(1))
        .next_completion();

    // Do
    let ended = driver.program(&completion_id, "program-2", RETRY_LOOP);

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 3);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The model reads the missing file directly twice, then from three programs.
/// *Assert*: A program reads a failure back differently from the model, so the direct failures do
/// not add to the program's: Core stops the turn after the third program, not the first.
///
#[test]
fn direct_and_program_failures_count_separately() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let mut completion_id = driver.start("turn-mixed");

    // Do
    for attempt in 1..3 {
        completion_id = driver
            .direct(&completion_id, &format!("direct-{attempt}"))
            .next_completion();
    }
    for attempt in 1..3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &read_once(attempt),
            )
            .next_completion();
    }
    let ended = driver.program(&completion_id, "program-3", &read_once(3));

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 5);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: Two programs fail the same read, then the model reads the file directly twice.
/// *Assert*: The direct reads restart the count, and the next direct failure stops the turn, as
/// without programs.
///
#[test]
fn a_direct_failure_after_program_failures_counts_on_its_own() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let mut completion_id = driver.start("turn-direct-after-programs");
    for attempt in 1..3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &read_once(attempt),
            )
            .next_completion();
    }

    // Do
    for attempt in 1..3 {
        completion_id = driver
            .direct(&completion_id, &format!("direct-{attempt}"))
            .next_completion();
    }
    let ended = driver.direct(&completion_id, "direct-3");

    // Assert
    assert_eq!(ended, stopped());
}

///
/// *Prepare*: A session that allows three identical tool failures, in which two programs' reads
/// failed.
/// *Do*: Restore the session from a checkpoint, then run a third program with the same read.
/// *Assert*: The checkpoint keeps the count, so the third failure stops the turn.
///
#[test]
fn the_program_failure_count_survives_a_checkpoint_restore() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let mut completion_id = driver.start("turn-restored");
    for attempt in 1..3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &read_once(attempt),
            )
            .next_completion();
    }

    // Do
    driver.restore();
    let ended = driver.program(&completion_id, "program-3", &read_once(3));

    // Assert
    assert_eq!(ended, stopped());
}

///
/// *Prepare*: A session that allows three identical tool failures, in which two programs' reads
/// failed and the user then sent a new message.
/// *Do*: A program in the new turn fails the same read.
/// *Assert*: The new turn counts from zero, so Core asks the model again.
///
#[test]
fn a_new_turn_restarts_the_program_failure_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let mut completion_id = driver.start("turn-first");
    for attempt in 1..3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &read_once(attempt),
            )
            .next_completion();
    }
    driver.apply(completion(
        &completion_id,
        json!([{"type": "text", "text": "The file is missing."}]),
    ));
    let completion_id = driver.start("turn-second");

    // Do
    let ended = driver.program(&completion_id, "program-3", &read_once(3));

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
}

///
/// *Prepare*: A session that allows three identical tool failures, whose reads succeed.
/// *Do*: The model runs the same program three times; each reads the file, then throws.
/// *Assert*: The program's own failure counts as before, so the third one stops the turn, and
/// no program record is kept because no tool call failed.
///
#[test]
fn a_program_that_fails_after_its_calls_succeed_counts_as_itself() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    driver.reads_succeed = true;
    let source = "async function main() { await tools.file_system.read_file({ path: 'notes.txt' }); throw new Error('order 42 not found'); }";
    let mut completion_id = driver.start("turn-throws-after-success");

    // Do
    for attempt in 1..3 {
        completion_id = driver
            .program(&completion_id, &format!("program-{attempt}"), source)
            .next_completion();
        assert_eq!(stored_program_calls(&driver), Value::Null);
    }
    let ended = driver.program(&completion_id, "program-3", source);

    // Assert
    assert_eq!(ended, stopped());
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: A program's read succeeds, then a program's read fails.
/// *Assert*: The checkpoint keeps a record only for the program whose call failed.
///
#[test]
fn only_a_program_with_a_failed_call_is_recorded() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-recorded");
    driver.reads_succeed = true;

    // Do
    let completion_id = driver
        .program(&completion_id, "program-ok", &read_once(1))
        .next_completion();
    let after_success = stored_program_calls(&driver);
    driver.reads_succeed = false;
    driver
        .program(&completion_id, "program-failed", &read_once(2))
        .next_completion();

    // Assert
    assert_eq!(after_success, Value::Null);
    let stored = stored_program_calls(&driver);
    let call_ids = stored
        .as_array()
        .expect("a failed program call is recorded")
        .iter()
        .map(|record| record["call_id"].clone())
        .collect::<Vec<_>>();
    assert_eq!(call_ids, vec![json!("program-failed")]);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The model runs three programs in one reply, each retrying the same failing read six
/// times, and their reads fail in turn.
/// *Assert*: Each program counts the failures of the programs before it in the reply, so they make
/// six failing reads in all instead of nine, and Core completes the turn with
/// `repeated_tool_failure`.
///
#[test]
fn parallel_programs_count_each_others_failures() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-parallel-programs");

    // Do
    let ended = driver.programs(
        &completion_id,
        &[
            ("program-1", RETRY_LOOP),
            ("program-2", RETRY_LOOP),
            ("program-3", RETRY_LOOP),
        ],
    );

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 6);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: Three programs, one per reply, each read a different missing file.
/// *Assert*: A call with other arguments is a different call, so Core asks the model again after
/// each, and keeps only the two newest program records the count read.
///
#[test]
fn a_program_call_with_other_arguments_does_not_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let mut completion_id = driver.start("turn-other-paths");

    // Do
    for attempt in 1..=3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &reads(&[&format!("notes-{attempt}.txt")]),
            )
            .next_completion();
    }

    // Assert
    let call_ids = stored_program_calls(&driver)
        .as_array()
        .expect("the newest failing programs are kept")
        .iter()
        .map(|record| record["call_id"].clone())
        .collect::<Vec<_>>();
    assert_eq!(call_ids, vec![json!("program-2"), json!("program-3")]);
}

///
/// *Prepare*: A session that allows three identical tool failures, whose reads fail with a
/// different error each time.
/// *Do*: Three programs, one per reply, each read the same missing file.
/// *Assert*: A failure read back differently is a different failure, so Core asks the model
/// again after the third.
///
#[test]
fn a_program_call_with_another_error_does_not_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    driver.errors_differ = true;
    let mut completion_id = driver.start("turn-other-errors");

    // Do
    for attempt in 1..3 {
        completion_id = driver
            .program(
                &completion_id,
                &format!("program-{attempt}"),
                &read_once(attempt),
            )
            .next_completion();
    }
    let ended = driver.program(&completion_id, "program-3", &read_once(3));

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: In one reply, a program reads `notes-1.txt` once, and a second program reads
/// `notes-2.txt` twice, then `notes-3.txt`.
/// *Assert*: The first program's failure differs, so it does not count toward the second's:
/// every read runs and Core asks the model again.
///
#[test]
fn an_earlier_program_with_another_failure_does_not_count_toward_a_sibling() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-different-siblings");

    // Do
    let ended = driver.programs(
        &completion_id,
        &[
            ("program-1", &reads(&["notes-1.txt"])),
            (
                "program-2",
                &reads(&["notes-2.txt", "notes-2.txt", "notes-3.txt"]),
            ),
        ],
    );

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 4);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: One reply runs a retrying program, a direct read of the same file, then the same
/// retrying program again.
/// *Assert*: A direct failure never matches a program's, so the second program does not count the
/// first program's reads: it makes its own three, the first stops at the limit, and Core completes
/// the turn with `repeated_tool_failure`.
///
#[test]
fn a_direct_call_between_two_programs_ends_the_siblings_run() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-direct-between-programs");

    // Do
    let ended = driver.reply(
        &completion_id,
        &[
            Call::Program("program-1", RETRY_LOOP),
            Call::Direct("direct"),
            Call::Program("program-2", RETRY_LOOP),
        ],
    );

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 7);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: In one reply, a program retries a failing read, then a second program reads another
/// missing file.
/// *Assert*: The first program stops at the limit, so Core completes the turn even though the
/// newest failure differs.
///
#[test]
fn a_program_stopped_at_the_limit_ends_the_turn_whatever_follows_it() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-stopped-then-other");

    // Do
    let ended = driver.programs(
        &completion_id,
        &[
            ("program-1", RETRY_LOOP),
            ("program-2", &reads(&["other.txt"])),
        ],
    );

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 4);
}

///
/// *Prepare*: A session that allows three identical tool failures, in which reads of `ok.txt`
/// succeed.
/// *Do*: The model sends the same program three times: it reads `ok.txt`, reads the missing
/// `notes.txt` and catches the failure, then throws.
/// *Assert*: The failed `run_typescript` call still counts as itself, so the third stops the turn.
///
#[test]
fn identical_failing_programs_stop_after_an_inner_success() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let source = "async function main() { await tools.file_system.read_file({ path: 'ok.txt' }); try { await tools.file_system.read_file({ path: 'notes.txt' }); } catch (error) {} throw new Error('parse failed'); }";
    let mut completion_id = driver.start("turn-success-then-failure");

    // Do
    for attempt in 1..3 {
        completion_id = driver
            .program(&completion_id, &format!("program-{attempt}"), source)
            .next_completion();
    }
    let ended = driver.program(&completion_id, "program-3", source);

    // Assert
    assert_eq!(ended, stopped());
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: A program loops twice over two failing reads of `notes.txt` and a successful read of
/// `ok.txt`.
/// *Assert*: Each success ends the run, so every read runs and Core asks the model again.
///
#[test]
fn a_success_between_failures_restarts_a_programs_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-fail-fail-success");

    // Do
    let ended = driver.program(
        &completion_id,
        "program",
        &reads(&[
            "notes.txt",
            "notes.txt",
            "ok.txt",
            "notes.txt",
            "notes.txt",
            "ok.txt",
        ]),
    );

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 6);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The model runs two programs in one reply, each retrying the same failing read six times.
/// *Assert*: Their reads interleave, and each program counts the failures of the one before it at
/// each call, so the reply makes five failing reads instead of six before both stop, and Core
/// completes the turn with `repeated_tool_failure`.
///
#[test]
fn two_programs_in_one_reply_share_the_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-two-programs");

    // Do
    let ended = driver.programs(
        &completion_id,
        &[("program-1", RETRY_LOOP), ("program-2", RETRY_LOOP)],
    );

    // Assert
    assert_eq!(ended, stopped());
    assert_eq!(driver.tool_actions, 5);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: The user steers the turn while a retrying program makes its third failing read, then the
/// model's next program reads `ok.txt`.
/// *Assert*: Core asks the model again instead of stopping and clears the program's stop, so it
/// asks again after the successful read.
///
#[test]
fn steering_clears_a_program_stopped_at_the_limit() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    driver.steer_on_read = Some(3);
    let completion_id = driver.start("turn-steered-program");
    let completion_id = driver
        .program(&completion_id, "program-1", RETRY_LOOP)
        .next_completion();
    assert_eq!(driver.tool_actions, 3);
    let stored = stored_program_calls(&driver);
    assert_eq!(stored[0]["call_id"], "program-1");
    assert!(stored[0].get("stopped").is_none(), "{stored}");

    // Do
    let ended = driver.program(&completion_id, "program-2", &reads(&["ok.txt"]));

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
}

///
/// *Prepare*: A session that allows three identical tool failures, in which a program's two reads
/// of `notes.txt` failed.
/// *Do*: The next program reads `ok.txt`, then `notes.txt` twice.
/// *Assert*: The successful read ends the run, so the first program's failures do not count: every
/// read runs and Core asks the model again.
///
#[test]
fn an_inner_success_ends_the_run_across_programs() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-success-between-programs");
    let completion_id = driver
        .program(
            &completion_id,
            "program-1",
            &reads(&["notes.txt", "notes.txt"]),
        )
        .next_completion();

    // Do
    let ended = driver.program(
        &completion_id,
        "program-2",
        &reads(&["ok.txt", "notes.txt", "notes.txt"]),
    );

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 5);
}

///
/// *Prepare*: A session that allows three identical tool failures, whose failed reads return the
/// same error with a different attachment each time.
/// *Do*: The model runs a program that retries the same failing read six times.
/// *Assert*: The model reads each failure differently, so none repeats: every read runs and Core
/// asks the model again.
///
#[test]
fn a_program_call_with_other_content_does_not_count() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    driver.contents_differ = true;
    let completion_id = driver.start("turn-other-content");

    // Do
    let ended = driver.program(&completion_id, "program", RETRY_LOOP);

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 6);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: In one reply, a program reads the missing `notes.txt` twice, and a second program reads
/// `ok.txt`, then `notes.txt` twice.
/// *Assert*: The second program's success ends its run, so the first program's failures do not
/// count toward it: every read runs and Core asks the model again.
///
#[test]
fn an_inner_success_ends_the_run_across_sibling_programs() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-success-between-siblings");

    // Do
    let ended = driver.programs(
        &completion_id,
        &[
            ("program-1", &reads(&["notes.txt", "notes.txt"])),
            ("program-2", &reads(&["ok.txt", "notes.txt", "notes.txt"])),
        ],
    );

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 5);
}

///
/// *Prepare*: A session that allows three identical tool failures.
/// *Do*: In one reply, a program reads the missing `notes.txt`, a second program reads `ok.txt`
/// then `notes.txt`, and a third program sleeps twice, reads `notes.txt`, then `other.txt`.
/// *Assert*: The second program's success ends the run before the first program's failure, so the
/// third program counts two failures, not three, and makes its last read: Core asks the model
/// again.
///
#[test]
fn a_sibling_with_an_earlier_success_ends_the_run_for_later_siblings() {
    // Prepare
    let mut driver = Driver::new(Some(LIMIT));
    let completion_id = driver.start("turn-success-in-middle-sibling");
    // The sleeps let both earlier programs finish before the third one reads.
    let third = "async function main() { await tools.self.sleep({ seconds: 1 }); await tools.self.sleep({ seconds: 1 }); try { await tools.file_system.read_file({ path: 'notes.txt' }); } catch (error) {} try { await tools.file_system.read_file({ path: 'other.txt' }); } catch (error) {} return 'done'; }";

    // Do
    let ended = driver.programs(
        &completion_id,
        &[
            ("program-1", &reads(&["notes.txt"])),
            ("program-2", &reads(&["ok.txt", "notes.txt"])),
            ("program-3", third),
        ],
    );

    // Assert
    assert!(matches!(ended, Ended::AskedAgain(_)), "{ended:?}");
    assert_eq!(driver.tool_actions, 5);
}
