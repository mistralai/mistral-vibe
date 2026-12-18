use std::borrow::Cow;
use std::mem;

use serde::{Deserialize, Serialize};

use crate::core::error::CoreError;

// What the model is told about long-running work, only where the process tools
// (`tools.process.*`) are available: background processes are enabled and the
// shell can run them (see `CommandEnvironment::background_advice`), that is
// Unix, Git Bash and PowerShell. This is the one copy: the bash tool here uses
// the description and the timeout hint, and the Hosts read the timeout advice
// and the shell guidance through the Python binding.

/// How long a bash call may run: the plain line, or, with background processes,
/// where longer work goes instead.
macro_rules! timeout_text {
    (foreground) => {
        "Use `timeout_seconds` to control how long the command may run."
    };
    (background) => {
        "The call blocks until the command exits, and a command still running after `timeout_seconds` is stopped. Start long-running commands, such as servers and long builds, with `tools.process.start` and read their output with `tools.process.output`."
    };
}

macro_rules! unix_description {
    (foreground) => {
        "Run a shell command and capture stdout, stderr, and its return code."
    };
    (background) => {
        concat!(
            unix_description!(foreground),
            "\n\n",
            timeout_text!(background)
        )
    };
}

macro_rules! git_bash_description {
    ($mode:ident) => {
        concat!(
            r#"Use `bash` to run a one-off Git Bash command on native Windows and capture its output.

- Each command runs independently in a fresh, stateless Git Bash process.
- Use POSIX shell syntax and Unix-style command chaining, redirects, variables, and quoting, not PowerShell or cmd.exe syntax.
- Write Windows drives as `/c/...` with forward slashes, never `C:\...`, even when the user or a tool gives one: bash drops unquoted backslashes, and in `"C:\dir\"` the `\"` keeps the quote open. Inside code passed to a Windows program (`python -c`, `node -e`), write `C:/...` instead: paths inside code are not converted.
- Standard output and standard error are captured separately. Read `returncode` to determine whether the command succeeded.
- Do not discard stderr (`2>/dev/null`) on exploratory commands like `find` or `ls`: an empty result would then hide a wrong path.
- "#,
            timeout_text!($mode),
            r#"
- Prefer `read_file`, `write_file`, and `edit` over shell equivalents when they can perform the operation directly."#
        )
    };
}

macro_rules! powershell_description {
    ($mode:ident) => {
        concat!(
            r#"Use `bash` to run a one-off PowerShell command on native Windows and capture its output.

- Each command runs independently in a fresh, stateless PowerShell process.
- Use PowerShell syntax, cmdlets, pipelines, variables, quoting, and path conventions, not Bash or cmd.exe syntax.
- Backslash is not an escape character in PowerShell strings: write paths with single backslashes. Quote them with single quotes so `$` and `` ` `` stay literal, and double any `'` inside: `cd 'C:\O''Brien Project\src'`. Use double quotes only to expand a `$variable`; their escape is the backtick, so `\"` ends the string.
- Do not put `"` inside an argument to a native program such as `git`, `python` or `node`: PowerShell may drop it. Put JSON or long text in a file with `write_file` first.
- When an argument to a native program contains a space, leave the trailing backslash off a directory (`'C:\My Dir'`, not `'C:\My Dir\'`); keep a drive root as `C:\`.
- In regex (`-match`, `-replace`, `-split`, `Select-String`) and in Python, JavaScript or JSON code, a backslash is an escape: match a literal path with `Select-String -SimpleMatch` or `[regex]::Escape(...)`, and in code passed to `python -c` or `node -e` use single-quoted strings with forward slashes, such as `'C:/My Dir/file.txt'`.
- Run a program by a quoted path with the call operator: `& 'C:\Program Files\nodejs\node.exe' --version`.
- Standard output and standard error are captured separately. Read `returncode` to determine whether the command succeeded.
- "#,
            timeout_text!($mode),
            r#"
- Prefer `read_file`, `write_file`, and `edit` over shell equivalents when they can perform the operation directly."#
        )
    };
}

/// Ends the `timeout_seconds` description, after the default and maximum, when
/// background processes are enabled.
const TIMEOUT_HINT: &str = "For longer work, use `tools.process.start` instead.";

/// Ends the note on a bash command stopped at its timeout.
const TIMEOUT_NOTE_ADVICE: &str = "To give it more time, start it with `tools.process.start` and read its output with `tools.process.output`.";

/// Replaces a Vibe Code prompt's shell guidance, which says not to start
/// long-running processes.
const SHELL_GUIDANCE: &str = "Always add timeouts. Start long-running commands, such as servers and long builds, with `tools.process.start` and read their output with `tools.process.output`.";

const UNIX_DESCRIPTION: &str = unix_description!(foreground);

const GIT_BASH_DESCRIPTION: &str = git_bash_description!(foreground);

const POWERSHELL_DESCRIPTION: &str = powershell_description!(foreground);

macro_rules! in_memory_bash_intro {
    () => {
        "Execute a Bash command in a lightweight virtual filesystem environment and return its output."
    };
}

macro_rules! in_memory_bash_supported_commands {
    () => {
        r#"## Supported Commands

File Operations
cat, cp, file, ln, ls, mkdir, mv, readlink, rm, rmdir, split, stat, touch, tree

Text Processing
awk, base64, column, comm, cut, diff, expand, fold, grep, head, join, md5sum, nl, od, paste, printf, rev, rg, sed, sort, strings, tac, tail, tr, unexpand, uniq, wc, xargs

Data Processing
jq (JSON)

Navigation & Environment
basename, cd, dirname, du, echo, env, export, find, hostname, printenv, pwd, tee

Shell Utilities
alias, bash, chmod, clear, date, expr, false, help, history, seq, sh, true, unalias, which, whoami

Notes"#
    };
}

macro_rules! in_memory_bash_shared_notes_and_features {
    () => {
        r#"- Each command runs independently. Files persist between calls, but the working directory, environment variables, aliases, and functions do not.
- `egrep` and `fgrep` are available as `grep -E` and `grep -F` respectively.
- Avoid jq string interpolation that embeds literal double quotes inside a shell-quoted filter because that quoting pattern is not reliably supported. Prefer selecting fields separately or use an encoding such as `@tsv` when combining text output.
- When using jq and xargs together, use `xargs -I {}` for reliable argument replacement.
- All listed commands support `--help` for usage information.

## Shell Features

Pipes: cmd1 | cmd2
Redirections: >, >>, 2>, 2>&1, <
Command chaining: &&, ||, ;
Variables: $VAR, ${VAR}, ${VAR:-default}
Positional parameters: $1, $2, $@, $#
Glob patterns: *, ?, [...]
If statements: if COND; then CMD; elif COND; then CMD; else CMD; fi
Functions: function name { ... } or name() { ... }
Local variables: local VAR=value
Loops: for, while, until
Symbolic links: ln -s target link
Hard links: ln target link"#
    };
}

const IN_MEMORY_BASH_DESCRIPTION: &str = concat!(
    in_memory_bash_intro!(),
    "\n\n",
    in_memory_bash_supported_commands!(),
    "\n- Node.js and Python interpreters are not available in this environment. Do not use `node`, `python`, or `python3`.\n",
    in_memory_bash_shared_notes_and_features!()
);

/// Capability categories a host's in-memory Bash emulator lacks.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum InMemoryBashUnavailableCapability {
    Network,
    Archives,
    Timing,
    BinaryDocuments,
}

impl InMemoryBashUnavailableCapability {
    const fn bullet(self) -> &'static str {
        match self {
            Self::Network => {
                "- Network: `curl`, `wget`. Use web or page-reading tools if offered, or native execution if offered and network access is allowed; arbitrary downloads are not supported in lightweight bash."
            }
            Self::Archives => {
                "- Archives: `unzip`, `zip`, `tar`. Use native execution if offered, or ask for unpacked files."
            }
            Self::Timing => {
                "- Timing: `sleep`, `timeout`. Use `timeout_seconds` to bound a call; there is no shell sleep, so do not busy-wait."
            }
            Self::BinaryDocuments => {
                "- Binary documents (PDF, Office): use `read_file` when document extraction is available, or ask for a text export."
            }
        }
    }
}

fn render_in_memory_bash_description(
    unavailable_capabilities: &[InMemoryBashUnavailableCapability],
) -> Cow<'static, str> {
    if unavailable_capabilities.is_empty() {
        return Cow::Borrowed(IN_MEMORY_BASH_DESCRIPTION);
    }
    let mut bullets = Vec::with_capacity(unavailable_capabilities.len() + 1);
    for capability in [
        InMemoryBashUnavailableCapability::Network,
        InMemoryBashUnavailableCapability::Archives,
        InMemoryBashUnavailableCapability::Timing,
    ] {
        if unavailable_capabilities.contains(&capability) {
            bullets.push(capability.bullet());
        }
    }
    bullets.push(
        "- Interpreters: `node`, `python`, `python3`. Use `awk`, `jq`, `sed`, or file tools where they fit.",
    );
    if unavailable_capabilities.contains(&InMemoryBashUnavailableCapability::BinaryDocuments) {
        bullets.push(InMemoryBashUnavailableCapability::BinaryDocuments.bullet());
    }
    let bullets = bullets.join("\n");
    Cow::Owned(format!(
        "{}\n\n## Not Available in Lightweight Bash\n\n{bullets}\nIf no substitute exists, stop and explain.\n\n{}\n{}",
        in_memory_bash_intro!(),
        in_memory_bash_supported_commands!(),
        in_memory_bash_shared_notes_and_features!(),
    ))
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "mode", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum CommandEnvironment {
    Disabled,
    Unix,
    GitBash,
    #[serde(rename = "powershell")]
    PowerShell,
    InMemoryBash {
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        unavailable_capabilities: Vec<InMemoryBashUnavailableCapability>,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct CommandEnvironmentProfile {
    pub(crate) tool_name: &'static str,
    /// Advice to start long work in the background, if this shell can.
    ///
    /// Only used when background processes are enabled, so the model is never
    /// told to background work where nothing keeps it running.
    pub(crate) background_advice: Option<BackgroundAdvice>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct BackgroundAdvice {
    /// Replaces the foreground tool description.
    pub(crate) tool_description: &'static str,
    /// Ends the bash `timeout_seconds` description.
    pub(crate) timeout_hint: &'static str,
    /// Ends the note on a bash command stopped at its timeout.
    pub(crate) timeout_note_advice: &'static str,
    /// Replaces a Vibe Code prompt's shell guidance.
    pub(crate) shell_guidance: &'static str,
}

impl BackgroundAdvice {
    /// The advice for a shell whose bash description, with background
    /// processes, is `tool_description`; the rest is the same for every shell.
    const fn with_description(tool_description: &'static str) -> Self {
        Self {
            tool_description,
            timeout_hint: TIMEOUT_HINT,
            timeout_note_advice: TIMEOUT_NOTE_ADVICE,
            shell_guidance: SHELL_GUIDANCE,
        }
    }
}

impl CommandEnvironmentProfile {
    /// The sentence that ends `timeout_seconds`, when `background` is on.
    pub(crate) fn timeout_hint(self, background: bool) -> Option<&'static str> {
        self.background_advice
            .filter(|_| background)
            .map(|advice| advice.timeout_hint)
    }
}

impl CommandEnvironment {
    #[cfg(test)]
    pub(crate) fn in_memory_bash() -> Self {
        Self::InMemoryBash {
            unavailable_capabilities: Vec::new(),
        }
    }

    pub(crate) fn profile(&self) -> Option<CommandEnvironmentProfile> {
        match self {
            Self::Disabled => None,
            Self::Unix => Some(CommandEnvironmentProfile {
                tool_name: "bash",
                background_advice: Some(BackgroundAdvice::with_description(unix_description!(
                    background
                ))),
            }),
            Self::GitBash => Some(CommandEnvironmentProfile {
                tool_name: "bash",
                background_advice: Some(BackgroundAdvice::with_description(git_bash_description!(
                    background
                ))),
            }),
            Self::PowerShell => Some(CommandEnvironmentProfile {
                tool_name: "bash",
                background_advice: Some(BackgroundAdvice::with_description(
                    powershell_description!(background),
                )),
            }),
            Self::InMemoryBash { .. } => Some(CommandEnvironmentProfile {
                tool_name: "bash",
                background_advice: None,
            }),
        }
    }

    /// The bash description, with the background advice when `background` is on.
    pub(crate) fn bash_description(&self, background: bool) -> Option<Cow<'static, str>> {
        match self {
            Self::Disabled => None,
            Self::Unix => Some(Cow::Borrowed(if background {
                unix_description!(background)
            } else {
                UNIX_DESCRIPTION
            })),
            Self::GitBash => Some(Cow::Borrowed(if background {
                git_bash_description!(background)
            } else {
                GIT_BASH_DESCRIPTION
            })),
            Self::PowerShell => Some(Cow::Borrowed(if background {
                powershell_description!(background)
            } else {
                POWERSHELL_DESCRIPTION
            })),
            Self::InMemoryBash {
                unavailable_capabilities,
            } => Some(render_in_memory_bash_description(unavailable_capabilities)),
        }
    }

    /// The advice to start long work with the process tools, where they are
    /// available: `background` processes are enabled and this shell can run them.
    pub(crate) fn background_advice(&self, background: bool) -> Option<BackgroundAdvice> {
        self.profile()?.background_advice.filter(|_| background)
    }

    pub(crate) fn is_enabled(&self) -> bool {
        !matches!(self, Self::Disabled)
    }

    pub(crate) fn changes_system_prompt(&self, next: &Self) -> bool {
        mem::discriminant(self) != mem::discriminant(next)
    }

    pub(crate) fn validate(&self) -> Result<(), CoreError> {
        if let Self::InMemoryBash {
            unavailable_capabilities,
        } = self
        {
            for (index, capability) in unavailable_capabilities.iter().enumerate() {
                if unavailable_capabilities[..index].contains(capability) {
                    return Err(CoreError::invalid_configuration(
                        "settings.tools.command_environment.unavailable_capabilities",
                        "unavailable_capabilities must not repeat a capability",
                    ));
                }
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn command_environment_uses_tagged_snake_case_modes() {
        // Prepare
        let environments = [
            (CommandEnvironment::Disabled, "disabled"),
            (CommandEnvironment::Unix, "unix"),
            (CommandEnvironment::GitBash, "git_bash"),
            (CommandEnvironment::PowerShell, "powershell"),
            (CommandEnvironment::in_memory_bash(), "in_memory_bash"),
        ];

        // Do
        let encoded = environments
            .iter()
            .map(|(environment, _)| serde_json::to_value(environment).unwrap())
            .collect::<Vec<_>>();

        // Assert
        let expected = environments
            .iter()
            .map(|(_, mode)| json!({"mode": mode}))
            .collect::<Vec<_>>();
        assert_eq!(encoded, expected);
    }

    #[test]
    fn in_memory_bash_omits_empty_unavailable_capabilities_and_round_trips_declared_ones() {
        let default_env: CommandEnvironment =
            serde_json::from_value(json!({"mode": "in_memory_bash"})).unwrap();
        assert_eq!(default_env, CommandEnvironment::in_memory_bash());
        assert_eq!(
            serde_json::to_value(&default_env).unwrap(),
            json!({"mode": "in_memory_bash"})
        );
        assert_eq!(
            default_env.bash_description(false).as_deref(),
            Some(IN_MEMORY_BASH_DESCRIPTION)
        );

        let with_caps_json = json!({
            "mode": "in_memory_bash",
            "unavailable_capabilities": ["network", "archives", "timing", "binary_documents"],
        });
        let with_caps: CommandEnvironment = serde_json::from_value(with_caps_json.clone()).unwrap();
        assert_eq!(serde_json::to_value(&with_caps).unwrap(), with_caps_json);
        assert!(with_caps.validate().is_ok());

        let unknown_cap = serde_json::from_value::<CommandEnvironment>(json!({
            "mode": "in_memory_bash",
            "unavailable_capabilities": ["unknown"],
        }));
        assert!(unknown_cap.is_err());

        let unknown_field = serde_json::from_value::<CommandEnvironment>(json!({
            "mode": "in_memory_bash",
            "extra": true,
        }));
        assert!(unknown_field.is_err());
    }

    #[test]
    fn only_a_shell_that_runs_background_processes_advises_the_process_tools() {
        // Prepare
        let environments = [
            CommandEnvironment::Disabled,
            CommandEnvironment::Unix,
            CommandEnvironment::GitBash,
            CommandEnvironment::PowerShell,
            CommandEnvironment::in_memory_bash(),
        ];

        for environment in environments {
            for background in [false, true] {
                // Do
                let advice = environment.background_advice(background);

                // Assert
                let advised = background
                    && matches!(
                        environment,
                        CommandEnvironment::Unix
                            | CommandEnvironment::GitBash
                            | CommandEnvironment::PowerShell
                    );
                assert_eq!(advice.is_some(), advised, "{environment:?} {background}");
                if let Some(advice) = advice {
                    assert!(advice.timeout_note_advice.contains("tools.process.start"));
                    assert!(advice.shell_guidance.contains("tools.process.start"));
                }
            }
        }
    }
}
