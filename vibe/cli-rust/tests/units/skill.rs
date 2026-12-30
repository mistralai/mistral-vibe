//! Skill origins read from runtime summaries, tolerant of older servers.

use serde_json::json;
use vibe_rs::skill::{Skill, SkillOrigin};
use vibe_rs::utils::startup_cache::read_skills;

fn summary(source: Option<&str>, scope: Option<&str>) -> serde_json::Value {
    let mut skill = json!({"name": "deploy", "description": "Ship it", "userInvocable": true});
    if let Some(source) = source {
        skill["source"] = source.into();
    }
    if let Some(scope) = scope {
        skill["scope"] = scope.into();
    }
    skill
}

#[test]
fn the_origin_is_the_scope_whatever_the_source() {
    for (source, scope, origin) in [
        (Some("local"), Some("global"), SkillOrigin::User),
        (Some("plugin"), Some("global"), SkillOrigin::User),
        (Some("registry"), Some("global"), SkillOrigin::User),
        (Some("local"), Some("project"), SkillOrigin::Project),
        (Some("plugin"), Some("project"), SkillOrigin::Project),
        (Some("registry"), Some("project"), SkillOrigin::Project),
        (Some("builtin"), Some("builtin"), SkillOrigin::Vibe),
        (Some("plugin"), Some("builtin"), SkillOrigin::Vibe),
        (Some("builtin"), Some("global"), SkillOrigin::Vibe),
        (Some("local"), None, SkillOrigin::Other),
        (None, None, SkillOrigin::Other),
        (
            Some("future-source"),
            Some("future-scope"),
            SkillOrigin::Other,
        ),
    ] {
        let skill = Skill::from_wire(&summary(source, scope)).expect("user-invocable");
        assert_eq!(skill.origin, origin, "{source:?} {scope:?}");
    }
}

#[test]
fn only_named_user_invocable_skills_are_offered() {
    let response = json!({"runtime": {"skills": [
        summary(Some("local"), Some("project")),
        {"name": "model-only", "description": "", "userInvocable": false},
        {"name": "legacy", "description": ""},
        {"description": "nameless", "userInvocable": true},
    ]}});
    let skills = read_skills(&response);
    assert_eq!(skills.len(), 1);
    assert_eq!(skills[0].name, "deploy");
    assert_eq!(skills[0].origin, SkillOrigin::Project);
}
