//! The first frame's config: cached user settings, static placeholders for runtime values.

use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::server::{AgentSafety, AgentSummary, ApprovalPolicySummary, RuntimeSnapshot};
use crate::skill::Skill;
use crate::terminal_detect::EnvSource;
use crate::utils::env::read_bool;
use crate::utils::paths;

const SCHEMA_VERSION: u32 = 10;
const FILE_NAME: &str = "ui_startup_config.json";
/// Caches larger than this are ignored before parsing.
const MAX_FILE_BYTES: usize = 1024 * 1024;
/// Agent a fresh install starts on (the config's `default_agent` default).
const DEFAULT_AGENT: &str = "default";
/// Policy a fresh install starts on (the config's `default_approval_policy` default).
const DEFAULT_APPROVAL_POLICY: &str = "accept-edits";

/// The default agent, used until the server's snapshot lands.
fn builtin_agents() -> Vec<AgentSummary> {
    vec![AgentSummary {
        name: DEFAULT_AGENT.into(),
        display_name: "Default".into(),
        ..Default::default()
    }]
}

/// Cycleable builtin policies in the server's order, used until its snapshot lands.
fn builtin_approval_policies() -> Vec<ApprovalPolicySummary> {
    [
        ("ask", "Ask", AgentSafety::Neutral),
        (
            DEFAULT_APPROVAL_POLICY,
            "Accept Edits",
            AgentSafety::Destructive,
        ),
        ("smart-approve", "Smart Approve", AgentSafety::Smart),
        ("auto-approve", "Auto Approve", AgentSafety::Yolo),
    ]
    .into_iter()
    .map(|(name, display_name, safety)| ApprovalPolicySummary {
        name: name.into(),
        display_name: display_name.into(),
        safety,
        ..Default::default()
    })
    .collect()
}

pub fn read_skills(response: &Value) -> Vec<Skill> {
    let Some(skills) = response
        .pointer("/runtime/skills")
        .and_then(Value::as_array)
    else {
        return Vec::new();
    };
    skills.iter().filter_map(Skill::from_wire).collect()
}

/// Only the user settings reach the disk; the runtime values start as placeholders.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct StartupConfig {
    /// A file without it reads as `0`, which no release writes.
    #[serde(default)]
    pub schema_version: u32,
    pub theme: String,
    pub disable_welcome_banner_animation: bool,
    pub disable_selection_animation: bool,
    /// Whether a mouse selection copies itself on release.
    pub autocopy_to_clipboard: bool,
    pub enable_mouse_capture: bool,
    pub enable_file_autocomplete: bool,
    pub file_watcher_for_autocomplete: bool,
    pub cursor_blink: bool,
    pub show_dangerous_directory_warning: bool,
    /// Whether update checks run (`enable_update_checks`).
    pub enable_update_checks: bool,
    /// Whether update checks use the OS trust store (ADR 0015).
    pub enable_system_trust_store: bool,
    /// The config's `experimental_shared_app_server` this launch got. Older
    /// CLIs read it for their next launch; this one reads the value the file
    /// keeps for its account ([`ACCOUNTS_KEY`]). Additive: older entries are
    /// off.
    #[serde(flatten)]
    pub shared_app_server: SharedAppServerFlag,
    #[serde(skip)]
    pub server_version: String,
    /// Empty until the runtime lands; the banner shows a loading placeholder.
    #[serde(skip)]
    pub active_model: String,
    #[serde(skip)]
    pub active_model_display_name: String,
    /// Whether images are supported: model vision or a backend image describer.
    #[serde(skip)]
    pub images_supported: bool,
    /// Configured default used to choose the startup label from `agents`.
    #[serde(skip)]
    pub default_agent: String,
    #[serde(skip)]
    pub agents: Vec<AgentSummary>,
    /// Configured default used to choose the startup label from `approval_policies`.
    #[serde(skip)]
    pub default_approval_policy: String,
    /// The cycleable approval policies, so Shift+Tab works before the snapshot lands.
    #[serde(skip)]
    pub approval_policies: Vec<ApprovalPolicySummary>,
    #[serde(skip)]
    pub skills: Vec<Skill>,
    #[serde(skip)]
    pub context_window: u64,
    /// Whether the narrator requests turn summaries.
    #[serde(skip)]
    pub narrator_enabled: bool,
}

impl Default for StartupConfig {
    fn default() -> Self {
        Self {
            schema_version: SCHEMA_VERSION,
            theme: "auto".into(),
            disable_welcome_banner_animation: false,
            disable_selection_animation: false,
            autocopy_to_clipboard: true,
            enable_mouse_capture: true,
            enable_file_autocomplete: true,
            file_watcher_for_autocomplete: true,
            cursor_blink: true,
            show_dangerous_directory_warning: true,
            enable_update_checks: true,
            enable_system_trust_store: false,
            shared_app_server: SharedAppServerFlag::default(),
            server_version: env!("CARGO_PKG_VERSION").into(),
            active_model: String::new(),
            active_model_display_name: String::new(),
            images_supported: false,
            default_agent: DEFAULT_AGENT.into(),
            agents: builtin_agents(),
            default_approval_policy: DEFAULT_APPROVAL_POLICY.into(),
            approval_policies: builtin_approval_policies(),
            skills: Vec::new(),
            context_window: 0,
            narrator_enabled: false,
        }
    }
}

impl StartupConfig {
    pub fn load() -> Option<Self> {
        cache_file().as_deref().and_then(Self::load_from)
    }

    /// The cached settings, whatever release wrote them; only the schema must match.
    pub fn load_from(path: &Path) -> Option<Self> {
        let body = fs::read(path).ok()?;
        if body.len() > MAX_FILE_BYTES {
            return None;
        }
        let cache: Self = serde_json::from_slice(&body).ok()?;
        (cache.schema_version == SCHEMA_VERSION).then_some(cache)
    }

    /// This config's settings, with its `#[serde(skip)]` runtime values back to the placeholders.
    pub fn settings_only(&self) -> Self {
        serde_json::to_value(self)
            .and_then(serde_json::from_value)
            .unwrap_or_default()
    }

    /// The thinking level `active_model` carries after its display name, if any.
    pub fn active_thinking(&self) -> Option<&str> {
        let model = self.active_model.strip_suffix(']')?;
        model.rsplit_once('[').map(|(_, level)| level)
    }

    /// Writes this launch's values, its shared app server flag under the
    /// account of this process's environment, which is the one its server
    /// resolved the config for: a shared server builds each connection's
    /// config from the CLI's environment.
    pub fn update_cache(&self) -> io::Result<bool> {
        let Some(path) = cache_file() else {
            return Ok(false);
        };
        self.update_at(&path, &account_tag(&crate::terminal_detect::Env))
    }

    /// Writes this entry at `path`, with `account`'s shared app server flag
    /// put first among those the file keeps per account ([`ACCOUNTS_KEY`]).
    /// False when the file already holds the same bytes. The file is
    /// replaced whole, so a CLI starting meanwhile reads the old one or the
    /// new one, never a part.
    pub fn update_at(&self, path: &Path, account: &str) -> io::Result<bool> {
        let kept = SharedAppServerFlag::accounts_from(path);
        let accounts = with_account(kept, account, self.shared_app_server);
        let mut entry = serde_json::to_value(self)?;
        if let Value::Object(fields) = &mut entry {
            fields.insert(ACCOUNTS_KEY.into(), serde_json::to_value(accounts)?);
        }
        let mut body = serde_json::to_vec_pretty(&entry)?;
        body.push(b'\n');
        let same_size = fs::metadata(path).is_ok_and(|meta| meta.len() == body.len() as u64);
        if same_size && fs::read(path).is_ok_and(|existing| existing == body) {
            return Ok(false);
        }
        let parent = path
            .parent()
            .ok_or_else(|| io::Error::other("the startup cache has no directory"))?;
        fs::create_dir_all(parent)?;
        let mut staged = tempfile::NamedTempFile::new_in(parent)?;
        staged.write_all(&body)?;
        staged.persist(path)?;
        Ok(true)
    }

    pub fn from_runtime(server_version: &str, response: &Value) -> Option<Self> {
        let runtime = RuntimeSnapshot::read(response)?;
        let config = runtime.config?;
        let model = config.active_model?;
        let model_name = model.display_name?;
        let thinking = model.thinking?;
        Some(Self {
            schema_version: SCHEMA_VERSION,
            server_version: server_version.to_owned(),
            theme: config.theme?,
            disable_welcome_banner_animation: config.disable_welcome_banner_animation,
            disable_selection_animation: config.disable_selection_animation,
            autocopy_to_clipboard: config.autocopy_to_clipboard,
            enable_mouse_capture: config.enable_mouse_capture,
            enable_file_autocomplete: config.enable_file_autocomplete,
            file_watcher_for_autocomplete: config.file_watcher_for_autocomplete,
            cursor_blink: config.cursor_blink,
            show_dangerous_directory_warning: config.show_dangerous_directory_warning,
            active_model: format!("{model_name}[{thinking}]"),
            active_model_display_name: model_name,
            images_supported: config
                .images_supported
                .or(model.supports_images)
                .unwrap_or(false),
            default_agent: config.default_agent.unwrap_or_else(|| DEFAULT_AGENT.into()),
            agents: runtime.agents.unwrap_or_else(builtin_agents),
            default_approval_policy: config
                .default_approval_policy
                .unwrap_or_else(|| DEFAULT_APPROVAL_POLICY.into()),
            approval_policies: runtime
                .approval_policies
                .unwrap_or_else(builtin_approval_policies),
            skills: read_skills(response),
            context_window: runtime.context_window,
            narrator_enabled: config.narrator_enabled,
            enable_update_checks: config.enable_update_checks,
            enable_system_trust_store: config.enable_system_trust_store,
            shared_app_server: SharedAppServerFlag {
                on: config.experimental_shared_app_server,
                enforced: config.experimental_shared_app_server_enforced,
            },
        })
    }
}

/// Turns the shared app server on (`1`) or off (`0`) for one launch, over
/// the user's config but never over the organization's.
pub const SHARED_APP_SERVER_ENV: &str = "VIBE_EXPERIMENTAL_SHARED_APP_SERVER";

/// The cached `experimental_shared_app_server`, and whether the
/// organization's config set it.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize, Deserialize)]
pub struct SharedAppServerFlag {
    #[serde(default, rename = "sharedAppServer")]
    pub on: bool,
    #[serde(default, rename = "sharedAppServerEnforced")]
    pub enforced: bool,
}

impl SharedAppServerFlag {
    /// The flag the startup cache keeps for the account `env` selects
    /// ([`account_tag`]), whatever release wrote it and however old it is:
    /// the setting does not depend on the version, so an opted-in user keeps
    /// it across upgrades. Only the cache's schema must match. When the cache
    /// has no value for that account, another account's does not apply, as
    /// GrowthBook and the organization's config may give it another value,
    /// except an organization's enforced off, which the last launch wrote
    /// (`sharedAppServer`): the shared server stays off rather than let
    /// [`SHARED_APP_SERVER_ENV`] turn it on over the organization, until
    /// this account's own launch writes its value. None otherwise.
    pub fn load_for(env: &dyn EnvSource) -> Option<Self> {
        let path = cache_file()?;
        Self::load_from(&path, &account_tag(env))
    }

    pub fn load_from(path: &Path, account: &str) -> Option<Self> {
        let cached = CachedFlags::read(path)?;
        cached
            .accounts
            .into_iter()
            .find(|entry| entry.account == account)
            .map(|entry| entry.flag)
            .or_else(|| cached.last.forced_off().then_some(cached.last))
    }

    /// Whether the organization's config turned it off.
    fn forced_off(self) -> bool {
        self.enforced && !self.on
    }

    fn accounts_from(path: &Path) -> Vec<AccountFlag> {
        CachedFlags::read(path)
            .map(|cached| cached.accounts)
            .unwrap_or_default()
    }
}

/// The shared app server flags the startup cache holds.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct CachedFlags {
    schema_version: u32,
    /// The last launch's, whatever its account.
    #[serde(flatten)]
    last: SharedAppServerFlag,
    /// [`ACCOUNTS_KEY`]. Additive: older entries keep none.
    #[serde(default, rename = "sharedAppServerAccounts")]
    accounts: Vec<AccountFlag>,
}

impl CachedFlags {
    /// The flags of the cache at `path`; None when its schema differs or it
    /// cannot be read.
    fn read(path: &Path) -> Option<Self> {
        let body = fs::read(path).ok()?;
        if body.len() > MAX_FILE_BYTES {
            return None;
        }
        let cached: Self = serde_json::from_slice(&body).ok()?;
        (cached.schema_version == SCHEMA_VERSION).then_some(cached)
    }
}

/// How many accounts the cache keeps a flag for.
pub const MAX_CACHED_ACCOUNTS: usize = 4;
/// The cache's list of [`AccountFlag`], the latest written first, which the
/// next launch reads for its own account ([`account_tag`]): GrowthBook and
/// the organization's config give each account its own value. Kept beside
/// [`StartupConfig`], which holds only this launch's values.
pub const ACCOUNTS_KEY: &str = "sharedAppServerAccounts";

/// The shared app server flag one account's app server reported.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct AccountFlag {
    /// [`account_tag`] of the environment the CLI that wrote it ran in.
    pub account: String,
    #[serde(flatten)]
    pub flag: SharedAppServerFlag,
}

/// `accounts` with `account`'s flag set to `flag`, first, keeping at most
/// [`MAX_CACHED_ACCOUNTS`] (the least recently written go).
fn with_account(
    mut accounts: Vec<AccountFlag>,
    account: &str,
    flag: SharedAppServerFlag,
) -> Vec<AccountFlag> {
    accounts.retain(|entry| entry.account != account);
    accounts.insert(
        0,
        AccountFlag {
            account: account.to_owned(),
            flag,
        },
    );
    accounts.truncate(MAX_CACHED_ACCOUNTS);
    accounts
}

/// The variables that choose which Mistral account a launch uses, so which
/// value GrowthBook and the organization's config give the flag: the API
/// key, the sign-in mechanism, and the OIDC provider and tenant. What the
/// keyring or a stored sign-in holds is the same for every launch of one
/// Vibe home until it changes, and the launch after a change writes the
/// new account's value under the same tag.
const ACCOUNT_VARIABLES: [&str; 7] = [
    "MISTRAL_API_KEY",
    "VIBE_AUTH_MECHANISM",
    "VIBE_CLI_OIDC_ISSUER",
    "VIBE_CLI_OIDC_CLIENT_ID",
    "VIBE_CLI_OIDC_AUDIENCE",
    "VIBE_CLI_OIDC_ORGANIZATION_ID",
    "VIBE_CLI_OIDC_WORKSPACE_ID",
];

/// Names the account `env` selects without storing what selects it: the
/// first 16 hex of a SHA-256 over [`ACCOUNT_VARIABLES`], each `NAME=value`
/// and NUL-terminated, an unset or empty one as `NAME`. An API key cannot be
/// read back from it.
pub fn account_tag(env: &dyn EnvSource) -> String {
    use sha2::{Digest, Sha256};

    let mut digest = Sha256::new();
    digest.update(b"vibe-shared-app-server-account-v1\0");
    for name in ACCOUNT_VARIABLES {
        digest.update(name.as_bytes());
        if let Some(value) = env.get(name).filter(|value| !value.is_empty()) {
            digest.update(b"=");
            digest.update(value.as_bytes());
        }
        digest.update([0]);
    }
    let hex: String = digest
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    hex[..16].to_owned()
}

/// Whether this launch asks for the shared app server. The organization's
/// cached value wins; otherwise [`SHARED_APP_SERVER_ENV`], when it reads as
/// a boolean; otherwise the cached value of the user's config or, when it
/// sets none, of GrowthBook; otherwise off. `cached` is the value cached for
/// this launch's account ([`SharedAppServerFlag::load_for`]). The cache lags
/// a config or GrowthBook change by one launch, and an account's first
/// launch has no cached value.
pub fn shared_app_server_requested(
    env: &dyn EnvSource,
    cached: Option<SharedAppServerFlag>,
) -> bool {
    let cached = cached.unwrap_or_default();
    if cached.enforced {
        return cached.on;
    }
    env.get(SHARED_APP_SERVER_ENV)
        .as_deref()
        .and_then(read_bool)
        .unwrap_or(cached.on)
}

fn cache_file() -> Option<PathBuf> {
    paths::vibe_home().map(|home| home.join(FILE_NAME))
}
