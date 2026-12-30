#![expect(
    dead_code,
    reason = "private contract types are reflected by Schemars rather than constructed"
)]

mod bash_timeout;
mod settings;

use schemars::JsonSchema;
use serde_json::Value;

use crate::core::tools::command_environment::CommandEnvironment;
use crate::core::tools::external::RuntimeBuiltinToolName;
use crate::core::tools::schema::ToolSchema;

#[cfg(any(test, feature = "python-binding"))]
pub(crate) use bash_timeout::restored_bash_call;
pub(crate) use bash_timeout::{BashTimeout, BashTimeoutSettings, bash_runtime_arguments};

pub(crate) use settings::{
    BashDescriptions, BashSettings, Mode, ReadFileDocuments, ReadFileImages, ReadFileSupport,
};

pub(crate) const NAMESPACE: &str = "file_system";
const READ_FILE_DESCRIPTION: &str = "Read a text file with optional zero-based line `offset` and line `limit`. If `was_truncated` is true, continue at `next_offset` if numeric, stop if null, or use `offset + lines_read` if the field is absent. Advancing skips the rest of a cut line. Past EOF, expect empty text or an error. Some runtimes reject directories; others list up to 500 entries per call, marking subdirectories with `/`.";
const READ_FILE_EXTRACTED_DOCUMENTS: &str =
    "PDF, Word, PowerPoint, and email files return their extracted text.";
const READ_FILE_IMAGE_TEXT: &str = "An image file returns only the text found in the image.";
const READ_FILE_IMAGE_METADATA: &str = "An image file returns its media type and size. `offset` and `limit` do not apply to an image file.";
const READ_FILE_NATIVE_IMAGE: &str =
    "An image file returns the image itself. `offset` and `limit` do not apply to an image file.";
const WRITE_FILE_DESCRIPTION: &str = "Create or overwrite a text file. A new file is UTF-8; a file it replaces keeps its encoding and byte-order mark, or becomes UTF-8 with a warning when `content` does not fit that encoding. Line breaks in `content` can be `\\n`, `\\r\\n` or `\\r`: the file keeps the line endings of the file it replaces, and a new file uses the repository's line endings when they can be found, or the platform default otherwise. To change a file's line endings, run a command such as `unix2dos` or `dos2unix`.";
const EDIT_DESCRIPTION: &str = r#"Exact string replacement in a file.

Read the current file first. `old_string` must match exactly, including whitespace and indentation. Line endings don't need to match: the file keeps its own. With `replace_all=false` (the default), `old_string` must occur exactly once; set `replace_all=true` only to replace every occurrence. If an edit fails, re-read the file before retrying.

Example:
{"file_path":"src/config.ts","old_string":"const mode = \"old\";","new_string":"const mode = \"new\";","replace_all":false}"#;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Exposure {
    Direct,
    Programmatic,
}

fn read_file_description(support: ReadFileSupport, exposure: Exposure) -> String {
    let documents = match support.documents {
        ReadFileDocuments::Unsupported => None,
        ReadFileDocuments::ExtractedText => Some(READ_FILE_EXTRACTED_DOCUMENTS),
    };
    let images = match (support.images, exposure) {
        (ReadFileImages::Unsupported, _) => None,
        (ReadFileImages::ExtractedText, _) => Some(READ_FILE_IMAGE_TEXT),
        (ReadFileImages::Native, Exposure::Direct) => Some(READ_FILE_NATIVE_IMAGE),
        // A program cannot look at an image, so it receives only the image's metadata.
        (ReadFileImages::Native, Exposure::Programmatic) => Some(READ_FILE_IMAGE_METADATA),
    };
    [Some(READ_FILE_DESCRIPTION), documents, images]
        .into_iter()
        .flatten()
        .collect::<Vec<_>>()
        .join(" ")
}

pub(crate) fn search_description(environment: &CommandEnvironment) -> String {
    match environment.profile() {
        Some(profile) => format!(
            "Tools to interact with the file system: read, write, edit, and {}.",
            profile.tool_name
        ),
        None => "Tools to interact with the file system: read, write, and edit.".to_string(),
    }
}

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct ReadFileInput {
    path: String,
    #[schemars(default, range(min = 0))]
    offset: i64,
    #[schemars(default, range(min = 1))]
    limit: Option<i64>,
}

/// The text a read returned, or the media type and size of an image whose bytes go only to the model.
#[derive(JsonSchema)]
#[schemars(untagged, extend("x-harness-one-of" = true))]
enum ReadFileOutput {
    Text(ReadFileTextOutput),
    Image(ReadFileImageOutput),
}

#[derive(JsonSchema)]
struct ReadFileTextOutput {
    path: String,
    content: String,
    /// Size of the file in bytes; for a directory, of its whole listing.
    file_size_bytes: i64,
    returned_bytes: i64,
    offset: i64,
    lines_read: i64,
    /// Whether the file has more content past what was returned.
    was_truncated: bool,
    /// Number of lines in the file, or of entries in a directory, or null when the file is too large to count.
    total_lines: Option<i64>,
    /// The `offset` to read the rest of the file from, or null when the read reached the end of the file.
    next_offset: Option<i64>,
    /// Notes on the file's encoding: bytes that are not valid UTF-8, or a file that is not UTF-8.
    #[schemars(default)]
    warnings: Vec<String>,
}

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct ReadFileImageOutput {
    path: String,
    /// The image's media type, such as `image/png`.
    mime_type: String,
    file_size_bytes: i64,
}

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct WriteFileInput {
    path: String,
    content: String,
}

#[derive(JsonSchema)]
struct WriteFileOutput {
    path: String,
    bytes_written: i64,
    file_existed: bool,
    /// Set when the file could not keep its encoding and was written as UTF-8.
    #[schemars(default)]
    warnings: Vec<String>,
}

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct EditInput {
    /// Path to the existing text file to edit. Use `file_path`; `path` is not accepted.
    file_path: String,
    #[schemars(length(min = 1))]
    /// Exact text to find, including whitespace and indentation. It must occur exactly once unless `replace_all` is true.
    old_string: String,
    /// Exact replacement text for `old_string`. It may be empty to delete the matched text, but it must differ from `old_string`.
    new_string: String,
    #[schemars(default)]
    /// When false (the default), replace the single `old_string` match. When true, replace every occurrence of `old_string`.
    replace_all: bool,
}

#[derive(JsonSchema)]
struct EditOutput {
    file: String,
    lines_changed: i64,
    warnings: Vec<String>,
}

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct BashInput {
    command: String,
    /// Seconds the command may run; `BashTimeout` fills in the Host's default and maximum.
    #[schemars(default, range(min = 1))]
    timeout_seconds: i64,
    /// A short label for the command, in 2 to 4 words without paths or names, such as `Run tests`, `Check disk space` or `List large files`. A user may see it in place of the command.
    #[schemars(extend("x-harness-non-null" = true))]
    description: Option<String>,
}

#[derive(JsonSchema)]
struct BashOutput {
    command: String,
    stdout: String,
    stderr: String,
    returncode: i64,
    was_truncated: bool,
    /// Whether the command was stopped at its timeout; `stdout` and `stderr` hold the output written before it.
    #[schemars(default)]
    timed_out: bool,
}

/// The name the model calls `read_file` by.
pub(crate) const READ_FILE_TOOL_NAME: &str = "read_file";

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub(crate) enum ToolName {
    ReadFile,
    WriteFile,
    Edit,
    Bash,
}

impl ToolName {
    const ALL: [Self; 4] = [Self::ReadFile, Self::WriteFile, Self::Edit, Self::Bash];

    pub(crate) fn direct_name(self, environment: &CommandEnvironment) -> Option<&'static str> {
        match self {
            Self::ReadFile => Some(READ_FILE_TOOL_NAME),
            Self::WriteFile => Some("write_file"),
            Self::Edit => Some("edit"),
            Self::Bash => environment.profile().map(|profile| profile.tool_name),
        }
    }

    pub(crate) fn runtime_tool(self) -> RuntimeBuiltinToolName {
        match self {
            Self::ReadFile => RuntimeBuiltinToolName::FileSystemReadFile,
            Self::WriteFile => RuntimeBuiltinToolName::FileSystemWriteFile,
            Self::Edit => RuntimeBuiltinToolName::FileSystemEdit,
            Self::Bash => RuntimeBuiltinToolName::FileSystemBash,
        }
    }

    fn schemas(self, timeout: BashTimeout, descriptions: BashDescriptions) -> (Value, Value) {
        match self {
            Self::ReadFile => (ReadFileInput::tool_schema(), ReadFileOutput::tool_schema()),
            Self::WriteFile => (
                WriteFileInput::tool_schema(),
                WriteFileOutput::tool_schema(),
            ),
            Self::Edit => (EditInput::tool_schema(), EditOutput::tool_schema()),
            Self::Bash => {
                let mut input_schema = BashInput::tool_schema();
                timeout.apply_to_input_schema(&mut input_schema);
                if !descriptions.is_enabled()
                    && let Value::Object(properties) = &mut input_schema["properties"]
                {
                    properties.remove("description");
                }
                (input_schema, BashOutput::tool_schema())
            }
        }
    }

    fn spec(
        self,
        environment: &CommandEnvironment,
        timeout: BashTimeout,
        descriptions: BashDescriptions,
        background: bool,
    ) -> Option<ToolSpec> {
        let direct_name = self.direct_name(environment)?;
        let description = match self {
            Self::ReadFile => READ_FILE_DESCRIPTION.to_string(),
            Self::WriteFile => WRITE_FILE_DESCRIPTION.to_string(),
            Self::Edit => EDIT_DESCRIPTION.to_string(),
            Self::Bash => environment.bash_description(background)?.into_owned(),
        };
        let (mut input_schema, output_schema) = self.schemas(timeout, descriptions);
        if self == Self::Bash
            && let Some(hint) = environment.profile()?.timeout_hint(background)
        {
            let description = &mut input_schema["properties"]["timeout_seconds"]["description"];
            let base = description.as_str().unwrap_or_default();
            *description = Value::from(format!("{base} {hint}"));
        }
        Some(ToolSpec {
            name: self,
            direct_name,
            description,
            input_schema,
            output_schema,
        })
    }
}

pub(crate) struct ToolSpec {
    pub(crate) name: ToolName,
    pub(crate) direct_name: &'static str,
    pub(crate) description: String,
    pub(crate) input_schema: Value,
    pub(crate) output_schema: Value,
}

pub(crate) struct RuntimeToolContract {
    pub(crate) name: RuntimeBuiltinToolName,
    pub(crate) input_schema: Value,
    pub(crate) output_schema: Value,
}

/// The file system tools. `background` says whether background processes are
/// enabled; only then does the bash tool advise starting long work in the
/// background.
pub(crate) fn tools(
    environment: &CommandEnvironment,
    timeout: BashTimeout,
    descriptions: BashDescriptions,
    background: bool,
) -> Vec<ToolSpec> {
    ToolName::ALL
        .into_iter()
        .filter_map(|name| name.spec(environment, timeout, descriptions, background))
        .collect()
}

/// The file system tools as `exposure` shows them: `read_file` also says what
/// the Runtime declared it returns.
pub(crate) fn exposed_tools(
    environment: &CommandEnvironment,
    timeout: BashTimeout,
    descriptions: BashDescriptions,
    background: bool,
    read_file: ReadFileSupport,
    exposure: Exposure,
) -> Vec<ToolSpec> {
    tools(environment, timeout, descriptions, background)
        .into_iter()
        .map(|spec| match spec.name {
            ToolName::ReadFile => ToolSpec {
                description: read_file_description(read_file, exposure),
                ..spec
            },
            _ => spec,
        })
        .collect()
}

/// The Runtime contracts, the same schemas the model sees.
pub(crate) fn runtime_contracts(
    timeout: BashTimeout,
    descriptions: BashDescriptions,
) -> Vec<RuntimeToolContract> {
    ToolName::ALL
        .into_iter()
        .map(|name| {
            let (input_schema, output_schema) = name.schemas(timeout, descriptions);
            RuntimeToolContract {
                name: name.runtime_tool(),
                input_schema,
                output_schema,
            }
        })
        .collect()
}

/// The model-facing names of the tools this feature offers in `environment`.
pub(crate) fn direct_names(environment: &CommandEnvironment) -> impl Iterator<Item = &'static str> {
    ToolName::ALL
        .into_iter()
        .filter_map(move |tool_name| tool_name.direct_name(environment))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// *Prepare*: The Core-owned edit tool.
    /// *Do*: Compare the schema the model sees with the Runtime contract.
    /// *Assert*: They are the same schema, so the Runtime receives the model's arguments as they are.
    #[test]
    fn runtime_edit_contract_is_the_model_edit_schema() {
        // Prepare
        let edit = ToolName::Edit
            .spec(
                &CommandEnvironment::Unix,
                BashTimeout::default(),
                BashDescriptions::Disabled,
                false,
            )
            .expect("Unix exposes edit");

        // Do
        let contracts = runtime_contracts(BashTimeout::default(), BashDescriptions::Disabled);
        let contract = contracts
            .iter()
            .find(|contract| contract.name == RuntimeBuiltinToolName::FileSystemEdit)
            .unwrap();

        // Assert
        assert_eq!(contract.input_schema, edit.input_schema);
        assert_eq!(
            contract.input_schema["required"],
            json!(["file_path", "old_string", "new_string"])
        );
    }
}
