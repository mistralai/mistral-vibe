//! The Session's catalogs as instructions under Core-owned keys
//! (`settings.context.catalogs`), split by concern; `support` holds the
//! catalog builders and matchers, `instructions_support` the keyed-instructions
//! ones.

use super::*;
use crate::core::Message;
use crate::core::testing::{CatalogPlacement, SkillDefinition, assistant_text};

mod compaction_restore;
mod forks;
mod hooks;
mod limits;
mod placement;
mod rendering;
mod support;
mod sync;

use super::instructions_support::*;
use support::*;
