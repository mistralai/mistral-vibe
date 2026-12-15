//! The hook events, in the order a turn meets them, and what each one's `match` selects.

/// An event: its wire name, when it runs, what a `match` pattern is compared with, and what it runs for without one.
pub struct Kind {
    pub name: &'static str,
    pub when: &'static str,
    pub compared_with: &'static str,
    pub without_match: &'static str,
}

pub const KINDS: &[Kind] = &[
    Kind {
        name: "session_start",
        when: "When a main session opens.",
        compared_with: "compared with how it opened: startup, resume, clear or fork",
        without_match: "every way a session opens",
    },
    Kind {
        name: "pre_agent",
        when: "Once per turn, before the model reads the message.",
        compared_with: "compared with the agent's name; main is the main session",
        without_match: "every agent",
    },
    Kind {
        name: "pre_llm",
        when: "Before each call to the model.",
        compared_with: "compared with the agent's name; main is the main session",
        without_match: "every agent",
    },
    Kind {
        name: "post_llm",
        when: "After each model response, before Vibe acts on it.",
        compared_with: "compared with the agent's name; main is the main session",
        without_match: "every agent",
    },
    Kind {
        name: "pre_tool",
        when: "Before each tool call, ahead of the permission prompt.",
        compared_with: "compared with the tool's name",
        without_match: "every tool",
    },
    Kind {
        name: "post_tool",
        when: "After each tool call that ran.",
        compared_with: "compared with the tool's name",
        without_match: "every tool",
    },
    Kind {
        name: "post_agent",
        when: "Once per turn, after the agent finishes.",
        compared_with: "compared with the agent's name; main is the main session",
        without_match: "every agent",
    },
    Kind {
        name: "notification",
        when: "When Vibe needs you or a turn ends; runs in the background.",
        compared_with:
            "compared with the notification, such as approval_requested or turn_completed",
        without_match: "every notification",
    },
    Kind {
        name: "session_end",
        when: "When a main session closes; runs in the background.",
        compared_with: "compared with why it closed: exit, clear or other",
        without_match: "every way a session closes",
    },
];

/// The events where `strict = true` turns a failing hook into a block.
const STRICT: &[&str] = &["pre_agent", "pre_llm", "post_llm", "pre_tool", "post_tool"];

/// The event's position in `KINDS`; `None` for one this client does not know.
pub fn index(kind: &str) -> Option<usize> {
    KINDS.iter().position(|k| k.name == kind)
}

/// The event named `kind`; an unknown one reads as having no explanation.
pub fn get(kind: &str) -> &'static Kind {
    const UNKNOWN: Kind = Kind {
        name: "",
        when: "",
        compared_with: "",
        without_match: "",
    };
    index(kind).map_or(&UNKNOWN, |at| &KINDS[at])
}

/// The events where `strict` can be set, for the protocol test.
pub fn strict_kinds() -> &'static [&'static str] {
    STRICT
}

pub fn allows_strict(kind: &str) -> bool {
    STRICT.contains(&kind)
}

/// Where a file's hooks come from, as the list's section heading reads.
pub fn scope_label(scope: &str) -> &'static str {
    match scope {
        "managed" => "Managed",
        "project" => "Project",
        "user" => "User",
        "project_plugin" => "Project plugin",
        _ => "User plugin",
    }
}
