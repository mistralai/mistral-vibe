//! A process-wide cache of rendered tool declarations.
//!
//! Each compile of a configuration renders the TypeScript declaration of
//! every programmatic tool, and each restore of a Session compiles its whole
//! configuration again. For a large catalog, rendering is most of that
//! compile: it walks both schemas and builds a JSON Schema validator to decide
//! whether the argument is optional. [`declaration`] is a pure function of its
//! five inputs: it reads no clock, randomness, environment or shared state. So
//! the process keeps each declaration it renders, and a later compile of the
//! same tool, in any Session, takes the stored text.
//!
//! A Runtime can replay a Session and expect the same model input as before,
//! so a hit must give exactly the bytes a miss renders, whatever the cache
//! held before. Three rules give that:
//!
//! - A hit compares the full inputs with the inputs the stored text was
//!   rendered from. A hash only finds the candidate, so a collision costs a
//!   render, never another tool's text.
//! - The schemas are compared as their JSON text. JSON values compare equal
//!   whatever the order of their object members, but the declaration lists
//!   members in that order, so the text is the input the renderer reads.
//! - An entry is never changed after it is stored. Callers get it as an
//!   `Arc<str>`, which nobody can change, and eviction only drops it.

use std::collections::{BTreeMap, HashMap};
use std::hash::{BuildHasherDefault, DefaultHasher, Hash, Hasher};
use std::sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError};

use serde_json::Value;

use super::declaration::declaration;

/// The most the process cache keeps: 32 MiB.
///
/// An entry counts its declaration, its copy of the inputs, and
/// [`ENTRY_OVERHEAD_BYTES`]. For a catalog of 1,798 real MCP tools (120
/// connectors with 15 tools each), an entry takes 3.8 KB on average: a
/// 1.6 KB declaration, 1.7 KB of inputs and the overhead. The catalog takes
/// 6.5 MiB, so the budget holds about 8,800 such tools, close to five such
/// catalogs. One compile asks for every tool of its catalog once, so a budget
/// below one catalog would evict each entry before the next compile used it.
const PROCESS_BUDGET_BYTES: usize = 32 << 20;

/// What an entry costs besides its declaration and inputs: its map and order
/// entries, its allocation headers, and the `Arc` counts. An upper estimate.
const ENTRY_OVERHEAD_BYTES: usize = 512;

static PROCESS_CACHE: LazyLock<DeclarationCache> =
    LazyLock::new(|| DeclarationCache::new(PROCESS_BUDGET_BYTES));

/// [`declaration`], served from the process cache when it already rendered
/// these inputs.
pub(super) fn cached_declaration(
    namespace: &str,
    name: &str,
    description: &str,
    input_schema: &Value,
    output_schema: Option<&Value>,
) -> Arc<str> {
    PROCESS_CACHE.get_or_render(namespace, name, description, input_schema, output_schema)
}

/// Rendered declarations, at most `budget_bytes` of them, least recently used
/// evicted first.
pub(super) struct DeclarationCache {
    budget_bytes: usize,
    entries: Mutex<Entries>,
}

impl DeclarationCache {
    pub(super) fn new(budget_bytes: usize) -> Self {
        Self {
            budget_bytes,
            entries: Mutex::new(Entries::default()),
        }
    }

    pub(super) fn get_or_render(
        &self,
        namespace: &str,
        name: &str,
        description: &str,
        input_schema: &Value,
        output_schema: Option<&Value>,
    ) -> Arc<str> {
        let render = || -> Arc<str> {
            declaration(namespace, name, description, input_schema, output_schema).into()
        };
        // Serializing a JSON value into memory does not fail; if it ever
        // did, the declaration is rendered and not kept.
        let Ok(input_json) = serde_json::to_vec(input_schema) else {
            return render();
        };
        let output_json = match output_schema.map(serde_json::to_vec).transpose() {
            Ok(output_json) => output_json,
            Err(_) => return render(),
        };
        let inputs = Inputs {
            namespace,
            name,
            description,
            input_schema: &input_json,
            output_schema: output_json.as_deref(),
        };
        let hash = inputs.hash();
        if let Some(stored) = self.entries().hit(hash, &inputs) {
            return stored;
        }
        // Rendered without the lock, so other compiles keep using the cache
        // meanwhile. Two threads that miss the same inputs both render them,
        // to the same text.
        let rendered = render();
        self.entries()
            .insert(hash, &inputs, rendered, self.budget_bytes)
    }

    fn entries(&self) -> MutexGuard<'_, Entries> {
        // An entry holds only the text rendered from its own stored inputs,
        // and a hit compares those inputs, so a panic elsewhere cannot make
        // the entries give wrong text.
        self.entries.lock().unwrap_or_else(PoisonError::into_inner)
    }

    #[cfg(test)]
    fn len(&self) -> usize {
        self.entries().by_hash.len()
    }

    #[cfg(test)]
    fn stored_bytes(&self) -> usize {
        self.entries().stored_bytes
    }
}

/// Everything [`declaration`] reads, with each schema as its JSON text.
#[derive(Hash, PartialEq)]
struct Inputs<'a> {
    namespace: &'a str,
    name: &'a str,
    description: &'a str,
    input_schema: &'a [u8],
    output_schema: Option<&'a [u8]>,
}

impl Inputs<'_> {
    /// A hash of the inputs that is the same in every process of a build:
    /// `DefaultHasher::new` takes fixed keys, not random ones.
    fn hash(&self) -> u64 {
        let mut hasher = DefaultHasher::new();
        Hash::hash(self, &mut hasher);
        hasher.finish()
    }

    fn bytes(&self) -> usize {
        self.namespace.len()
            + self.name.len()
            + self.description.len()
            + self.input_schema.len()
            + self.output_schema.map_or(0, <[u8]>::len)
    }
}

struct StoredInputs {
    namespace: Box<str>,
    name: Box<str>,
    description: Box<str>,
    input_schema: Box<[u8]>,
    output_schema: Option<Box<[u8]>>,
}

impl StoredInputs {
    fn of(inputs: &Inputs<'_>) -> Self {
        Self {
            namespace: inputs.namespace.into(),
            name: inputs.name.into(),
            description: inputs.description.into(),
            input_schema: inputs.input_schema.into(),
            output_schema: inputs.output_schema.map(Into::into),
        }
    }

    fn as_inputs(&self) -> Inputs<'_> {
        Inputs {
            namespace: &self.namespace,
            name: &self.name,
            description: &self.description,
            input_schema: &self.input_schema,
            output_schema: self.output_schema.as_deref(),
        }
    }
}

struct Entry {
    inputs: StoredInputs,
    declaration: Arc<str>,
    last_use: u64,
    bytes: usize,
}

/// Entries by the hash of their inputs, one per hash: when two different
/// inputs share a hash, the newer one replaces the older.
#[derive(Default)]
struct Entries {
    by_hash: HashMap<u64, Entry, BuildHasherDefault<DefaultHasher>>,
    /// The hash of each entry by its last use, least recent first.
    by_last_use: BTreeMap<u64, u64>,
    /// A use counter, not a time: it only orders the uses.
    uses: u64,
    stored_bytes: usize,
}

impl Entries {
    fn hit(&mut self, hash: u64, inputs: &Inputs<'_>) -> Option<Arc<str>> {
        let used = self.next_use();
        let entry = self.by_hash.get_mut(&hash)?;
        if entry.inputs.as_inputs() != *inputs {
            return None;
        }
        self.by_last_use.remove(&entry.last_use);
        entry.last_use = used;
        self.by_last_use.insert(used, hash);
        Some(Arc::clone(&entry.declaration))
    }

    fn insert(
        &mut self,
        hash: u64,
        inputs: &Inputs<'_>,
        declaration: Arc<str>,
        budget_bytes: usize,
    ) -> Arc<str> {
        // Another thread may have stored the same inputs while this one
        // rendered them: keep one copy.
        if let Some(stored) = self.hit(hash, inputs) {
            return stored;
        }
        let bytes = declaration.len() + inputs.bytes() + ENTRY_OVERHEAD_BYTES;
        if bytes > budget_bytes {
            return declaration;
        }
        self.remove(hash);
        // Each turn takes one name off the use order before it looks the entry
        // up, so eviction ends even if the two indexes ever disagreed (say, a
        // panic between their two updates, then a poison recovery): a name with
        // no entry is simply dropped.
        while self.stored_bytes + bytes > budget_bytes {
            let Some((_, oldest)) = self.by_last_use.pop_first() else {
                break;
            };
            if let Some(entry) = self.by_hash.remove(&oldest) {
                self.stored_bytes = self.stored_bytes.saturating_sub(entry.bytes);
            }
        }
        let last_use = self.next_use();
        self.by_last_use.insert(last_use, hash);
        self.by_hash.insert(
            hash,
            Entry {
                inputs: StoredInputs::of(inputs),
                declaration: Arc::clone(&declaration),
                last_use,
                bytes,
            },
        );
        self.stored_bytes += bytes;
        declaration
    }

    fn remove(&mut self, hash: u64) {
        let Some(entry) = self.by_hash.remove(&hash) else {
            return;
        };
        self.by_last_use.remove(&entry.last_use);
        self.stored_bytes -= entry.bytes;
    }

    fn next_use(&mut self) -> u64 {
        self.uses += 1;
        self.uses
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use serde_json::{Value, json};

    use super::DeclarationCache;
    use crate::core::features::tool_discovery::declaration::declaration;

    const ROOMY_BUDGET: usize = 1 << 20;

    #[derive(Clone)]
    struct Tool {
        namespace: String,
        name: String,
        description: String,
        input_schema: Value,
        output_schema: Option<Value>,
    }

    impl Tool {
        fn new(
            namespace: &str,
            name: &str,
            description: &str,
            input_schema: Value,
            output_schema: Option<Value>,
        ) -> Self {
            Self {
                namespace: namespace.to_string(),
                name: name.to_string(),
                description: description.to_string(),
                input_schema,
                output_schema,
            }
        }

        /// The declaration rendered without any cache.
        fn rendered(&self) -> String {
            declaration(
                &self.namespace,
                &self.name,
                &self.description,
                &self.input_schema,
                self.output_schema.as_ref(),
            )
        }

        fn through(&self, cache: &DeclarationCache) -> Arc<str> {
            cache.get_or_render(
                &self.namespace,
                &self.name,
                &self.description,
                &self.input_schema,
                self.output_schema.as_ref(),
            )
        }
    }

    /// The bytes the cache counts for `tool` alone.
    fn entry_bytes(tool: &Tool) -> usize {
        let probe = DeclarationCache::new(ROOMY_BUDGET);
        tool.through(&probe);
        probe.stored_bytes()
    }

    /// Tools that reach every part of the renderer: references, unions,
    /// validation tags, comment escapes, output schemas, and no schema.
    fn varied_tools() -> Vec<Tool> {
        vec![
            Tool::new(
                "ui",
                "renderComponent",
                "Render a component",
                json!({
                    "allOf": [{"$ref": "#/definitions/Component"}],
                    "definitions": {
                        "Component": {
                            "anyOf": [
                                {
                                    "type": "object",
                                    "properties": {
                                        "name": {"const": "Chart"},
                                        "children": {
                                            "type": "array",
                                            "items": {"$ref": "#/definitions/Component"}
                                        }
                                    },
                                    "required": ["name"]
                                },
                                {"type": "string", "nullable": true}
                            ]
                        }
                    }
                }),
                Some(json!({"type": "string"})),
            ),
            Tool::new(
                "search",
                "find_records",
                "Find records before */ returning them.\n\nSecond paragraph.",
                json!({
                    "type": "object",
                    "properties": {
                        "page_size": {
                            "type": "integer",
                            "description": "Maximum number of results",
                            "minimum": 1,
                            "maximum": 25
                        },
                        "score": {"type": "number", "exclusiveMinimum": 0.5},
                        "kind": {"enum": ["a", "b", null]},
                        "tags": {"type": ["array", "null"], "items": {"type": "string"}}
                    }
                }),
                None,
            ),
            Tool::new("client", "free", "", json!({}), None),
            Tool::new(
                "client",
                "release_notes",
                "Read the release notes of a repository",
                json!({
                    "type": "object",
                    "properties": {"repo": {"type": "string"}},
                    "required": ["repo"]
                }),
                Some(json!({
                    "type": "object",
                    "properties": {
                        "notes": {"type": "array", "items": {"$ref": "#/$defs/note"}}
                    },
                    "$defs": {"note": {"type": "object", "properties": {"title": {"type": "string"}}}}
                })),
            ),
            Tool::new(
                "broken",
                "broken_tool",
                "Broken tool",
                json!({
                    "type": "object",
                    "properties": {"workflow": {"$ref": "#/$defs/missing"}}
                }),
                None,
            ),
            Tool::new(
                "docs",
                "résumé_écrit",
                "Écrit un résumé ☃ 日本語",
                json!({
                    "type": "object",
                    "properties": {"naïve key": {"type": "boolean"}},
                    "additionalProperties": false
                }),
                Some(json!(null)),
            ),
        ]
    }

    ///
    /// *Prepare*: An empty cache and tools that reach every part of the renderer.
    /// *Do*: Ask the cache for each declaration twice.
    /// *Assert*: The first answer and the second, served from the cache, are
    /// both byte for byte the declaration rendered without a cache.
    ///
    #[test]
    fn a_hit_returns_the_bytes_a_miss_rendered() {
        // Prepare
        let cache = DeclarationCache::new(ROOMY_BUDGET);
        let tools = varied_tools();

        // Do
        let misses = tools
            .iter()
            .map(|tool| tool.through(&cache))
            .collect::<Vec<_>>();
        let hits = tools
            .iter()
            .map(|tool| tool.through(&cache))
            .collect::<Vec<_>>();

        // Assert
        for ((tool, miss), hit) in tools.iter().zip(&misses).zip(&hits) {
            let rendered = tool.rendered();
            assert_eq!(miss.as_bytes(), rendered.as_bytes());
            assert_eq!(hit.as_bytes(), rendered.as_bytes());
            assert!(
                Arc::ptr_eq(miss, hit),
                "{} was rendered again instead of served from the cache",
                tool.name
            );
        }
        assert_eq!(cache.len(), tools.len());
    }

    ///
    /// *Prepare*: Two input schemas with the same members in another order.
    /// They compare equal as JSON values, but the declaration lists the members
    /// in their order.
    /// *Do*: Ask one cache for the tool with each schema.
    /// *Assert*: Each gets its own declaration: the second is not served the
    /// first one's text.
    ///
    #[test]
    fn member_order_is_part_of_the_key() {
        // Prepare
        let cache = DeclarationCache::new(ROOMY_BUDGET);
        let email_first = Tool::new(
            "crm",
            "find_contact",
            "Find a contact",
            json!({"type": "object", "properties": {"email": {"type": "string"}, "limit": {"type": "integer"}}}),
            None,
        );
        let limit_first = Tool {
            input_schema: json!({"type": "object", "properties": {"limit": {"type": "integer"}, "email": {"type": "string"}}}),
            ..email_first.clone()
        };
        assert_eq!(email_first.input_schema, limit_first.input_schema);

        // Do
        let first = email_first.through(&cache);
        let second = limit_first.through(&cache);

        // Assert
        assert_eq!(
            &*first,
            r#"declare namespace tools.crm {
  type FindContactArg = {
    email?: string;
    limit?: number;
  };
  type FindContactReturned = unknown;
  /**
   * Find a contact
   */
  function find_contact(arg?: FindContactArg): Promise<FindContactReturned>;
}"#
        );
        assert_eq!(
            &*second,
            r#"declare namespace tools.crm {
  type FindContactArg = {
    limit?: number;
    email?: string;
  };
  type FindContactReturned = unknown;
  /**
   * Find a contact
   */
  function find_contact(arg?: FindContactArg): Promise<FindContactReturned>;
}"#
        );
        assert_eq!(cache.len(), 2);
    }

    ///
    /// *Prepare*: A tool, and variants that each change one input: the
    /// namespace, the name, the description, the input schema (a value, the
    /// spelling of a number, or only the order of its members), and the
    /// output schema (absent, `null`, or another one). Two more variants move
    /// the boundary between two inputs and keep the same characters.
    /// *Do*: Ask one cache for every variant, twice.
    /// *Assert*: Each variant has its own entry, and each answer is that
    /// variant's own declaration.
    ///
    #[test]
    fn each_input_keys_its_own_entry() {
        // Prepare
        let cache = DeclarationCache::new(ROOMY_BUDGET);
        let base = Tool::new(
            "crm",
            "find_contact",
            "Find a contact",
            json!({
                "type": "object",
                "properties": {
                    "email": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1}
                },
                "required": ["email"]
            }),
            Some(json!({"type": "object", "properties": {"id": {"type": "string"}}})),
        );
        let reordered = json!({
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1},
                "email": {"type": "string"}
            },
            "required": ["email"]
        });
        // Maps compare equal whatever the order of their members, but the
        // declaration lists the members in that order.
        assert_eq!(reordered, base.input_schema);
        let variants = vec![
            base.clone(),
            Tool {
                namespace: "crm2".to_string(),
                ..base.clone()
            },
            Tool {
                name: "find_contacts".to_string(),
                ..base.clone()
            },
            Tool {
                description: "Find one contact".to_string(),
                ..base.clone()
            },
            Tool {
                input_schema: json!({
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1}
                    }
                }),
                ..base.clone()
            },
            Tool {
                input_schema: reordered,
                ..base.clone()
            },
            Tool {
                input_schema: json!({
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1.0}
                    },
                    "required": ["email"]
                }),
                ..base.clone()
            },
            Tool {
                output_schema: None,
                ..base.clone()
            },
            Tool {
                output_schema: Some(json!(null)),
                ..base.clone()
            },
            Tool {
                output_schema: Some(json!({"type": "string"})),
                ..base.clone()
            },
            Tool {
                namespace: "crmf".to_string(),
                name: "ind_contact".to_string(),
                ..base.clone()
            },
            Tool {
                name: "find_contactF".to_string(),
                description: "ind a contact".to_string(),
                ..base.clone()
            },
        ];

        // Do
        let first = variants
            .iter()
            .map(|tool| tool.through(&cache))
            .collect::<Vec<_>>();
        let second = variants
            .iter()
            .map(|tool| tool.through(&cache))
            .collect::<Vec<_>>();

        // Assert
        assert_eq!(cache.len(), variants.len());
        for ((tool, first), second) in variants.iter().zip(&first).zip(&second) {
            let rendered = tool.rendered();
            assert_eq!(first.as_bytes(), rendered.as_bytes());
            assert_eq!(second.as_bytes(), rendered.as_bytes());
        }
        // The member order and the spelling of a number change the text.
        assert_ne!(variants[5].rendered(), base.rendered());
        assert_ne!(variants[6].rendered(), base.rendered());
    }

    fn same_size_tools(count: usize) -> Vec<Tool> {
        (0..count)
            .map(|index| {
                Tool::new(
                    "files",
                    &format!("read_{index:03}"),
                    "Read a file",
                    json!({
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]
                    }),
                    None,
                )
            })
            .collect()
    }

    ///
    /// *Prepare*: Tools whose entries have the same size, and a cache with
    /// room for three of them.
    /// *Do*: Ask for three, ask for the first again, then ask for each of the
    /// others in turn.
    /// *Assert*: The cache never holds more than its budget. The first tool,
    /// used again, outlives the second, which is evicted. The miss, the hit,
    /// and the miss after the eviction give the same bytes.
    ///
    #[test]
    fn eviction_keeps_the_budget_and_drops_the_least_recently_used() {
        // Prepare
        let tools = same_size_tools(10);
        let size = entry_bytes(&tools[0]);
        assert!(size > 0);
        assert!(tools.iter().all(|tool| entry_bytes(tool) == size));
        let budget = 3 * size;
        let cache = DeclarationCache::new(budget);
        let mut stored = Vec::new();

        // Do
        let read_0 = tools[0].through(&cache);
        let read_1_miss = tools[1].through(&cache);
        let read_1_hit = tools[1].through(&cache);
        tools[2].through(&cache);
        let read_0_again = tools[0].through(&cache);
        stored.push(cache.stored_bytes());
        tools[3].through(&cache);
        stored.push(cache.stored_bytes());
        let read_0_kept = tools[0].through(&cache);
        let read_1_after_eviction = tools[1].through(&cache);
        for tool in &tools[4..] {
            tool.through(&cache);
            stored.push(cache.stored_bytes());
        }

        // Assert
        assert!(stored.iter().all(|bytes| *bytes <= budget), "{stored:?}");
        assert_eq!(stored.last(), Some(&budget));
        assert_eq!(cache.len(), 3);
        assert!(Arc::ptr_eq(&read_0, &read_0_again));
        assert!(Arc::ptr_eq(&read_0, &read_0_kept));
        assert!(Arc::ptr_eq(&read_1_miss, &read_1_hit));
        assert!(!Arc::ptr_eq(&read_1_miss, &read_1_after_eviction));
        let rendered = tools[1].rendered();
        assert_eq!(read_1_miss.as_bytes(), rendered.as_bytes());
        assert_eq!(read_1_hit.as_bytes(), rendered.as_bytes());
        assert_eq!(read_1_after_eviction.as_bytes(), rendered.as_bytes());
    }

    ///
    /// *Prepare*: A full cache whose use order also names, as its oldest, a
    /// hash the map does not hold, as it would after a panic between the two
    /// index updates and a poison recovery.
    /// *Do*: Ask for a new entry, which needs an eviction.
    /// *Assert*: The call returns the declaration rendered without a cache,
    /// and the stray name is gone: eviction ended instead of looping on it.
    ///
    #[test]
    fn eviction_ends_when_the_use_order_names_a_missing_entry() {
        // Prepare
        let tools = same_size_tools(3);
        let size = entry_bytes(&tools[0]);
        let budget = 2 * size;
        let cache = DeclarationCache::new(budget);
        tools[0].through(&cache);
        tools[1].through(&cache);
        {
            let mut entries = cache.entries();
            entries.by_last_use.insert(0, u64::MAX);
        }

        // Do
        let read = tools[2].through(&cache);

        // Assert
        assert_eq!(read.as_bytes(), tools[2].rendered().as_bytes());
        assert!(!cache.entries().by_last_use.contains_key(&0));
        assert!(cache.stored_bytes() <= budget);
    }

    ///
    /// *Prepare*: A cache whose budget is one byte smaller than one entry.
    /// *Do*: Ask for that entry.
    /// *Assert*: The answer is the declaration, and the cache stays empty.
    ///
    #[test]
    fn a_declaration_larger_than_the_budget_is_returned_but_not_kept() {
        // Prepare
        let tool = &same_size_tools(1)[0];
        let rendered = tool.rendered();
        let cache = DeclarationCache::new(entry_bytes(tool) - 1);

        // Do
        let answer = tool.through(&cache);

        // Assert
        assert_eq!(answer.as_bytes(), rendered.as_bytes());
        assert_eq!(cache.len(), 0);
        assert_eq!(cache.stored_bytes(), 0);
    }

    ///
    /// *Prepare*: 47 different tools, a cache with room for all of them, and
    /// one with room for 8, so threads evict entries that others read.
    /// *Do*: On each cache, 8 threads ask for every tool 3 times, each thread
    /// in its own order.
    /// *Assert*: Every answer is the tool's own declaration, the roomy cache
    /// holds each tool once, and the small one evicted and stays within its
    /// budget.
    ///
    #[test]
    fn concurrent_requests_get_their_own_declarations() {
        // Prepare
        const TOOLS: usize = 47;
        const THREADS: usize = 8;
        let tools = (0..TOOLS)
            .map(|index| {
                let properties = (0..=index % 5)
                    .map(|property| {
                        (
                            format!("field_{index}_{property}"),
                            json!({"type": "string"}),
                        )
                    })
                    .collect::<serde_json::Map<_, _>>();
                Tool::new(
                    &format!("app_{}", index % 7),
                    &format!("tool_{index}"),
                    &format!("Tool number {index}"),
                    json!({"type": "object", "properties": properties}),
                    (index % 2 == 0)
                        .then(|| json!({"type": "array", "items": {"type": "integer"}})),
                )
            })
            .collect::<Vec<_>>();
        let expected = tools.iter().map(Tool::rendered).collect::<Vec<_>>();
        let largest = tools.iter().map(entry_bytes).max().unwrap();
        let small_budget = 8 * largest;
        let roomy = DeclarationCache::new(ROOMY_BUDGET);
        let small = DeclarationCache::new(small_budget);

        // Do
        let answers = [&roomy, &small].map(|cache| {
            std::thread::scope(|scope| {
                let workers = (0..THREADS)
                    .map(|thread| {
                        let tools = &tools;
                        scope.spawn(move || {
                            let mut answers = Vec::new();
                            for round in 0..3 {
                                for step in 0..TOOLS {
                                    // 47 is prime, so every stride visits each tool once a round.
                                    let index = (step * (2 * thread + 1) + round + thread) % TOOLS;
                                    answers.push((index, tools[index].through(cache)));
                                }
                            }
                            answers
                        })
                    })
                    .collect::<Vec<_>>();
                workers
                    .into_iter()
                    .flat_map(|worker| worker.join().unwrap())
                    .collect::<Vec<_>>()
            })
        });

        // Assert
        for answers in &answers {
            assert_eq!(answers.len(), THREADS * 3 * TOOLS);
            for (index, answer) in answers {
                assert_eq!(answer.as_bytes(), expected[*index].as_bytes());
            }
        }
        assert_eq!(roomy.len(), TOOLS);
        assert!(small.stored_bytes() <= small_budget);
        assert!(small.len() < TOOLS, "the small cache never evicted");
    }
}
