//! Telemetry event names, identical across every Vibe emitter so the datalake
//! sees one stream per event regardless of which client produced it.

pub const STARTUP: &str = "vibe.startup";
pub const VERSION_UPDATED: &str = "vibe.version.updated";
pub const SLASH_COMMAND_USED: &str = "vibe.slash_command_used";
pub const MODEL_SELECTION_OPENED: &str = "vibe.model_selection.opened";
pub const MODEL_SELECTION_SELECTED: &str = "vibe.model_selection.selected";
/// `/model` listed plan-locked models with the upgrade link; Desktop sends the same names.
pub const UPSELL_RENDERED: &str = "vibe.upsell.rendered";
/// Enter opened, or `c` copied, the upgrade link of a locked model.
pub const UPSELL_CTA_CLICKED: &str = "vibe.upsell.cta_clicked";
pub const API_KEY_OPENED: &str = "vibe.api_key.opened";
pub const API_KEY_DONE: &str = "vibe.api_key.done";
pub const AT_MENTION_INSERTED: &str = "vibe.at_mention_inserted";
pub const USER_COPIED_TEXT: &str = "vibe.user_copied_text";
pub const USER_CANCELLED_ACTION: &str = "vibe.user_cancelled_action";
pub const SESSION_BRANCHED: &str = "vibe.session_branched";
pub const VOICE_MODE_TOGGLED: &str = "vibe.voice_mode_toggled";
pub const RAW_MODE_TOGGLED: &str = "vibe.raw_mode_toggled";
pub const APPROVAL_PATHS_TOGGLED: &str = "vibe.approval_paths.toggled";
pub const RAIL_WINDOW_TOGGLED: &str = "vibe.rail_window.toggled";
pub const VIM_NORMAL_MODE_ENTERED: &str = "vibe.vim_normal_mode_entered";
/// Ctrl+X entered keyboard navigation mode.
pub const NAVIGATION_MODE_STARTED: &str = "vibe.navigation_mode.started";
pub const TMUX_MOUSE_HINT_RENDERED: &str = "vibe.tmux_mouse_hint.rendered";
pub const TMUX_MOUSE_HINT_DISABLED: &str = "vibe.tmux_mouse_hint.disabled";
/// The code preview popup was first painted, so the user saw it.
pub const CODE_PREVIEW_OPENED: &str = "vibe.code_preview.opened";
/// A code preview attempt ended: `success` once seen, `error` on a failed read, else `cancelled`.
pub const CODE_PREVIEW_DONE: &str = "vibe.code_preview.done";
pub const TRUSTED_FOLDER_UPDATED: &str = "vibe.trusted_folder.updated";
/// A `loops/*` change from the `/loop` manager settled; Desktop sends the same name and schema.
pub const SCHEDULE_DONE: &str = "vibe.schedule.done";
pub const HOOK_UPDATED: &str = "vibe.hook.updated";
pub const TRANSCRIPTION_START: &str = "vibe.audio.transcription.start";
pub const TRANSCRIPTION_CANCEL: &str = "vibe.audio.transcription.cancel_recording";
pub const TRANSCRIPTION_DONE: &str = "vibe.audio.transcription.done";
pub const TRANSCRIPTION_ERROR: &str = "vibe.audio.transcription.error";
pub const READ_ALOUD_REQUESTED: &str = "vibe.read_aloud.requested";
pub const READ_ALOUD_PLAY_STARTED: &str = "vibe.read_aloud.play_started";
pub const READ_ALOUD_ENDED: &str = "vibe.read_aloud.ended";
/// A `/cd` ended: `status` success, cancelled or error, with a `reason` when it did not move.
pub const SESSION_RELOCATION_DONE: &str = "vibe.session_relocation.done";
/// The Sessions page, the list of every session, opened.
pub const SESSION_SEARCH_OPENED: &str = "vibe.session_search.opened";
/// An action on a session row of that list (open, new, archive, rename, filters).
pub const SESSION_SEARCH_SELECTED: &str = "vibe.session_search.selected";
/// Phase 1 OIDC soft-migration prompt was shown to an eligible CLI API-key user.
pub const OIDC_MIGRATION_PROMPT_SHOWN: &str = "vibe.oidc_migration.prompt_shown";
/// User chose an action (`accept`, `later`, `quit`, `switch_to_device`) on the OIDC migration prompt.
pub const OIDC_MIGRATION_PROMPT_ACTION: &str = "vibe.oidc_migration.prompt_action";
/// End-to-end outcome of an accepted OIDC soft-migration attempt and local API key removal state.
pub const OIDC_MIGRATION_OUTCOME: &str = "vibe.oidc_migration.outcome";
/// Interactive 401 -> OIDC sign-in recovery prompt was shown.
pub const OIDC_RECOVERY_PROMPT_SHOWN: &str = "vibe.oidc_recovery.prompt_shown";
/// User chose an action (`switch_to_device`) during the 401 -> OIDC sign-in recovery prompt.
pub const OIDC_RECOVERY_PROMPT_ACTION: &str = "vibe.oidc_recovery.prompt_action";
/// End-to-end outcome of a 401 -> OIDC sign-in recovery prompt.
pub const OIDC_RECOVERY_OUTCOME: &str = "vibe.oidc_recovery.outcome";
/// A `/skills` change answered, success or error, as are the four after it.
pub const SKILL_IMPORTED: &str = "vibe.skill.imported";
pub const SKILL_UPDATED: &str = "vibe.skill.updated";
pub const SKILL_REMOVED: &str = "vibe.skill.removed";
pub const SKILL_TOGGLED: &str = "vibe.skill.toggled";
pub const SKILL_DELETED: &str = "vibe.skill.deleted";
/// A skill's page in `/skills` shown.
pub const SKILL_VIEWED: &str = "vibe.skill.viewed";
/// A local skill's `SKILL.md` opened in the editor from `/skills`.
pub const SKILL_OPENED: &str = "vibe.skill.opened";
/// `/skills` left the skill creator in the composer for a new skill.
pub const SKILL_CREATION_STARTED: &str = "vibe.skill.creation.started";
/// The Shared tab of `/skills` shown with its catalog answered, once per opening.
pub const SKILL_CATALOG_VIEWED: &str = "vibe.skill_catalog.viewed";
/// A session start announced newer versions of pinned shared skills.
pub const SKILL_UPDATE_NOTICE_RENDERED: &str = "vibe.skill_update_notice.rendered";
