//! What `initialize` told this client about the app server.

use std::sync::atomic::Ordering;

use super::{CliAuthMechanism, Client};
use crate::shell_syntax::ShellSyntax;

impl Client {
    /// The app-server's own pid, as `initialize` reported it; `None` when the
    /// server did not send one (a pre-contract or replay server).
    pub fn server_pid(&self) -> Option<u32> {
        match self.server_pid.load(Ordering::Relaxed) {
            0 => None,
            pid => Some(pid),
        }
    }

    /// Record the app-server's pid from its `initialize` response.
    pub fn set_server_pid(&self, pid: u32) {
        self.server_pid.store(pid, Ordering::Relaxed);
    }

    /// The server-bound CLI auth mechanism, if reported by `initialize` or
    /// rebound by setup on this connection.
    pub fn cli_auth_mechanism(&self) -> Option<CliAuthMechanism> {
        CliAuthMechanism::from_u8(self.cli_auth_mechanism.load(Ordering::Relaxed))
    }

    /// Record the server-bound CLI auth mechanism for this connection.
    pub fn set_cli_auth_mechanism(&self, mechanism: CliAuthMechanism) {
        self.cli_auth_mechanism
            .store(mechanism as u8, Ordering::Relaxed);
    }

    /// The `!` shell's quoting syntax, when `initialize` named it.
    pub fn shell_syntax(&self) -> Option<ShellSyntax> {
        ShellSyntax::from_u8(self.shell_syntax.load(Ordering::Relaxed))
    }

    /// Record the `!` shell's quoting syntax from `initialize`.
    pub fn set_shell_syntax(&self, syntax: ShellSyntax) {
        self.shell_syntax.store(syntax as u8, Ordering::Relaxed);
    }
}
