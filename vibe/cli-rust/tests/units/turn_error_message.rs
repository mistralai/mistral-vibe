//! The rate-limit failure renders a friendly message, not the raw error text.

use serde_json::{json, Value};
use vibe_rs::event_handler::rate_limit_message;

#[test]
fn without_a_rate_limit_action_the_base_message_shows() {
    let base = "Rate limits exceeded. Please wait a moment before trying again.";
    assert_eq!(rate_limit_message(&json!({"rateLimitAction": null})), base);
    assert_eq!(rate_limit_message(&json!({"status": "unavailable"})), base);
    assert_eq!(rate_limit_message(&Value::Null), base);
}

#[test]
fn with_a_rate_limit_action_the_upgrade_line_shows() {
    assert_eq!(
        rate_limit_message(&json!({"rateLimitAction": {"kind": "upgrade_to_pro"}})),
        "Rate limits exceeded. Please wait a moment before trying again, \
         or upgrade to Pro for higher rate limits and uninterrupted access."
    );
}

mod usage_limit {
    use serde_json::{json, Value};
    use vibe_rs::usage_limit::{message, NO_CREDIT_MESSAGE};

    /// Wednesday 2026-12-16 10:00 UTC.
    fn now() -> time::OffsetDateTime {
        time::OffsetDateTime::from_unix_timestamp(1_797_415_200).unwrap()
    }

    fn chat() -> Value {
        json!({"plan": {"kind": "chat"}})
    }

    const TAIL: &str =
        "Enable pay-as-you-go at admin.mistral.ai to keep going, then run /goal resume or retry.";

    #[test]
    fn a_team_member_is_told_to_ask_an_admin() {
        let sentence =
            "Your plan's weekly included Vibe usage is used up · resets 2026-12-21 09:00 UTC. \
                        Enable pay-as-you-go to keep going.";
        let team = json!({"plan": {"kind": "chat", "name": "TEAM", "title": "Team"}});
        assert_eq!(
            message(&team, Some(sentence), now()),
            "Your plan's weekly included Vibe usage is used up · resets Mon 09:00 UTC. \
             Ask an admin to enable pay-as-you-go at admin.mistral.ai to keep going, \
             then run /goal resume or retry."
        );
    }

    #[test]
    fn a_plan_no_longer_team_reads_as_its_title() {
        let sentence =
            "You've used your weekly included Vibe usage · resets 2026-12-21 09:00 UTC. \
                        Enable pay-as-you-go to keep going.";
        let pro = json!({"plan": {"kind": "chat", "name": "TEAM", "title": "Pro"}});
        assert_eq!(
            message(&pro, Some(sentence), now()),
            format!("You've used your weekly included Vibe usage · resets Mon 09:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn a_spent_window_reads_as_one_line_with_its_reset() {
        let sentence =
            "You've used your weekly included Vibe usage. It resets at 2026-12-21 09:00 UTC. \
                        Enable pay-as-you-go to keep going before it resets.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("You've used your weekly included Vibe usage · resets Mon 09:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn billing_s_one_line_sentence_reads_the_same() {
        let sentence =
            "You've used your weekly included Vibe usage · resets 2026-12-21 09:00 UTC. \
                        Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("You've used your weekly included Vibe usage · resets Mon 09:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn the_plan_s_month_names_the_plan() {
        let sentence =
            "Your plan's monthly included Vibe usage is used up · resets 2027-01-01 00:00 UTC. \
                        Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("Your plan's monthly included Vibe usage is used up · resets 1 Jan 00:00 UTC. {TAIL}")
        );
        let no_reset = "Your plan's monthly included Vibe usage is used up. Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&chat(), Some(no_reset), now()),
            format!("Your plan's monthly included Vibe usage is used up. {TAIL}")
        );
    }

    #[test]
    fn billing_s_sentence_is_found_behind_the_runtime_s_prefix() {
        let wrapped = "The model provider request for model 'mistral-medium-3.1' failed with HTTP status 402: \
                       You've used your weekly included Vibe usage · resets 2026-12-21 09:00 UTC. \
                       Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&Value::Null, Some(wrapped), now()),
            format!("You've used your weekly included Vibe usage · resets Mon 09:00 UTC. {TAIL}")
        );
        let old = "The model provider request for model 'devstral-medium-2.1' failed with HTTP status 402: \
                   Your plan's monthly included Vibe usage is used up. It resets at 2027-01-01 00:00 UTC. \
                   Enable pay-as-you-go to keep going before it resets.";
        assert_eq!(
            message(&chat(), Some(old), now()),
            format!("Your plan's monthly included Vibe usage is used up · resets 1 Jan 00:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn a_window_billing_does_not_name_reads_as_included_usage() {
        let sentence = "You've used your included Vibe usage. Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&Value::Null, Some(sentence), now()),
            format!("You've used your included Vibe usage. {TAIL}")
        );
    }

    #[test]
    fn an_unnamed_window_in_one_line_keeps_its_reset() {
        let sentence = "Vibe budget exhausted · resets 2026-12-17 00:00 UTC. Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&Value::Null, Some(sentence), now()),
            format!("You've used your included Vibe usage · resets Thu 00:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn the_reset_reads_as_a_time_today_and_a_date_past_the_week() {
        let today =
            "You've used your weekly included Vibe usage. It resets at 2026-12-16 14:30 UTC.";
        assert!(message(&chat(), Some(today), now()).contains("· resets 14:30 UTC."));
        let later =
            "You've used your monthly included Vibe usage. It resets at 2027-01-01 00:00 UTC.";
        assert!(message(&chat(), Some(later), now()).contains("· resets 1 Jan 00:00 UTC."));
    }

    #[test]
    fn another_window_reads_as_included_usage_and_keeps_its_reset() {
        let sentence =
            "You've used your daily included Vibe usage. It resets at 2026-12-17 00:00 UTC.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("You've used your included Vibe usage · resets Thu 00:00 UTC. {TAIL}")
        );
        let plans =
            "Your plan's daily included Vibe usage is used up. Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&chat(), Some(plans), now()),
            format!("Your plan's included Vibe usage is used up. {TAIL}")
        );
    }

    #[test]
    fn another_window_in_billing_s_older_wording_reads_as_included_usage() {
        let sentence = "Daily Vibe limit reached. It resets at 2026-12-17 00:00 UTC.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("You've used your included Vibe usage. {TAIL}")
        );
    }

    #[test]
    fn a_window_without_a_reset_reads_without_one() {
        let sentence =
            "You've used your monthly included Vibe usage. Enable pay-as-you-go to keep going.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("You've used your monthly included Vibe usage. {TAIL}")
        );
    }

    #[test]
    fn billing_s_wording_before_bill_1892_reads_the_same() {
        let sentence = "Weekly Vibe limit reached. It resets at 2026-12-21 09:00 UTC. \
                        Turn on pay-as-you-go to keep going before it resets.";
        assert_eq!(
            message(&chat(), Some(sentence), now()),
            format!("You've used your weekly included Vibe usage · resets Mon 09:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn a_budget_without_a_window_reads_without_one_whatever_the_account() {
        let bare = format!("You've used your included Vibe usage. {TAIL}");
        assert_eq!(
            message(&Value::Null, Some("Vibe budget exhausted."), now()),
            bare
        );
        let unnamed = "Vibe budget exhausted. It resets at 2026-12-17 00:00 UTC. \
                       Enable pay-as-you-go to keep going before it resets.";
        assert_eq!(
            message(&chat(), Some(unnamed), now()),
            format!("You've used your included Vibe usage · resets Thu 00:00 UTC. {TAIL}")
        );
    }

    #[test]
    fn a_vibe_plan_s_other_refusal_gets_the_included_usage_text() {
        let bare = format!("You've used your included Vibe usage. {TAIL}");
        assert_eq!(message(&chat(), None, now()), bare);
        assert_eq!(message(&chat(), Some("Payment required"), now()), bare);
    }

    #[test]
    fn a_vibe_plan_s_spending_limit_shows_billing_s_sentence() {
        let sentence = "User spending limit reached. It resets at 2026-12-21 00:00 UTC. Ask an admin to raise it.";
        assert_eq!(message(&chat(), Some(sentence), now()), sentence);
    }

    #[test]
    fn billing_s_other_refusals_show_as_they_are_on_any_account() {
        for sentence in [
            "Out of credits. Top up your balance to restore access.",
            "Please resolve your last payment failure to restore access.",
            "Organization spending limit reached.",
            "API budget exhausted.",
            "You've used your monthly included API usage · resets 2027-01-01 00:00 UTC.",
        ] {
            assert_eq!(message(&chat(), Some(sentence), now()), sentence);
            assert_eq!(message(&Value::Null, Some(sentence), now()), sentence);
        }
    }

    #[test]
    fn billing_s_other_refusals_drop_the_runtime_s_prefix() {
        let wrapped = "The model provider request for model 'mistral-medium-3.1' failed with HTTP status 402: \
                       Out of credits. Top up your balance to restore access.";
        assert_eq!(
            message(&chat(), Some(wrapped), now()),
            "Out of credits. Top up your balance to restore access."
        );
    }

    #[test]
    fn an_api_key_account_keeps_add_credit() {
        let api = json!({"plan": {"kind": "api"}});
        assert_eq!(
            message(&api, Some("Payment required"), now()),
            NO_CREDIT_MESSAGE
        );
        assert_eq!(
            message(&Value::Null, Some("Payment required"), now()),
            NO_CREDIT_MESSAGE
        );
    }
}
