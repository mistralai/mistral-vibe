use super::*;

const POST_LLM: &str = "test-hook-0-PostLlmCall";

fn post_llm_config() -> HarnessConfig {
    let mut config = automatic_compaction_config();
    add_always_hook(&mut config, HookPoint::PostLlmCall);
    config
}

/// A reply's `usage` reporting `input` tokens read and `output` written.
fn usage(input: u64, output: u64) -> Value {
    json!({
        "input_tokens": input,
        "output_tokens": output,
        "total_tokens": input + output,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    })
}

/// Replies `text` to `completion` with `usage`. Checks that the `post_llm_call` hook is
/// dispatched, and returns the context it reads.
fn post_llm_context(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
    text: &str,
    usage: Value,
) -> Value {
    let mut candidate = text_candidate(text);
    candidate["usage"] = usage.clone();
    let mut reply = text_completion(completion, text);
    reply["result"]["usage"] = usage;
    let post_llm = runtime
        .apply(
            reply,
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &[POST_LLM],
                json!({"candidate": candidate}),
            )),
        )
        .only_action();
    post_llm["input"]["context"].clone()
}

/// The categories of a hook's context, as `(id, tokens)` pairs, checking that
/// they sum to its tokens.
fn categories(context: &Value) -> Vec<(String, u64)> {
    let categories: Vec<(String, u64)> = context["categories"]
        .as_array()
        .expect("the context has categories")
        .iter()
        .map(|category| {
            (
                category["id"]
                    .as_str()
                    .expect("a category has an ID")
                    .to_string(),
                category["tokens"].as_u64().expect("a category has tokens"),
            )
        })
        .collect();
    assert_eq!(
        categories.iter().map(|(_, tokens)| tokens).sum::<u64>(),
        context["tokens"].as_u64().expect("the context has tokens"),
        "{context}"
    );
    categories
}

fn ids(categories: &[(String, u64)]) -> Vec<&str> {
    categories.iter().map(|(id, _)| id.as_str()).collect()
}

fn tokens_of(categories: &[(String, u64)], id: &str) -> u64 {
    categories
        .iter()
        .find(|(category, _)| category == id)
        .map_or(0, |(_, tokens)| *tokens)
}

///
/// *Prepare*: Automatic compaction at 40,000 tokens; post-LLM and post-agent hooks.
/// *Do*: Run a turn whose reply reports 1,200 input and 30 output tokens.
/// *Assert*: Both hooks read the reply's input plus output against the window and the
/// threshold, split by category so the categories sum to it.
///
#[test]
fn hooks_reading_a_reply_read_how_full_the_context_is() {
    // Prepare
    let turn_id = "turn-hook-context";
    let mut config = automatic_compaction_config();
    add_always_hook(&mut config, HookPoint::PostLlmCall);
    add_always_hook(&mut config, HookPoint::PostAgentTurn);
    let mut runtime = SynchronousRuntime::new(config);
    let mut candidate = text_candidate("about 3%");
    candidate["usage"] = usage(1_200, 30);

    // Do
    let completion = runtime.start_turn(turn_id, "how full is my context?");
    let mut reply = text_completion(&completion, "about 3%");
    reply["result"]["usage"] = usage(1_200, 30);
    let post_llm = runtime
        .apply(
            reply,
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &[POST_LLM],
                json!({"candidate": candidate}),
            )),
        )
        .only_action();
    let post_agent = runtime
        .apply(
            hook_completed(
                &post_llm,
                "post_llm_call",
                json!({"type": "accept", "acceptance": {"type": "candidate"}}),
            ),
            running(turn_id).dispatch(hook_call(
                "post_agent_turn",
                &["test-hook-1-PostAgentTurn"],
                json!({"candidate": candidate}),
            )),
        )
        .only_action();
    runtime.apply(
        hook_completed(
            &post_agent,
            "post_agent_turn",
            json!({"type": "accept", "acceptance": {"type": "candidate"}}),
        ),
        completed(turn_id, vec![json!({"type": "text", "text": "about 3%"})])
            .observe(json!({
                "type": "assistant_message_committed",
                "turn_id": turn_id,
                "action_id": action_id(&completion),
                "candidate": candidate,
            }))
            .observe(turn_completed(turn_id, "about 3%")),
    );

    // Assert
    let after = &post_llm["input"]["context"];
    assert_eq!(after["tokens"], 1_230);
    assert_eq!(after["context_window"], 40_001);
    assert_eq!(after["compaction_threshold"], 40_000);
    assert_eq!(ids(&categories(after)), ["system", "tools", "conversation"]);
    assert_eq!(post_agent["input"]["context"], *after);
}

/// The context the `post_llm_call` hook reads of a first reply reporting `usage`.
fn first_reply_context(usage: Value) -> Value {
    let turn_id = "turn-hook-context-split";
    let mut runtime = SynchronousRuntime::new(post_llm_config());
    let completion = runtime.start_turn(turn_id, "how full is my context?");
    post_llm_context(&mut runtime, turn_id, &completion, "about 3%", usage)
}

///
/// *Prepare*: A post-LLM hook.
/// *Do*: Run the same turn three times, its reply reporting 1,200 input tokens and 30
/// output tokens, 1,200 and none, and 2,400 and none.
/// *Assert*: The output tokens all go to the conversation; the input tokens split in
/// proportion to what fills the request, so twice the input reads about twice each
/// category.
///
#[test]
fn the_input_splits_by_category_and_the_output_is_conversation() {
    // Do
    let with_output = categories(&first_reply_context(usage(1_200, 30)));
    let input = categories(&first_reply_context(usage(1_200, 0)));
    let double = categories(&first_reply_context(usage(2_400, 0)));

    // Assert
    assert_eq!(ids(&input), ["system", "tools", "conversation"]);
    for (id, tokens) in &input {
        let output = if id == "conversation" { 30 } else { 0 };
        assert_eq!(tokens_of(&with_output, id), tokens + output, "{id}");
        let doubled = tokens_of(&double, id);
        assert!(doubled.abs_diff(2 * tokens) <= 2, "{id}: {doubled}");
    }
}

///
/// *Prepare*: A post-LLM hook; a model whose reply reports usage with no input tokens.
/// *Do*: Run a turn.
/// *Assert*: The hook reads the window and the threshold, but no size and no
/// categories, as the Session's context size reads none for that reply.
///
#[test]
fn a_reply_reporting_no_input_gives_the_hook_no_size() {
    // Prepare
    let turn_id = "turn-hook-context-no-input";
    let mut runtime = SynchronousRuntime::new(post_llm_config());

    // Do
    let completion = runtime.start_turn(turn_id, "hello");
    let context = post_llm_context(&mut runtime, turn_id, &completion, "done", usage(0, 20));

    // Assert
    assert_eq!(
        context,
        json!({"context_window": 40_001, "compaction_threshold": 40_000})
    );
}

///
/// *Prepare*: A post-LLM hook in a Session whose automatic compaction is off.
/// *Do*: Run a turn whose reply reports usage.
/// *Assert*: The hook reads the size and the window, and no threshold.
///
#[test]
fn without_automatic_compaction_the_hook_reads_no_threshold() {
    // Prepare
    let turn_id = "turn-hook-context-no-compaction";
    let mut config = config();
    add_always_hook(&mut config, HookPoint::PostLlmCall);
    let mut runtime = SynchronousRuntime::new(config);

    // Do
    let completion = runtime.start_turn(turn_id, "hello");
    let context = post_llm_context(&mut runtime, turn_id, &completion, "done", usage(1_200, 30));

    // Assert
    assert_eq!(context["tokens"], 1_230);
    assert!(context["context_window"].as_u64().is_some(), "{context}");
    assert!(context.get("compaction_threshold").is_none(), "{context}");
}

/// The context the `post_llm_call` hook reads of the reply after a call to `tool`, which
/// returned `result`, with `context_message` sent while it ran. The reply reports the
/// request at Core's estimate, so each category reads about its own size.
fn post_llm_context_after_a_tool(
    config: HarnessConfig,
    tool: (&str, Value, Value),
    result: &str,
    context_message: Option<&str>,
) -> Value {
    let turn_id = "turn-hook-context-tool";
    let (name, arguments, runtime_action) = tool;
    let mut runtime = SynchronousRuntime::new(config.clone());
    let completion = runtime.start_turn(turn_id, "go on");
    let calls = vec![tool_call("ctx-tool", name, arguments)];
    let post_llm = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &[POST_LLM],
                json!({"candidate": tool_calls_candidate(&calls)}),
            )),
        )
        .only_action();
    let tool = runtime
        .apply(
            hook_completed(
                &post_llm,
                "post_llm_call",
                json!({"type": "accept", "acceptance": {"type": "candidate"}}),
            ),
            running(turn_id)
                .dispatch(runtime_action)
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, "ctx-tool")),
        )
        .only_action();
    if let Some(text) = context_message {
        runtime.apply(
            json!({"type": "context_message", "content": [{"type": "text", "text": text}]}),
            running(turn_id).keep(&tool),
        );
    }
    let result = text_tool_success(&tool, result);
    let completion = runtime
        .apply(
            result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                // The command sending the context message took one more step of Host time.
                .observe_completed_tool_result(
                    &tool,
                    &result,
                    1 + u64::from(context_message.is_some()),
                ),
        )
        .only_action();
    let estimate = agent_request_estimate(&runtime.checkpoint_value(), config);
    post_llm_context(
        &mut runtime,
        turn_id,
        &completion,
        "done",
        usage(estimate, 0),
    )
}

///
/// *Prepare*: A post-LLM hook; a turn whose model calls a tool.
/// *Do*: Send a context message that quotes the compaction summary's tag while the tool
/// runs, return its result, and reply.
/// *Assert*: The hook reads the message as conversation: only the message a compaction
/// leaves in place of the history counts as its summary.
///
#[test]
fn a_context_message_quoting_the_summary_tag_reads_as_conversation() {
    // Prepare
    let context = format!(
        "the log shows <compaction_summary> {}",
        "0123456789abcdef".repeat(250)
    );

    // Do
    let read = post_llm_context_after_a_tool(
        post_llm_config(),
        (
            "read_file",
            json!({"path": "a.txt"}),
            runtime_tool("file_system.read_file", json!({"path": "a.txt"})),
        ),
        "a contents",
        Some(&context),
    );

    // Assert
    let categories = categories(&read);
    assert_eq!(
        ids(&categories),
        ["system", "tools", "tool_results", "conversation"]
    );
    let context_tokens = context.len() as u64 / 4;
    let conversation = tokens_of(&categories, "conversation");
    assert!(
        conversation >= context_tokens,
        "the conversation reads {conversation} tokens"
    );
}

/// The text of the message a compaction holds its summary in, word for word, around
/// about 1,000 tokens.
fn summary_message_text() -> String {
    format!(
        "</previous_user_messages>\n\nHere is a summary of what has happened so far:\n\n\
         <compaction_summary>\n{}\n</compaction_summary>",
        "0123456789abcdef".repeat(250)
    )
}

///
/// *Prepare*: A post-LLM hook; a turn whose model calls a tool.
/// *Do*: Send a context message holding a compaction summary's message word for word
/// while the tool runs, return its result, and reply.
/// *Assert*: The hook reads the message as conversation: a Runtime's context is never
/// the summary.
///
#[test]
fn a_context_message_holding_a_whole_summary_reads_as_conversation() {
    // Do
    let read = post_llm_context_after_a_tool(
        post_llm_config(),
        (
            "read_file",
            json!({"path": "a.txt"}),
            runtime_tool("file_system.read_file", json!({"path": "a.txt"})),
        ),
        "a contents",
        Some(&summary_message_text()),
    );

    // Assert
    assert_eq!(
        ids(&categories(&read)),
        ["system", "tools", "tool_results", "conversation"]
    );
}

///
/// *Prepare*: A post-LLM hook.
/// *Do*: Retry a turn's first reply with feedback holding a compaction summary's
/// message word for word, and reply again.
/// *Assert*: The hook reads the feedback as conversation: only the message a
/// compaction leaves in place of the history is its summary.
///
#[test]
fn retry_feedback_holding_a_whole_summary_reads_as_conversation() {
    // Prepare
    let turn_id = "turn-hook-context-retry";
    let mut runtime = SynchronousRuntime::new(post_llm_config());
    let completion = runtime.start_turn(turn_id, "write the report");
    let mut first = text_candidate("draft");
    first["usage"] = usage(1_200, 0);
    let mut reply = text_completion(&completion, "draft");
    reply["result"]["usage"] = usage(1_200, 0);
    let held = runtime
        .apply(
            reply,
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &[POST_LLM],
                json!({"candidate": first}),
            )),
        )
        .only_action();

    // Do
    let retried =
        runtime
            .apply(
                hook_completed(
                    &held,
                    "post_llm_call",
                    json!({
                        "type": "retry",
                        "feedback": [{"type": "text", "text": summary_message_text()}],
                    }),
                ),
                running(turn_id).dispatch(llm_call(1)).observe(
                    agent_completion_candidate_discarded(turn_id, &completion, "retry"),
                ),
            )
            .only_action();
    let read = post_llm_context(&mut runtime, turn_id, &retried, "report", usage(2_400, 0));

    // Assert
    assert_eq!(ids(&categories(&read)), ["system", "tools", "conversation"]);
}

///
/// *Prepare*: A post-LLM hook.
/// *Do*: Start a turn whose prompt is pasted from a compaction summary, word for word,
/// and reply.
/// *Assert*: The hook reads the prompt as conversation: a summary counts only when Core
/// put it there.
///
#[test]
fn a_prompt_pasted_from_a_summary_reads_as_conversation() {
    // Prepare
    let turn_id = "turn-hook-context-pasted";
    let mut runtime = SynchronousRuntime::new(post_llm_config());
    let prompt = summary_message_text();

    // Do
    let completion = runtime.start_turn(turn_id, &prompt);
    let read = post_llm_context(&mut runtime, turn_id, &completion, "ok", usage(1_200, 0));

    // Assert
    let categories = categories(&read);
    assert_eq!(ids(&categories), ["system", "tools", "conversation"]);
}

///
/// *Prepare*: Skills enabled with one skill, and a post-LLM hook.
/// *Do*: Let the model load the skill, return its instructions, and reply.
/// *Assert*: The hook reads the loaded instructions as skills, and the skill catalog in
/// the system prompt as system.
///
#[test]
fn loaded_skill_instructions_read_as_skills() {
    // Prepare
    let mut value = serde_json::to_value(post_llm_config()).expect("config serializes");
    value["settings"]["tools"]["skills"] = json!({"mode": "enabled"});
    value["capabilities"]["skills"] = json!([{
        "name": "review",
        "description": "Review code",
        "path": "/skills/review/SKILL.md",
    }]);
    let config = serde_json::from_value(value).expect("config deserializes");
    let instructions = format!("Review instructions. {}", "0123456789abcdef".repeat(250));

    // Do
    let read = post_llm_context_after_a_tool(
        config,
        (
            "skill",
            json!({"name": "review"}),
            runtime_tool("skill.read", json!({"name": "review"})),
        ),
        &instructions,
        None,
    );

    // Assert
    let categories = categories(&read);
    assert_eq!(
        ids(&categories),
        ["system", "tools", "skills", "conversation"]
    );
    let instruction_tokens = instructions.len() as u64 / 4;
    let skills = tokens_of(&categories, "skills");
    assert!(
        (instruction_tokens..instruction_tokens + 40).contains(&skills),
        "the skill reads {skills} tokens"
    );
}

///
/// *Prepare*: Skills disabled, a caller's own direct tool named `skill`, and a
/// post-LLM hook.
/// *Do*: Let the model call that tool, return about 1,000 tokens, and reply.
/// *Assert*: The hook reads the result as tool results: `skill` names a skill only
/// while skills are on.
///
#[test]
fn a_callers_skill_tool_reads_as_tool_results_while_skills_are_disabled() {
    // Prepare
    let mut value = serde_json::to_value(post_llm_config()).expect("config serializes");
    value["settings"]["tools"]["skills"] = json!({"mode": "disabled"});
    value["capabilities"]["tool_groups"] = json!([{
        "name": "notes",
        "tools": [{
            "name": "skill",
            "description": "Rate a skill.",
            "input_schema": {"type": "object"},
            "exposure": "direct",
        }],
    }]);
    let config = serde_json::from_value(value).expect("config deserializes");
    let result = format!("Rated. {}", "0123456789abcdef".repeat(250));

    // Do
    let read = post_llm_context_after_a_tool(
        config,
        (
            "skill",
            json!({"name": "rust"}),
            json!({
                "type": "provided_tool_call",
                "call": {
                    "type": "provided",
                    "group_name": "notes",
                    "tool_name": "skill",
                    "arguments": {"name": "rust"},
                },
            }),
        ),
        &result,
        None,
    );

    // Assert
    assert_eq!(
        ids(&categories(&read)),
        ["system", "tools", "tool_results", "conversation"]
    );
}

///
/// *Prepare*: A post-LLM hook in a Session without tools: no file system, command
/// environment, programs or subagents.
/// *Do*: Run a turn whose reply reports usage.
/// *Assert*: The hook reads no tool definitions, as the request carries none.
///
#[test]
fn a_session_without_tools_reads_no_tool_definitions() {
    // Prepare
    let turn_id = "turn-hook-context-no-tools";
    let mut value = serde_json::to_value(post_llm_config()).expect("config serializes");
    let tools = &mut value["settings"]["tools"];
    tools["file_system"] = json!({"mode": "disabled"});
    tools["command_environment"] = json!({"mode": "disabled"});
    tools["bash_timeout"] = Value::Null;
    tools["programmatic"]["mode"] = json!("disabled");
    tools["subagents"] = json!({"mode": "disabled"});
    let mut runtime =
        SynchronousRuntime::new(serde_json::from_value(value).expect("config deserializes"));

    // Do
    let completion = runtime
        .apply(
            user_message(turn_id, "hello", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "hello")),
        )
        .only_action();
    let read = post_llm_context(&mut runtime, turn_id, &completion, "done", usage(1_200, 30));

    // Assert
    assert_eq!(runtime.last_model_request().1, [] as [Value; 0]);
    assert_eq!(ids(&categories(&read)), ["system", "conversation"]);
}

///
/// *Prepare*: A post-LLM hook.
/// *Do*: Set about 1,000 tokens of instructions for a key, start a turn, and reply,
/// reporting the request at Core's estimate.
/// *Assert*: The hook reads the note that delivers them as system, as standing
/// instructions, not as conversation.
///
#[test]
fn instructions_read_as_system() {
    // Prepare
    let turn_id = "turn-hook-context-instructions";
    let config = post_llm_config();
    let mut runtime = SynchronousRuntime::new(config.clone());
    let instructions = format!("Repository: acme/web {}", "0123456789abcdef".repeat(250));

    // Do
    runtime.apply(
        json!({"type": "instructions_upsert", "key": "repository", "content": instructions}),
        idle(),
    );
    let completion = runtime
        .apply(
            user_message(turn_id, "what next?", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "what next?")),
        )
        .only_action();
    let estimate = agent_request_estimate(&runtime.checkpoint_value(), config);
    let read = post_llm_context(
        &mut runtime,
        turn_id,
        &completion,
        "done",
        usage(estimate, 0),
    );

    // Assert
    let categories = categories(&read);
    let instruction_tokens = instructions.len() as u64 / 4;
    let system = tokens_of(&categories, "system");
    assert!(
        system >= instruction_tokens,
        "the system reads {system} tokens"
    );
    let conversation = tokens_of(&categories, "conversation");
    assert!(
        conversation < 40,
        "the conversation reads {conversation} tokens"
    );
}

///
/// *Prepare*: Automatic compaction at 40,000 tokens with about 45,000 tokens of history,
/// and a post-LLM hook.
/// *Do*: Start a turn, complete the compaction that runs before its first call, and reply.
/// *Assert*: The hook reads the summary the compaction left as compaction summary.
///
#[test]
fn a_reply_after_a_compaction_reads_its_summary() {
    // Prepare
    let turn_id = "turn-hook-context-compacted";
    let config = post_llm_config();
    let mut runtime = SynchronousRuntime::new_with_history(
        config.clone(),
        vec![
            Message::user_text(format!("old request {}", "0123456789abcdef".repeat(11_250))),
            assistant_text("old answer"),
        ],
    );
    let summary = format!("read a.txt {}", "0123456789abcdef".repeat(250));

    // Do
    let compaction = runtime
        .apply(
            user_message(turn_id, "read a.txt", "queue"),
            running(turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(turn_id, "read a.txt")),
        )
        .only_action();
    let completion = runtime
        .apply(
            summary_completion(&compaction, &summary),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(turn_id, &compaction, &summary)),
        )
        .only_action();
    let estimate = agent_request_estimate(&runtime.checkpoint_value(), config);
    let read = post_llm_context(
        &mut runtime,
        turn_id,
        &completion,
        "done",
        usage(estimate, 0),
    );

    // Assert
    let categories = categories(&read);
    assert_eq!(
        ids(&categories),
        ["system", "tools", "compaction_summary", "conversation"]
    );
    let summary_tokens = summary.len() as u64 / 4;
    let compacted = tokens_of(&categories, "compaction_summary");
    // The summary's message also holds the tags and the sentence around it.
    assert!(
        (summary_tokens..summary_tokens + 80).contains(&compacted),
        "the summary reads {compacted} tokens"
    );
}

///
/// *Prepare*: A post-LLM hook, and a first request large enough to need compaction, which
/// carries it before the summary.
/// *Do*: Complete the compaction, have the provider reject the request after it, then reply
/// to the next turn.
/// *Assert*: The next turn's hook still reads the summary as compaction summary: the note
/// that replaced the carried request does not hide it.
///
#[test]
fn a_reply_after_a_rejected_request_reads_the_summary_before_it() {
    // Prepare
    let rejected_turn_id = "turn-hook-context-rejected";
    let next_turn_id = "turn-hook-context-after-rejection";
    let request = large_text("original direction");
    let mut runtime = SynchronousRuntime::new(post_llm_config());
    let compaction = runtime
        .apply(
            user_message(rejected_turn_id, &request, "queue"),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(rejected_turn_id, &request)),
        )
        .only_action();

    // Do
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    rejected_turn_id,
                    &compaction,
                    "the earlier work",
                )),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();
    runtime.apply(
        rejection,
        failed(rejected_turn_id, error.clone())
            .observe(failed_candidate(rejected_turn_id, &rejected, error.clone()))
            .observe(turn_failed(rejected_turn_id, error)),
    );
    let completion = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();
    let read = post_llm_context(
        &mut runtime,
        next_turn_id,
        &completion,
        "hello",
        usage(1_000, 0),
    );

    // Assert
    let texts: Vec<&str> = action_messages(&completion)
        .iter()
        .filter_map(message_text)
        .collect();
    let note = texts
        .iter()
        .position(|text| *text == super::super::turn_lifecycle::REJECTED_INPUT_NOTE);
    let summary = texts
        .iter()
        .position(|text| text.contains("<compaction_summary>"));
    assert!(
        note.is_some() && note < summary,
        "the note stands where the request was carried, before the summary: {texts:?}"
    );
    assert_eq!(
        ids(&categories(&read)),
        ["system", "tools", "compaction_summary", "conversation"]
    );
}
