//! `vibe status` and `vibe stop`: no app server is started, and every build's servers answer.

#[cfg(not(unix))]
use other as platform;
#[cfg(unix)]
use unix as platform;

pub use platform::{run_status, run_stop};

/// D15: `vibe status` and `vibe stop` are commands while the shared app server is requested, or
/// while one is still registered (turned off since); otherwise the word stays a prompt.
pub fn commands_apply() -> bool {
    use crate::utils::startup_cache::{shared_app_server_requested, SharedAppServerFlag};

    // Runs before `~/.vibe/.env` is loaded, so a flag set there is read from the file.
    struct EnvWithDotenv;
    impl crate::terminal_detect::EnvSource for EnvWithDotenv {
        fn get(&self, name: &str) -> Option<String> {
            crate::credentials::dotenv::value_with_dotenv(name)
        }
    }
    shared_app_server_requested(&EnvWithDotenv, SharedAppServerFlag::load())
        || platform::registered()
}

/// D15: `vibe status` and `vibe stop` take no session option, which used to apply to the prompt
/// "status" or "stop". The refusal when `matches` holds one: before the command, named by its
/// long form, or anything after it, which the command's hidden `rest` collects.
pub fn session_options_refusal(
    command: &clap::Command,
    matches: &clap::ArgMatches,
) -> Option<String> {
    use clap::parser::ValueSource;

    let (name, sub) = matches
        .subcommand()
        .filter(|(name, _)| matches!(*name, "status" | "stop"))?;
    let mut given: Vec<String> = command
        .get_arguments()
        .filter(|arg| matches.value_source(arg.get_id().as_str()) == Some(ValueSource::CommandLine))
        .map(|arg| match arg.get_long() {
            Some(long) => format!("--{long}"),
            None => arg.get_id().to_string(),
        })
        .collect();
    if let Some(first) = sub.get_many::<String>("rest").into_iter().flatten().next() {
        if !given.contains(first) {
            given.push(first.clone());
        }
    }
    if given.is_empty() {
        return None;
    }
    Some(format!(
        "`vibe {name}` takes no session option ({}). To send \"{name}\" as a prompt, put `--` before it: `vibe [options] -- {name}`.",
        given.join(", ")
    ))
}

#[cfg(unix)]
mod unix {
    use std::process::ExitCode;

    use crate::shared_server::hello::SharedSession;
    use crate::shared_server::status::Scope;
    use crate::shared_server::stop::{stop, StopOptions, StopTimings};

    /// Show the shared app servers and their sessions.
    pub async fn run_status() -> ExitCode {
        let scope = match scope() {
            Ok(scope) => scope,
            Err(error) => return fail("status", &error),
        };
        match crate::shared_server::status::status(&scope, &mut std::io::stdout()).await {
            Ok(true) => ExitCode::SUCCESS,
            Ok(false) => ExitCode::from(1),
            Err(error) => fail("status", &error.into()),
        }
    }

    /// Stop the shared app servers: `yes` skips the confirmation, `force` also ends a server
    /// that does not answer or does not exit.
    pub async fn run_stop(yes: bool, force: bool) -> ExitCode {
        let scope = match scope() {
            Ok(scope) => scope,
            Err(error) => return fail("stop", &error),
        };
        let options = StopOptions { yes, force };
        let mut confirm = confirm_on_terminal;
        let stopped = stop(
            &scope,
            options,
            StopTimings::default(),
            &mut confirm,
            &mut std::io::stdout(),
        )
        .await;
        match stopped {
            Ok(true) => ExitCode::SUCCESS,
            Ok(false) => ExitCode::from(1),
            Err(error) => fail("stop", &error.into()),
        }
    }

    /// A registration that cannot be read may be a running server, so it counts; a registry
    /// that cannot be read counts as none: the word stays a prompt.
    pub fn registered() -> bool {
        scope().is_ok_and(|scope| {
            crate::shared_server::registry::shared_servers(&scope.registry, &scope.host)
                .is_ok_and(|registry| registry.any())
        })
    }

    fn scope() -> anyhow::Result<Scope> {
        use anyhow::Context;

        let vibe_home = crate::utils::paths::vibe_home().context("cannot find the Vibe home")?;
        Ok(Scope {
            registry: crate::shared_server::registry::registry_dir(&vibe_home),
            host: crate::shared_server::registry::Host::current(),
            build: std::env::var("VIBE_APP_SERVER_BUILD").unwrap_or_default(),
        })
    }

    /// Ask on the terminal; no terminal is a no. The question goes to stderr, so it shows while
    /// stdin waits even when stdout is piped (`vibe stop | tee log`).
    fn confirm_on_terminal(_sessions: &[SharedSession]) -> bool {
        use std::io::{IsTerminal, Write};

        if !std::io::stdin().is_terminal() {
            return false;
        }
        eprint!(
            "Stop it now? These turns stop as when you close the CLI, and can be resumed. [y/N] "
        );
        let _ = std::io::stderr().flush();
        let mut answer = String::new();
        if std::io::stdin().read_line(&mut answer).is_err() {
            return false;
        }
        matches!(answer.trim().to_ascii_lowercase().as_str(), "y" | "yes")
    }

    fn fail(command: &str, error: &anyhow::Error) -> ExitCode {
        eprintln!("vibe {command}: {error:#}");
        ExitCode::from(1)
    }
}

#[cfg(not(unix))]
mod other {
    use std::process::ExitCode;

    pub async fn run_status() -> ExitCode {
        unsupported()
    }

    pub async fn run_stop(_yes: bool, _force: bool) -> ExitCode {
        unsupported()
    }

    pub fn registered() -> bool {
        false
    }

    fn unsupported() -> ExitCode {
        println!(
            "The shared app server does not run on Windows yet: there is nothing to show or stop."
        );
        ExitCode::SUCCESS
    }
}
