//! `initialize.environment`: the CLI's environment and start folder, for the sessions it opens.

use std::collections::BTreeMap;
use std::ffi::OsString;

use serde::Serialize;

/// The connection environment the shared server copies into each session.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct ConnectionEnvironment {
    pub vars: BTreeMap<String, String>,
    pub cwd: String,
}

/// The server's private variables, which never come from a client.
const PRIVATE_PREFIXES: [&str; 2] = ["VIBE_APP_SERVER_", "VIBE_SHARED_"];

/// `vars` without the server's private variables, the `.env`-loaded keys (the
/// server reads `.env` itself) and Windows' hidden `=X:` names; non-UTF-8 entries are skipped.
pub fn connection_environment<I>(
    vars: I,
    dotenv_keys: &[String],
    cwd: &str,
) -> ConnectionEnvironment
where
    I: IntoIterator<Item = (OsString, OsString)>,
{
    let mut kept = BTreeMap::new();
    for (name, value) in vars {
        let (Some(name), Some(value)) = (name.to_str(), value.to_str()) else {
            tracing::debug!("shared app server: skipping a non-UTF-8 environment variable");
            continue;
        };
        if name.is_empty()
            || name.starts_with('=')
            || PRIVATE_PREFIXES
                .iter()
                .any(|prefix| name.starts_with(prefix))
            || dotenv_keys.iter().any(|key| key == name)
        {
            continue;
        }
        kept.insert(name.to_owned(), value.to_owned());
    }
    ConnectionEnvironment {
        vars: kept,
        cwd: cwd.to_owned(),
    }
}

/// The process's own environment, for the connection it opens now.
pub fn current(cwd: &str) -> ConnectionEnvironment {
    connection_environment(
        std::env::vars_os(),
        &crate::credentials::dotenv::dotenv_set_keys(),
        cwd,
    )
}
