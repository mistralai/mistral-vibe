#![expect(
    dead_code,
    reason = "private contract types are reflected by Schemars rather than constructed"
)]

use schemars::JsonSchema;

use crate::core::config::ToolSettings;
use crate::core::features::model_wait;
use crate::core::features::programmatic_tool_calling::{ProgrammaticName, TypeScriptTool};
use crate::core::tools::external::{RuntimeBuiltinToolName, ToolTarget};
use crate::core::tools::resolved::assembly::{SELF_NAMESPACE, ToolBinding};
use crate::core::tools::schema::ToolSchema;

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct SleepArguments {
    #[schemars(extend("exclusiveMinimum" = 0))]
    seconds: f64,
}

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct SleepResult {
    seconds: f64,
}

/// The `self` tools for hooks and Runtime contracts. The model sees [`program_self_tools`].
pub(crate) fn self_tools(max_sleep_ms: u64) -> Vec<ToolBinding> {
    let max_seconds = max_sleep_ms as f64 / 1000.0;
    let mut input_schema = SleepArguments::tool_schema();
    input_schema["properties"]["seconds"]["maximum"] = serde_json::json!(max_seconds);
    let description =
        format!("Pause the program for `seconds`: more than 0, at most {max_seconds}.");
    vec![ToolBinding {
        descriptor: TypeScriptTool {
            name: "sleep".to_string(),
            programmatic_name: ProgrammaticName {
                namespace: SELF_NAMESPACE.to_string(),
                name: "sleep".to_string(),
            },
            description,
            input_schema,
            output_schema: Some(SleepResult::tool_schema()),
            runtime_builtin: Some(RuntimeBuiltinToolName::SelfSleep),
        },
        target: ToolTarget::RuntimeBuiltin {
            name: RuntimeBuiltinToolName::SelfSleep,
        },
    }]
}

/// The `self` tools offered to programs. When the Session offers the top-level `wait` tool, the
/// `sleep` description points to it.
pub(crate) fn program_self_tools(tools: &ToolSettings) -> Vec<ToolBinding> {
    let mut bindings = self_tools(tools.programmatic.max_sleep_ms);
    if model_wait::is_offered(tools) {
        for binding in &mut bindings {
            binding.descriptor.description.push_str(
                " To wait for new input, end the program and call `wait`: it returns as soon as input arrives.",
            );
        }
    }
    bindings
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sleep_description(tools: &ToolSettings) -> String {
        program_self_tools(tools).remove(0).descriptor.description
    }

    #[test]
    fn the_sleep_description_states_the_configured_cap_and_names_wait_only_when_offered() {
        let mut tools = crate::core::testing::config().settings.tools;
        tools.programmatic.max_sleep_ms = 2_500;
        tools.model_wait = model_wait::Mode::Disabled;
        assert_eq!(
            sleep_description(&tools),
            "Pause the program for `seconds`: more than 0, at most 2.5."
        );

        tools.programmatic.max_sleep_ms = 30_000;
        tools.model_wait = model_wait::Mode::Enabled {
            external_input: true,
        };
        assert_eq!(
            sleep_description(&tools),
            "Pause the program for `seconds`: more than 0, at most 30. To wait for new input, end the program and call `wait`: it returns as soon as input arrives."
        );
    }
}
