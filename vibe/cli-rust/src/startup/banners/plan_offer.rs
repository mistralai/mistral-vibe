//! Pro-plan call-to-action rendering for `AccountView.planOffer`.

use serde_json::Value;

use crate::commands::provider_auth::{active_credential_source, ActiveCredentialSource};

/// The title of the boxes the plan offers show in.
pub const PLAN_OFFER_TITLE: &str = "Vibe Pro plan";

/// `AccountView.planOffer` as a call to action.
pub struct PlanOffer {
    pub switch_key: bool,
    /// The Vibe Pro plans page, or the Vibe Pro key page for a `switch_api_key` offer.
    pub url: String,
    pub text: String,
}

/// The call to action for `AccountView.planOffer`, if any.
/// When `auth` (`providerAuth/read`) is present on a `switch_api_key` offer,
/// names the active credential source and explicitly warns when the shell
/// environment (`process_env`, not held by setup) overrides any saved sign-in.
pub fn plan_offer(account: &Value, auth: Option<&Value>) -> Option<PlanOffer> {
    let offer = account.get("planOffer")?;
    let url = offer.get("url")?.as_str()?;
    let switch_key = offer.get("kind").and_then(Value::as_str) == Some("switch_api_key");
    let text = if switch_key {
        switch_key_text(url, auth.and_then(active_credential_source).as_ref())
    } else {
        format!("Unlock more with Vibe - [Upgrade to Vibe Pro]({url})")
    };
    Some(PlanOffer {
        switch_key,
        url: url.to_owned(),
        text,
    })
}

fn switch_key_text(url: &str, source: Option<&ActiveCredentialSource>) -> String {
    let default_action = format!(
        "To use your plan, quit and run `vibe --setup`, then choose the recommended \
         sign-in option. Or copy your [Vibe Pro API key]({url}), choose **Use an API key** \
         and paste it."
    );
    let Some(source) = source else {
        return format!("You have Vibe Pro, but this API key does not use it.\n\n{default_action}");
    };
    let clean_env = inline_code(&source.env_var);
    let env_code = (!clean_env.trim().is_empty()).then(|| format!("`{clean_env}`"));
    let label = if source.label.is_empty() && source.kind == "vibe_home_env_file" {
        ".env"
    } else {
        source.label.as_str()
    };
    match source.kind.as_str() {
        // Setup keeps this key in memory: the shell has nothing to unset, so
        // the usual sign-in or key steps apply.
        "process_env" if source.held_by_setup => {
            let held = match &env_code {
                Some(code) => format!("{code} kept in memory by setup"),
                None => "kept in memory by setup".to_owned(),
            };
            format!(
                "You have Vibe Pro, but this API key ({held}) does not use it.\n\n{default_action}"
            )
        }
        "process_env" => {
            let (headline_source, override_subject) = match &env_code {
                Some(code) => (
                    format!("{code} from your shell environment"),
                    format!("{code} in your shell environment"),
                ),
                None => (
                    "from your shell environment".to_owned(),
                    "The API key in your shell environment".to_owned(),
                ),
            };
            let env_where = if cfg!(windows) {
                "in your system or PowerShell profile environment variables"
            } else {
                "e.g. in `~/.zshrc` or `~/.bashrc`"
            };
            format!(
                "You have Vibe Pro, but this API key ({headline_source}) does not use it.\n\n\
                 {override_subject} overrides any saved sign-in or key. Unset it \
                 ({env_where}), then quit and run `vibe --setup` and choose the \
                 recommended sign-in option — or set it directly to your \
                 [Vibe Pro API key]({url})."
            )
        }
        "os_keyring" | "vibe_home_env_file" => {
            let saved_source = match (&env_code, label.is_empty()) {
                (Some(code), false) => format!("saved {code} from {label}"),
                (Some(code), true) => format!("saved {code}"),
                (None, false) => format!("saved in {label}"),
                (None, true) => "saved".to_owned(),
            };
            format!(
                "You have Vibe Pro, but this API key ({saved_source}) does not use it.\n\n\
                 {default_action}"
            )
        }
        "cli_oidc" => format!(
            "You have Vibe Pro, but this CLI OIDC session does not use it.\n\n\
             {default_action}"
        ),
        _ if !label.is_empty() => format!(
            "You have Vibe Pro, but this API key (from {label}) does not use it.\n\n\
             {default_action}"
        ),
        _ => format!("You have Vibe Pro, but this API key does not use it.\n\n{default_action}"),
    }
}

/// Sanitize a value placed inside markdown backticks so control chars or stray
/// backticks cannot break inline code rendering.
fn inline_code(value: &str) -> String {
    value
        .chars()
        .map(|c| if c.is_control() || c == '`' { ' ' } else { c })
        .collect()
}
