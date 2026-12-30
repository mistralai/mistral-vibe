//! Which app server a launch runs on, as the closed set its Sentry tags and `vibe.startup` carry.

use std::collections::BTreeMap;

/// Handed to a private child, so the app server's crash reports name its mode too.
pub const MODE_ENV: &str = "VIBE_APP_SERVER_MODE";
/// Handed with `MODE_ENV`: the gate or fallback reason code, never free text.
pub const MODE_REASON_ENV: &str = "VIBE_APP_SERVER_MODE_REASON";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ServerMode {
    Shared,
    /// Never asked for the shared server: the gate that kept it private, None on a launch path
    /// that has no gates (`--worktree`, `--setup`).
    Private(Option<&'static str>),
    /// Asked for the shared server and fell back: the fallback reason code.
    PrivateFallback(String),
}

impl Default for ServerMode {
    fn default() -> Self {
        Self::Private(None)
    }
}

impl ServerMode {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Shared => "shared",
            Self::Private(_) => "private",
            Self::PrivateFallback(_) => "private_fallback",
        }
    }

    pub fn reason(&self) -> Option<&str> {
        match self {
            Self::Shared => None,
            Self::Private(reason) => *reason,
            Self::PrivateFallback(reason) => Some(reason),
        }
    }

    /// `app_server_mode`, and `app_server_reason` when there is one.
    pub fn tags(&self) -> BTreeMap<String, String> {
        let mut tags = BTreeMap::from([("app_server_mode".to_owned(), self.name().to_owned())]);
        if let Some(reason) = self.reason() {
            tags.insert("app_server_reason".to_owned(), reason.to_owned());
        }
        tags
    }

    /// The mode once onboarding moved the session to a private child: a shared launch becomes
    /// private (`onboarding`); a private one keeps its reason.
    pub fn after_onboarding(&self) -> Self {
        match self {
            Self::Shared => Self::Private(Some("onboarding")),
            other => other.clone(),
        }
    }

    /// Tags every later crash report of this launch, held ones too, dropping a stale reason;
    /// a later rebind keeps the scope.
    pub fn tag_crash_reports(&self) {
        let (mode, reason) = (self.name(), self.reason().map(str::to_owned));
        sentry::configure_scope(|scope| {
            scope.set_tag("app_server_mode", mode);
            match reason {
                Some(reason) => scope.set_tag("app_server_reason", reason),
                None => scope.remove_tag("app_server_reason"),
            }
        });
    }

    /// The variables a private child of this mode gets; none for the shared server.
    pub fn child_env(&self) -> Vec<(&'static str, String)> {
        if *self == Self::Shared {
            return Vec::new();
        }
        let mut env = vec![(MODE_ENV, self.name().to_owned())];
        if let Some(reason) = self.reason() {
            env.push((MODE_REASON_ENV, reason.to_owned()));
        }
        env
    }
}
