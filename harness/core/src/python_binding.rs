use std::sync::Arc;

use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde::Deserialize;
use serde::Serialize;

use crate::core::RestoreError;
use crate::engine::HarnessEngine;
use crate::engine::SHARED_ENGINE;
use crate::engine::SessionHandle;

create_exception!(
    _native,
    InvalidConfigurationError,
    PyValueError,
    "Core refused the configuration; `field` names the offending field."
);

create_exception!(
    _native,
    ContextDoesNotFitError,
    PyValueError,
    "The Session's context cannot move to the model facts or the compaction model window \
     named by `field`."
);

#[pyclass(name = "HarnessSession")]
pub(crate) struct PyHarnessSession {
    engine: Arc<HarnessEngine>,
    handle: Option<SessionHandle>,
}

#[pymethods]
impl PyHarnessSession {
    /// Creates a Session. `token_usage_json`, when given, is the Session's
    /// committed token usage so far; Core counts later replies on top of it.
    #[staticmethod]
    #[pyo3(signature = (config_json, initial_history_json, conversation_json = None, token_usage_json = None))]
    fn create(
        py: Python<'_>,
        config_json: &str,
        initial_history_json: &str,
        conversation_json: Option<&str>,
        token_usage_json: Option<&str>,
    ) -> PyResult<Self> {
        let engine = Arc::clone(&SHARED_ENGINE);
        let config_value = config_json.to_string();
        let initial_history_value = initial_history_json.to_string();
        let conversation_value = conversation_json.map(str::to_owned);
        let token_usage_value = token_usage_json.map(str::to_owned);
        let handle = py
            .detach({
                let engine = Arc::clone(&engine);
                move || {
                    let config = decode_json(&config_value, "harness config")?;
                    let initial_history = decode_json(&initial_history_value, "initial history")?;
                    let conversation = conversation_value
                        .as_deref()
                        .map(|value| decode_json(value, "conversation seed"))
                        .transpose()?;
                    let token_usage = token_usage_value
                        .as_deref()
                        .map(|value| decode_json(value, "token usage"))
                        .transpose()?;
                    engine.create_with_conversation(
                        config,
                        initial_history,
                        conversation,
                        token_usage,
                    )
                }
            })
            .map_err(|error| session_error(py, error))?;
        Ok(Self {
            engine,
            handle: Some(handle),
        })
    }

    /// Restores a checkpoint under `config_json`. `moved_from_json`, when given,
    /// holds the context settings (`settings.context`) of the configuration the
    /// checkpoint was taken under: the Session first moves from them by the rule
    /// a reconfiguration applies, which reads nothing else of that configuration.
    #[staticmethod]
    #[pyo3(signature = (config_json, checkpoint_json, resume_input_id = 0, moved_from_json = None))]
    fn restore(
        py: Python<'_>,
        config_json: &str,
        checkpoint_json: &str,
        resume_input_id: u64,
        moved_from_json: Option<&str>,
    ) -> PyResult<Self> {
        let engine = Arc::clone(&SHARED_ENGINE);
        let config_value = config_json.to_string();
        let checkpoint_value = checkpoint_json.to_string();
        let moved_from_value = moved_from_json.map(str::to_string);
        let handle = py
            .detach({
                let engine = Arc::clone(&engine);
                move || {
                    let config = decode_json(&config_value, "harness config")?;
                    let checkpoint = crate::core::Checkpoint::load(&checkpoint_value)?;
                    let moved_from = moved_from_value
                        .as_deref()
                        .map(|value| decode_json(value, "moved-from context settings"))
                        .transpose()?;
                    engine.restore(config, checkpoint, resume_input_id, moved_from)
                }
            })
            .map_err(|error| session_error(py, error))?;
        Ok(Self {
            engine,
            handle: Some(handle),
        })
    }

    fn apply(&self, py: Python<'_>, input_json: &str) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        let value = input_json.to_string();
        py.detach(move || {
            let input = decode_json(&value, "harness input")?;
            let result = engine.apply(handle, input)?;
            encode_json(&result)
        })
        .map_err(PyValueError::new_err)
    }

    fn inspect(&self, py: Python<'_>) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || {
            let inspection = engine.inspect(handle)?;
            encode_json(&inspection)
        })
        .map_err(PyValueError::new_err)
    }

    fn checkpoint(&self, py: Python<'_>) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || engine.checkpoint(handle)?.save())
            .map_err(PyValueError::new_err)
    }

    /// Returns active-turn user and context messages in commit order as JSON
    /// (excludes notifications; returns `[]` when idle).
    fn pending_model_input(&self, py: Python<'_>) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || {
            let messages = engine.pending_model_input(handle)?;
            encode_json(&messages)
        })
        .map_err(PyValueError::new_err)
    }

    fn export_conversation(&self, py: Python<'_>, context: &str) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        let context = context.to_owned();
        py.detach(move || {
            let conversation = engine.export_conversation(handle, &context)?;
            encode_json(&conversation)
        })
        .map_err(PyValueError::new_err)
    }

    fn rewind_conversation(&self, py: Python<'_>, cut: &str) -> PyResult<()> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        let cut = cut.to_owned();
        py.detach(move || engine.rewind_conversation(handle, &cut))
            .map_err(PyValueError::new_err)
    }

    /// The model-facing names of the tools this Session runs itself. A Runtime
    /// uses them to leave such a call out of history as soon as the model
    /// starts it, before Core sees the call.
    fn core_tool_names(&self, py: Python<'_>) -> PyResult<Vec<&'static str>> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || engine.core_tool_names(handle))
            .map_err(PyValueError::new_err)
    }

    /// Whether the model's tool list offers `search_tool_functions` under the
    /// Session's current tools. A Runtime records it on the Turn's end.
    fn offers_tool_discovery(&self, py: Python<'_>) -> PyResult<bool> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || engine.offers_tool_discovery(handle))
            .map_err(PyValueError::new_err)
    }

    /// The key of the tool each of `names` reaches as a top-level model call in
    /// this Session, as JSON, in order, or `None` for a name no top-level tool
    /// has. A Runtime uses it to name every tool a model call offers.
    fn direct_tool_keys(
        &self,
        py: Python<'_>,
        names: Vec<String>,
    ) -> PyResult<Vec<Option<String>>> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || -> Result<Vec<Option<String>>, String> {
            engine
                .direct_tool_keys(handle, &names)?
                .into_iter()
                .map(|key| key.map(|key| encode_json(&key)).transpose())
                .collect()
        })
        .map_err(PyValueError::new_err)
    }

    /// Replaces the bytes of each image in the conversation with a note, oldest first,
    /// keeping the newest `keep_latest`. Returns how many images it replaced.
    fn omit_older_images(&self, py: Python<'_>, keep_latest: usize) -> PyResult<usize> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || engine.omit_older_images(handle, keep_latest))
            .map_err(PyValueError::new_err)
    }

    /// How many images in the canonical conversation still hold their bytes.
    fn held_image_count(&self, py: Python<'_>) -> PyResult<usize> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || engine.held_image_count(handle))
            .map_err(PyValueError::new_err)
    }

    fn close(&mut self, py: Python<'_>) -> PyResult<()> {
        let Some(handle) = self.handle.take() else {
            return Ok(());
        };
        let engine = Arc::clone(&self.engine);
        py.detach(move || engine.close(handle))
            .map_err(PyValueError::new_err)
    }
}

impl PyHarnessSession {
    fn required_handle(&self) -> PyResult<SessionHandle> {
        self.handle
            .ok_or_else(|| PyValueError::new_err("Harness Session is closed"))
    }
}

impl Drop for PyHarnessSession {
    fn drop(&mut self) {
        if let Some(handle) = self.handle.take() {
            let _ = self.engine.close(handle);
        }
    }
}

/// The `checkpoint_version` of the saved checkpoint `checkpoint` when a newer
/// build saved it, in a version this build does not restore; `None` otherwise.
/// Stateless, so a Runtime can refuse such a checkpoint before it restores it.
#[pyfunction]
fn checkpoint_requires_newer_reader(py: Python<'_>, checkpoint: &str) -> Option<u64> {
    py.detach(|| crate::core::checkpoint_requires_newer_reader(checkpoint))
}

/// What the saved Runtime State in `value` says about the versions a build reads, as a tag and a
/// version: `"not_newer"` (neither is newer), `"newer_state"` (`state_version` is, with its
/// version), `"newer_checkpoint"` (the Core checkpoint is, with its version) or `"undecided"` (the
/// bytes are not a document this check can decide on, which the caller reads whole). Reads
/// `value` in bounded memory, in any field order.
#[pyfunction]
fn saved_versions_of_bytes(
    py: Python<'_>,
    value: Bound<'_, PyBytes>,
    newest_state_version: u64,
) -> (&'static str, u64) {
    let bytes = value.as_bytes();
    encode_saved_versions(py.detach(|| {
        crate::saved_versions::saved_versions(std::io::Cursor::new(bytes), newest_state_version)
    }))
}

/// ``saved_versions_of_bytes`` of the file at `path`, read twice from the file in bounded memory,
/// never into Python. An `OSError` when the file cannot be opened.
#[pyfunction]
fn saved_versions_in(
    py: Python<'_>,
    path: std::path::PathBuf,
    newest_state_version: u64,
) -> PyResult<(&'static str, u64)> {
    let versions = py.detach(|| {
        let file = std::fs::File::open(&path)?;
        Ok::<_, std::io::Error>(crate::saved_versions::saved_versions(
            std::io::BufReader::with_capacity(1024 * 1024, file),
            newest_state_version,
        ))
    })?;
    Ok(encode_saved_versions(versions))
}

fn encode_saved_versions(versions: crate::saved_versions::SavedVersions) -> (&'static str, u64) {
    use crate::saved_versions::SavedVersions;

    match versions {
        SavedVersions::NotNewer => ("not_newer", 0),
        SavedVersions::NewerState(version) => ("newer_state", version),
        SavedVersions::NewerCheckpoint(version) => ("newer_checkpoint", version),
        SavedVersions::Undecided => ("undecided", 0),
    }
}

pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<PyHarnessSession>()?;
    module.add(
        "InvalidConfigurationError",
        module.py().get_type::<InvalidConfigurationError>(),
    )?;
    module.add(
        "ContextDoesNotFitError",
        module.py().get_type::<ContextDoesNotFitError>(),
    )?;
    module.add_function(wrap_pyfunction!(hook_tool_catalog, module)?)?;
    module.add_function(wrap_pyfunction!(direct_tool_key, module)?)?;
    module.add_function(wrap_pyfunction!(process_tools_timeout_advice, module)?)?;
    module.add_function(wrap_pyfunction!(process_tools_shell_guidance, module)?)?;
    module.add_function(wrap_pyfunction!(restored_bash_call, module)?)?;
    module.add_function(wrap_pyfunction!(checkpoint_requires_newer_reader, module)?)?;
    module.add_function(wrap_pyfunction!(saved_versions_of_bytes, module)?)?;
    module.add_function(wrap_pyfunction!(saved_versions_in, module)?)?;
    module.add_function(wrap_pyfunction!(
        unmatched_permission_tool_patterns,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(validate_permission_pattern, module)?)?;
    module.add_function(wrap_pyfunction!(permission_tool_pattern_namespace, module)?)?;
    module.add_function(wrap_pyfunction!(provided_tool_permission_decision, module)?)?;
    module.add_function(wrap_pyfunction!(skipped_tool_result, module)?)?;
    module.add_function(wrap_pyfunction!(hook_failure_tool_result, module)?)?;
    module.add_function(wrap_pyfunction!(
        post_tool_call_result_inconsistency,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(hard_limited_tool_result, module)?)?;
    module.add_function(wrap_pyfunction!(
        provided_tool_hook_arguments_rejection,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(normalize_image, module)?)
}

/// The image `data` of media type `mime_type` within the limits Core keeps for
/// an inline image in history, as bytes and their media type: `data` and
/// `mime_type` themselves when the image already fits, a shrunk copy when it
/// does not, or `None` when it cannot be brought within them or is not a
/// valid image. See
/// `normalize_image_bytes` in Core.
#[pyfunction]
fn normalize_image<'py>(
    py: Python<'py>,
    data: Bound<'py, PyBytes>,
    mime_type: String,
) -> Option<(Bound<'py, PyBytes>, String)> {
    use crate::core::NormalizedImage;

    let bytes = data.as_bytes();
    match py.detach(|| crate::core::normalize_image_bytes(bytes)) {
        NormalizedImage::Unchanged => Some((data, mime_type)),
        NormalizedImage::Replaced { data, mime_type } => {
            Some((PyBytes::new(py, &data), mime_type.to_owned()))
        }
        NormalizedImage::Omitted | NormalizedImage::Invalid => None,
    }
}

#[pyfunction]
#[pyo3(signature = (pattern, *, arguments = false))]
fn validate_permission_pattern(pattern: &str, arguments: bool) -> PyResult<()> {
    crate::core::validate_permission_pattern(pattern, arguments).map_err(PyValueError::new_err)
}

/// The namespace that a permission rule's `tools` pattern names, or `None`;
/// see `permission_tool_pattern_namespace`. Raises `ValueError` for an
/// invalid glob.
#[pyfunction]
fn permission_tool_pattern_namespace(pattern: &str) -> PyResult<Option<String>> {
    crate::core::permission_tool_pattern_namespace(pattern).map_err(PyValueError::new_err)
}

/// The `tools` patterns of a permission policy that name a namespace of
/// `tool_ids` but match none of its tools; see `unmatched_tool_patterns` on
/// Core's permission policy. `policy_json` holds a Core permission policy.
#[pyfunction]
#[pyo3(signature = (policy_json, *, tool_ids, open_namespaces))]
fn unmatched_permission_tool_patterns(
    policy_json: &str,
    tool_ids: Vec<String>,
    open_namespaces: Vec<String>,
) -> PyResult<String> {
    let policy: crate::core::PermissionPolicy =
        decode_json(policy_json, "permission policy").map_err(PyValueError::new_err)?;
    encode_json(&crate::core::unmatched_permission_tool_patterns(
        &policy,
        &tool_ids,
        &open_namespaces,
    ))
    .map_err(PyValueError::new_err)
}

/// The decision, `"allow"`, `"deny"` or `"ask"`, of a Core permission policy
/// for one call of the provided tool `tool_id`; see
/// `provided_tool_permission_decision`. `policy_json` holds the policy and
/// `arguments_json` the call's arguments.
#[pyfunction]
#[pyo3(signature = (policy_json, *, tool_id, arguments_json))]
fn provided_tool_permission_decision(
    policy_json: &str,
    tool_id: &str,
    arguments_json: &str,
) -> PyResult<String> {
    let policy: crate::core::PermissionPolicy =
        decode_json(policy_json, "permission policy").map_err(PyValueError::new_err)?;
    let arguments: serde_json::Value =
        decode_json(arguments_json, "tool arguments").map_err(PyValueError::new_err)?;
    let decision = crate::core::provided_tool_permission_decision(&policy, tool_id, &arguments);
    let encoded: serde_json::Value =
        serde_json::to_value(decision).map_err(|error| PyValueError::new_err(error.to_string()))?;
    Ok(encoded.as_str().unwrap_or_default().to_owned())
}

/// The result Core gives a tool call that a `pre_tool_call` Hook skipped, so a
/// Runtime answers a call it runs outside the Turns as Core answers the
/// model's; see `skipped_tool_result` in Core's hooks. `reason_json` holds the
/// Hook's reason, the content blocks it skipped the call with. Refuses a reason
/// with no block, as Core refuses the command that carries one.
#[pyfunction]
fn skipped_tool_result(reason_json: &str) -> PyResult<String> {
    let reason = decode_json(reason_json, "hook skip reason").map_err(PyValueError::new_err)?;
    let result = crate::core::skipped_tool_result(reason)
        .map_err(|error| PyValueError::new_err(error.to_string()))?;
    encode_json(&result).map_err(PyValueError::new_err)
}

/// The result Core gives a tool call whose Hook failed, so a Runtime answers a
/// call it runs outside the Turns as Core answers the model's; see
/// `hook_failure_tool_result` in Core's hooks. `error_json` holds the error the
/// Hook failed with, which the result carries and whose message is its content.
#[pyfunction]
fn hook_failure_tool_result(error_json: &str) -> PyResult<String> {
    let error = decode_json(error_json, "hook error").map_err(PyValueError::new_err)?;
    encode_json(&crate::core::hook_failure_tool_result(error)).map_err(PyValueError::new_err)
}

/// `result_json`, the result of a call of `tool`, held to the hard inline limit
/// Core holds a model's tool result to when no file takes it: `None` within the
/// limit, else Core's receipt for it, an excerpt that keeps its success or
/// failure. See `hard_limited_tool_result` in Core's large-output handling. For a
/// call a Runtime runs outside the Turns.
#[pyfunction]
fn hard_limited_tool_result(tool: &str, result_json: &str) -> PyResult<Option<String>> {
    let result = decode_json(result_json, "tool result").map_err(PyValueError::new_err)?;
    let limited = crate::core::hard_limited_tool_result(tool, result)
        .map_err(|error| PyValueError::new_err(error.to_string()))?;
    limited
        .map(|limited| encode_json(&limited).map_err(PyValueError::new_err))
        .transpose()
}

/// The warning code and the sentence Core reports when the `post_tool_call`
/// hooks turned `original_json`, a result of `tool` whose content holds its
/// structured_content, into `hooked_json`, which no longer does, or `None` when
/// they did not; see `post_tool_call_result_inconsistency` in Core's hooks. For
/// a call a Runtime runs outside the Turns, which has no Turn to warn on.
#[pyfunction]
fn post_tool_call_result_inconsistency(
    tool: &str,
    original_json: &str,
    hooked_json: &str,
) -> PyResult<Option<(String, String)>> {
    let original = decode_json(original_json, "tool result").map_err(PyValueError::new_err)?;
    let hooked = decode_json(hooked_json, "tool result").map_err(PyValueError::new_err)?;
    crate::core::post_tool_call_result_inconsistency(tool, &original, &hooked)
        .map(|(code, message)| {
            let code = serde_json::to_value(code)
                .ok()
                .and_then(|code| code.as_str().map(str::to_owned))
                .ok_or_else(|| PyValueError::new_err("warning code is not a string"))?;
            Ok((code, message))
        })
        .transpose()
}

/// The error code and the sentence for the arguments a `pre_tool_call` Hook
/// left when they do not fit the provided tool `tool` that declares
/// `input_schema_json`, as the call reads them in a Turn, or `None` when they
/// fit; see `provided_tool_hook_arguments_rejection`. A Runtime puts both in the
/// failure it builds, so it names the failure by Core's code in place of writing
/// that code itself. `model_arguments_json` holds the arguments the call carried
/// before its Hooks, and `arguments_json` the ones the Hooks left.
#[pyfunction]
#[pyo3(signature = (tool, input_schema_json, *, model_arguments_json, arguments_json))]
fn provided_tool_hook_arguments_rejection(
    tool: &str,
    input_schema_json: &str,
    model_arguments_json: &str,
    arguments_json: &str,
) -> PyResult<Option<(&'static str, String)>> {
    let input_schema: serde_json::Value =
        decode_json(input_schema_json, "tool input schema").map_err(PyValueError::new_err)?;
    let model_arguments: serde_json::Value =
        decode_json(model_arguments_json, "tool arguments").map_err(PyValueError::new_err)?;
    let arguments: serde_json::Value =
        decode_json(arguments_json, "tool arguments").map_err(PyValueError::new_err)?;
    Ok(crate::core::provided_tool_hook_arguments_rejection(
        tool,
        &input_schema,
        &model_arguments,
        &arguments,
    ))
}

/// A bash call a restored Session saved, held to the Host's current timeouts
/// before it runs, as Core holds a fresh call; see `restored_bash_call` in
/// Core's file system feature. `arguments_json` holds the call's arguments and
/// `bash_timeout_json` the Host's `settings.tools.bash_timeout`, or `None`
/// when it sets none. Gives the arguments with the default filled in, or `None`
/// when they stay as they are, and the failure result of a call above the
/// maximum, or `None` when the call may run.
#[pyfunction]
#[pyo3(signature = (arguments_json, *, bash_timeout_json))]
fn restored_bash_call(
    arguments_json: &str,
    bash_timeout_json: Option<&str>,
) -> PyResult<(Option<String>, Option<String>)> {
    use crate::core::{BashTimeout, BashTimeoutSettings};

    let arguments: serde_json::Value =
        decode_json(arguments_json, "bash arguments").map_err(PyValueError::new_err)?;
    let settings = bash_timeout_json
        .map(|value| decode_json::<BashTimeoutSettings>(value, "bash timeout"))
        .transpose()
        .map_err(PyValueError::new_err)?;
    let timeout = BashTimeout::from_settings(settings.as_ref());
    match crate::core::restored_bash_call(arguments.clone(), timeout) {
        Ok(held) if held == arguments => Ok((None, None)),
        Ok(held) => Ok((
            Some(encode_json(&held).map_err(PyValueError::new_err)?),
            None,
        )),
        Err(refusal) => Ok((
            None,
            Some(encode_json(&refusal).map_err(PyValueError::new_err)?),
        )),
    }
}

#[pyfunction]
fn hook_tool_catalog(config_json: &str) -> PyResult<String> {
    let config = decode_json(config_json, "harness config").map_err(PyValueError::new_err)?;
    encode_json(&crate::core::hook_tool_catalog(&config)).map_err(PyValueError::new_err)
}

/// The key of the tool a top-level model call named `name` reaches under the
/// config, as JSON, or `None` when no top-level tool has that name. A Runtime
/// uses it to name a call that Core refused itself.
#[pyfunction]
fn direct_tool_key(config_json: &str, name: &str) -> PyResult<Option<String>> {
    let config = decode_json(config_json, "harness config").map_err(PyValueError::new_err)?;
    crate::core::direct_tool_key(&config, name)
        .map(|key| encode_json(&key).map_err(PyValueError::new_err))
        .transpose()
}

/// What ends the note on a bash command stopped at its timeout, or `None`
/// where the process tools are not available; see `background_advice` on
/// `CommandEnvironment`. `command_environment` is its `mode`.
#[pyfunction]
#[pyo3(signature = (*, background_processes, command_environment))]
fn process_tools_timeout_advice(
    background_processes: bool,
    command_environment: &str,
) -> PyResult<Option<&'static str>> {
    Ok(
        background_advice(background_processes, command_environment)?
            .map(|advice| advice.timeout_note_advice),
    )
}

/// The shell guidance of a Vibe Code prompt, or `None` where the process tools
/// are not available; see `process_tools_timeout_advice`.
#[pyfunction]
#[pyo3(signature = (*, background_processes, command_environment))]
fn process_tools_shell_guidance(
    background_processes: bool,
    command_environment: &str,
) -> PyResult<Option<&'static str>> {
    Ok(
        background_advice(background_processes, command_environment)?
            .map(|advice| advice.shell_guidance),
    )
}

fn background_advice(
    background_processes: bool,
    command_environment: &str,
) -> PyResult<Option<crate::core::tools::command_environment::BackgroundAdvice>> {
    let environment: crate::core::tools::command_environment::CommandEnvironment =
        serde_json::from_value(serde_json::json!({ "mode": command_environment }))
            .map_err(|error| PyValueError::new_err(format!("command environment: {error}")))?;
    Ok(environment.background_advice(background_processes))
}

fn session_error(py: Python<'_>, error: RestoreError) -> PyErr {
    match error {
        RestoreError::Invalid(detail) => PyValueError::new_err(detail),
        RestoreError::InvalidConfiguration { field, detail } => {
            with_field(py, InvalidConfigurationError::new_err(detail), field)
        }
        RestoreError::ContextDoesNotFit { field, detail } => {
            with_field(py, ContextDoesNotFitError::new_err(detail), field)
        }
    }
}

fn with_field(py: Python<'_>, error: PyErr, field: &str) -> PyErr {
    if let Err(attribute_error) = error.value(py).setattr("field", field) {
        return attribute_error;
    }
    error
}

fn decode_json<'a, T: Deserialize<'a>>(value: &'a str, label: &str) -> Result<T, String> {
    serde_json::from_str(value).map_err(|error| format!("invalid {label} JSON: {error}"))
}

fn encode_json<T: Serialize>(value: &T) -> Result<String, String> {
    serde_json::to_string(value).map_err(|error| error.to_string())
}
