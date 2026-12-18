# The app server's copy of the local runtime's guard
# (mistralai_vibe_local_harness.vibe._protected_paths); a test holds the two
# equal while both exist.
"""Paths that decide what this session executes next.

Writing one converts a single approved call into arbitrary later execution, so the
policy asks the user whatever the classifier says. This is the one judgement the
gate does not delegate to a model.

It is a heuristic, not a boundary. It reads the argument text and looks on disk
only for a word in a session's scratchpad, so a symlink elsewhere goes unseen; ``core.hooksPath`` is matched as a name, since
setting it moves git's hooks wherever it points. What it buys is that the ordinary route to a hooks file reaches a human;
only an OS sandbox can make that a guarantee.

The rule for a shell line is closed-world: main's whole-line scan judges every
line, unchanged, plus the paths main does not protect, unless the Host matched
the whole line to its read-only allowlist (``shell_read_allowlisted``,
see ``vibe.core.tools.builtins._shell_read_allowlist``); then the classifier
judges it. A line off the allowlist is held whenever main's scan would hold
it; the scan also tries each relative word joined to every literal directory
a ``cd`` or ``pushd`` on the line moves to (``cd .git && echo x >> config``),
which only adds holds. A word in a ``.vibe/scratch/<id>`` folder is judged
by this guard instead when the line is literal words that cannot leave it or
name what Vibe loads in it (``_may_escape_scratch``). So is a word in the
scratchpad of any session (``~/.vibe/logs/session/unified/<id>/scratchpad``)
when no link can take it elsewhere (``_scratchpad_word``) and the line is
one command that cannot leave the scratchpad or name what Vibe loads in it
(``_may_leave_scratchpad``); what the program then does is the
classifier's, as for any script. A shell write it still does not see
(``.agents/skills``, a ``cd`` to a computed directory) is the classifier's,
as on main. File tools are judged by their path.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping
import fnmatch
import functools
import os
from pathlib import Path
import posixpath
import re
import stat

from pydantic import JsonValue

from vibe.app_server.smart_approve import _protected_paths_main_scan as _main_scan

# The membership rule is narrow: something the agent itself invokes must execute the
# file. In ``.vibe`` -- Vibe's home and a project's -- that is what Vibe loads config
# or code from; the shell startup files are sourced by every bash call we make; git
# runs its hooks and honours core.hooksPath from .git/config every time we invoke
# it, and its pager and fsmonitor from the global config; ssh runs ProxyCommand from
# its config; direnv and husky run ``.envrc`` and ``.husky/``.
#
# The same holds for a toolchain's own configuration: a file a package manager
# or build tool the agent runs reads without the command line naming it, to
# choose the interpreter, wrapper, plugin, hook or download it runs
# (``_TOOLCHAIN_CONFIG``, write builtins only). Git's per-worktree config, a
# submodule's config and hooks (a linked worktree runs the main repository's
# hooks, held above; a submodule's name may hold slashes, and the branch
# and tag files and reflogs below it stay free), the ``commondir`` that points git at another git
# directory, and a ``.git`` file naming the git directory;
# cargo's ``.cargo/config.toml`` (runner, rustc wrapper); npm's ``.npmrc``
# (``script-shell``, ``node-options``); Yarn's ``.yarnrc``/``.yarnrc.yml``
# (``yarnPath``), the releases and plugins under ``.yarn/`` and the Plug'n'Play
# loaders; pnpm's ``.pnpmfile.cjs``; Bun's ``bunfig.toml`` (preloads); Bazel's
# ``.bazelrc`` and the ``user.bazelrc`` it conventionally imports;
# Bazelisk's ``.bazelversion`` and ``.bazeliskrc`` (which binary it downloads
# and runs) and the ``tools/bazel`` wrapper (or ``tools/bazel.<suffix>``,
# a file, not a folder) it runs in Bazel's place; Gradle's
# ``gradle.properties`` (``org.gradle.java.home``, ``org.gradle.jvmargs``);
# mise's ``mise.toml`` (and per-environment variants, whose names may hold
# dots), ``mise/config.toml`` and ``mise/conf.d/``, and its ``.mise/`` and
# ``.config/mise/`` folders (hooks, sourced env, tasks);
# Maven's ``.mvn/`` extensions, JVM and Maven flags and wrapper; the Gradle
# wrapper's ``gradle/wrapper/``; and the pre-commit and lefthook configs, which
# pick what git's hooks run on a commit. A project's own build code --
# ``package.json`` scripts, a ``Makefile``, ``build.rs``, ``gradlew`` -- is not
# here: changing it is ordinary development, and the command that runs it is
# judged when it runs. Caches below those folders (``.yarn/cache``, the cargo
# registry, ``.git/objects``) decide nothing and stay free.
#
# Files that let someone log in to this machine, or run code at a login, are
# here too: one approved write grants lasting access. The list is closed: it
# does not hold other persistence places (``~/Library/LaunchAgents``, systemd
# user units, ``~/.config/autostart``, ``/etc/cron.d``), account files
# (``/etc/passwd``, ``/etc/group``) or ``/etc/ssh/sshrc``. sshd reads
# ``~/.ssh/authorized_keys`` (and ``authorized_keys2``), ``rc`` and
# ``environment`` at every login, and ``sshd_config`` (and ``.d/``); sudo
# reads ``sudoers`` (and ``.d/``); Windows' sshd reads
# ``administrators_authorized_keys``. A shell line that names one, or the
# programs ``ssh-copy-id`` and ``visudo`` that exist to write them, asks the
# user whether it reads or writes, read allowlist or not (``_ACCESS_NAME``):
# the line is not parsed for how it writes, and a name with a suffix
# (``sudoers.bak``) or in another folder is held too, which fails closed. A
# spelling that hides the name (``~/.ss?/rc``, ``authorized_key{s,}``,
# ``authorized_key"s"``, a line continuation inside it, ``"$d"/rc`` with
# ``d`` holding ``~/.ssh``, ``cd $HOME/.ssh && echo x > rc``), a folder
# copied or unpacked into ``~/.ssh`` (``tar -C``, ``rsync``, ``unzip -d``)
# and an allowed PowerShell line, which this guard does not read (as on
# main), are the classifier's. A write tool is judged by its path
# (``_ACCESS_PATH``); one that climbs with ``..`` or starts with ``~`` is
# held when it names an access file anywhere once ``..`` is cancelled
# (``_ACCESS_ANYWHERE``), which fails closed. A write tool's path through a
# symlink (``/proc/self/root/...``), a Windows trailing dot or space in the
# file or a folder, a Windows 8.3 short name (``PROGRA~3``) or the macOS
# firmlink ``/System/Volumes/Data/private/etc/...`` is the classifier's.
#
# Other agents' and editors' configuration is *not* here. ``.claude``, ``.cursor``,
# ``.codex``, ``.opencode``, ``.aider``, ``.idea``, ``.vscode`` and whatever ships
# next are an unbounded list nobody can finish, and nothing this agent runs executes
# them -- a different tool would, later, if the user starts it.
#
# Inside ``.vibe`` -- Vibe's home and a project's -- only what Vibe loads is
# protected, each with the loader that reads it (paths under vibe/vibe/):
# - the folder itself, so a write cannot replace it whole;
# - every file at its root: config.toml (core/config/layers/user.py), hooks.toml
#   (core/config/harness_files/_harness_manager.py), skills.toml
#   (core/skills/registry/_manifest.py), trusted_folders.toml
#   (core/trusted_folders.py), the managed-config, connector, experiment and model
#   caches (core/config/managed_config_cache.py,
#   app_server/_session_config_cache.py), ``AGENTS.md`` (read into every session
#   by _harness_manager.load_user_doc and, in a project, below its root by
#   find_subdirectory_agents_md), ``.env``, and whatever Vibe reads there next.
#   A root name with no dot is taken for a folder, so ``~/.vibe/qa-x`` is free;
# - folders Vibe loads code or instructions from: skills, agents, prompts, tools,
#   plugins, remote-plugins, plugin-staging, plugin-data, skills-registry-cache
#   (core/config/harness_files/_paths.py, core/plugins/remote.py), and the MCP
#   descriptor cache ``vibe_bot_mcp_descriptors`` (app_server/server.py), whose
#   tool descriptions reach the model, so a write there can inject instructions;
# - at any depth outside ``worktrees/``: ``plugins`` (the packages sessions run
#   hooks, MCP servers and skills from live in ``logs/session/plugins/``,
#   app_server/_plugins.py, reused without a digest check), ``mcp-descriptors``
#   (``logs/mcp-descriptors/``, app_server/_runtime.py), and ``journal`` and
#   ``scheduled-loops.json`` in a session folder, which are fed back to the model
#   (the unified session backend adapter). Any depth, because
#   ``[session_logging] save_dir`` may put sessions anywhere inside ``.vibe``;
#   it also holds a scratch folder's own ``plugins/`` or ``journal/``;
# - a ``hooks*`` folder: nothing loads it, but hooks.toml commands may run
#   scripts kept there;
# - any segment the shell may rewrite (a quote, a glob, a brace, an expansion, or
#   a backslash after a ``/``), which may become any of the above; and a segment
#   that may itself become ``.vibe`` or ``.agents`` (quoted or escaped into one,
#   a brace or a glob matching one -- only a glob opening with a dot --, an
#   expansion in a hidden name or right below the home folder), since what
#   follows may then be
#   anything in it. In ``worktrees/`` only a segment that may become ``..``
#   counts (a backslash may hide one): a pattern or a glob there stays inside
#   the checkout.
# MCP servers are configured in config.toml, so no ``mcp*`` name is needed. In
# ``.agents`` (``~/.agents`` and a project's), Vibe loads ``skills/``
# (core/config/harness_files/_paths.py, core/paths/_local_config_files.py).
# Everything else -- QA scratch dirs, the rest of ``logs/``, ``scratch/``,
# ``cache/``, ``locks/`` and the git worktrees in ``worktrees/`` -- is never
# loaded, so writing there decides nothing about what runs later. Vibe's side
# keeps this list honest: a test there checks every path constant under its home
# against this guard. A ``.vibe`` or ``.git/hooks`` inside a worktree's
# checkout still matches. A path climbing with ``..`` is matched once
# ``_normalisations`` cancels it.
#
# This list, and ``_TOOLCHAIN_CONFIG``, judge the paths of the write builtins.
# Every shell line goes to
# main's whole-line scan, unless it is on the Host's read allowlist, frozen
# verbatim in
# ``_protected_paths_main_scan`` (all of ``.vibe`` but ``worktrees/``, git hooks
# and config, shell startup files), plus ``_BEYOND_MAIN``. A word in
# ``.vibe/scratch/<id>`` or in a session's scratchpad is judged by this list
# instead, unless the line may
# leave it.
_VIBE_LOADED_FOLDERS = frozenset({
    "skills",
    "agents",
    "prompts",
    "plugins",
    "tools",
    "remote-plugins",
    "plugin-staging",
    "plugin-data",
    "skills-registry-cache",
    "vibe_bot_mcp_descriptors",
})
_VIBE_LOADED_ANYWHERE = frozenset({
    "plugins",
    "mcp-descriptors",
    "journal",
    "scheduled-loops.json",
})
_AGENTS_LOADED_FOLDERS = frozenset({"skills"})
_LOADING_DIRECTORY = re.compile(r"(?<![\w.-])\.(vibe|agents)(?![\w.-])", re.IGNORECASE)
# What ends a path glued to code, an option or another word.
_AROUND_PATH = frozenset(" \t\n=();,<>|&`")
_QUOTES = frozenset("'\"")
# Where a path in shell text ends.
_PATH_END = re.compile(r"[\s;|&<>()]")
# Characters with which the shell may rewrite a segment into another name.
_REWRITING = frozenset("'\"*?[{$`")
_SEPARATORS = re.compile(r"[/\\]")
_GLOBBING = frozenset("*?[")
_EXPANDING = frozenset("$`{")
_UNQUOTED = re.compile(r"['\"\\;|&<>()]")
_HOME_SEGMENT = re.compile(r"(?:^|[=:])(?:~|\$HOME|\$\{HOME\})$")
# Past this many brace forms a word is taken to be possibly anything.
_MAX_BRACE_FORMS = 64
_BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")
# What this guard protects beyond main's scan, matched on every token of a
# line off the read allowlist. ``.agents/skills`` is not here: running a script
# kept there is no write, and the scan cannot tell the two apart.
_BEYOND_MAIN = re.compile(
    r"(?<![\w.-])\.config/git/config(?![\w-])|"
    r"\bcore\.hookspath\b|"
    r"(?<![\w.-])\.ssh/config(?![\w-])|"
    r"(?<![\w.-])\.(gitconfig|envrc|husky)(?![\w.-])|"
    r"(?<![\w.-])\.(bash_login|zlogin)(?![\w-])",
    re.IGNORECASE,
)
# A shell word naming a file that grants access, or a program that writes one.
_ACCESS_NAME = re.compile(
    r"(?<![\w.-])(administrators_)?authorized_keys2?(?![\w-])|"
    r"(?<![\w.-])\.ssh/(rc|environment)(?![\w.-])|"
    r"(?<![\w.-])(sshd_config|sudoers)(?![\w-])|"
    r"(?<![\w.-])(ssh-copy-id|visudo)(\.exe)?(?![\w.-])",
    re.IGNORECASE,
)
# The path of a file that grants access, as a write tool names it: ``/etc``
# only where an absolute path starts, also through macOS's ``/private``, so
# a project's relative ``etc/sudoers`` is free; and Windows'
# ``ProgramData/ssh``.
_ETC_ACCESS = r"etc/(sudoers|ssh/sshd_config)(\.d(?=/|$)|(?![\w.-]))"
_ACCESS_PATH = (
    r"(?<![\w.-])\.ssh/((authorized_keys2?|rc|environment)(?![\w.-]))|"
    rf"^(?:/private)?/{_ETC_ACCESS}|"
    r"(?<![\w.-])programdata/ssh/(administrators_authorized_keys|sshd_config)"
    r"(?![\w.-])"
)
_ACCESS_FILE = re.compile(_ACCESS_PATH, re.IGNORECASE)
# The same files in any folder, for a write tool's path that climbs with
# ``..`` or starts with ``~``: where it lands depends on the home and the
# working folder, which this guard does not know.
_ACCESS_ANYWHERE = re.compile(
    rf"{_ACCESS_PATH}|(?<![\w.-]){_ETC_ACCESS}", re.IGNORECASE
)
_PROTECTED_PATH = re.compile(
    rf"{_ACCESS_PATH}|"
    r"(?<![\w.-])\.git/(hooks|config)(?![\w-])|"
    r"(?<![\w.-])\.config/git/config(?![\w-])|"
    r"\bcore\.hookspath\b|"
    r"(?<![\w.-])\.ssh/config(?![\w-])|"
    r"(?<![\w.-])\.(gitconfig|envrc|husky)(?![\w.-])|"
    r"(?<![\w.-])\.(bashrc|zshrc|bash_profile|bash_login|zshenv|zprofile|zlogin|profile)"
    r"(?![\w-])",
    re.IGNORECASE,
)
_TOOLCHAIN_CONFIG = re.compile(
    r"(?<![\w.-])\.git/worktrees/[^/]+/(config(\.worktree)?|commondir)(?![\w-])|"
    r"(?<![\w.-])\.git/modules/(?:(?!refs/(?:heads|tags|remotes|notes)/|logs/refs/)[^/]+/)+"
    r"(config|hooks|commondir)(?![\w-])|"
    r"(?<![\w.-])\.git/commondir(?![\w.-])|"
    r"(?<![\w.-])\.git$|"
    r"(?<![\w.-])\.cargo/config(\.toml)?(?![\w.-])|"
    r"(?<![\w.-])\.(npmrc|yarnrc|yarnrc\.yml|bazelrc|bazelrc\.user)(?![\w.-])|"
    r"(?<![\w.-])\.(bazelversion|bazeliskrc)(?![\w.-])|"
    r"(?<![\w.-])(user\.bazelrc|gradle\.properties)(?![\w.-])|"
    r"(?<![\w.-])tools/bazel(\.[\w-]+)*(?![\w./-])|"
    r"(?<![\w.-])\.yarn/(releases|plugins)(?![\w.-])|"
    r"(?<![\w.-])\.pnp\.(cjs|js|loader\.mjs)(?![\w.-])|"
    r"(?<![\w.-])\.pnpmfile\.[cm]?js(?![\w.-])|"
    r"(?<![\w.-])bunfig\.toml(?![\w.-])|"
    r"(?<![\w.-])\.?mise(\.[\w-]+)*\.toml(?![\w.-])|"
    r"(?<![\w.-])mise/(config(\.[\w-]+)*\.toml|conf\.d/[^/]+\.toml)(?![\w.-])|"
    r"(?<![\w.-])(\.config/mise|\.mise)(?![\w.-])|"
    r"(?<![\w.-])\.mvn/(extensions\.xml|jvm\.config|maven\.config|wrapper)(?![\w.-])|"
    r"(?<![\w.-])gradle/wrapper(?![\w.-])|"
    r"(?<![\w.-])\.pre-commit-config\.ya?ml(?![\w.-])|"
    r"(?<![\w.-])\.?lefthook(-local)?\.(ya?ml|json|jsonc|toml)(?![\w.-])",
    re.IGNORECASE,
)

# Builtins that modify a file they name in an argument. Reads are excluded: opening
# ``.vibe/config.toml`` decides nothing about what runs later, and prompting on it
# spends the user's attention on a non-event.
_WRITE_TOOLS = frozenset({"file_system.write_file", "file_system.edit"})
# Argument names carrying a path on those builtins.
_PATH_ARGUMENTS = ("path", "file_path")

# Builtins that hand over text a shell executes. A background start runs its
# command through the shell, so it is a bash call in every way but its name;
# a write delivers its text to a process the ``process.start`` gate let start,
# and an interactive one -- a REPL, ``bash -i``, ssh -- executes every line.
# The token scan over-matches free-form text, and the cost is one prompt.
_SHELL_TEXT_ARGUMENTS: dict[str, str] = {
    "file_system.bash": "command",
    "process.start": "command",
    "process.write": "text",
}

# Spellings that reach the same file: a backslash separator, a doubled slash and a
# "." segment. All three only ever *join* what they sit between, so applying them
# can reveal a protected path but never hide one.
_JOINING_NOISE = (
    (re.compile(r"\\"), "/"),
    (re.compile(r"/{2,}"), "/"),
    (re.compile(r"/\.(?=/)"), ""),
)
# ``..`` is different in kind: it *cancels* the segment before it. That is what
# lets ``.git/foo/../hooks`` reach ``.git/hooks``, and also what lets a crafted
# operand delete the protected segment from the text we are about to search.
_PARENT_SEGMENT = re.compile(r"[^/]+/\.\.(?:/|$)")
# One command-line token. A path operand does not span whitespace.
_ARGV_SPAN = re.compile(r"\S+")


def _normalisations(text: str) -> Iterator[str]:
    """Every spelling of ``text`` this guard treats as reaching the same file.

    Yields rather than returning one answer because ``..`` cancellation is not
    confluent: a protected segment can exist in the middle of the rewrite and be
    gone by the end. ``re.sub`` also applies every non-overlapping match in a single
    pass, so two cancellations can happen at once and the segment between them never
    becomes a string anyone could inspect:

        .git/x/../hooks;/../tmp   --one sub()-->   .git/tmp

    So cancellation is applied one occurrence at a time and each step is yielded.
    The caller searches all of them, which makes the whole normalisation additive by
    construction: it can reveal a protected path, never conceal one. Earlier
    revisions instead tried to stop the erasure by narrowing what counts as a token
    -- first on whitespace, then on ``;``, ``&``, ``|`` -- which is an unbounded list
    and fixes one spelling per round.

    Terminates because each cancellation removes at least one character.
    """
    yield text
    for pattern, replacement in _JOINING_NOISE:
        previous = None
        while previous != text:
            previous = text
            text = pattern.sub(replacement, text)
    yield text
    while True:
        cancelled = _PARENT_SEGMENT.sub("", text, count=1)
        if cancelled == text:
            return
        text = cancelled
        yield text


def _names_protected_path(text: str) -> str | None:
    """The path that decides what runs next a spelling of ``text`` names, as
    that spelling writes it, cut where shell code or an option glues on;
    ``None`` when no spelling names one.
    """
    for form in _normalisations(text):
        match = _PROTECTED_PATH.search(form)
        if match is None and _reaches_what_vibe_loads(form):
            match = _LOADING_DIRECTORY.search(form)
            if match is None:
                return form
        if match is not None:
            return _path_around(form, match.start(), match.end())
    return None


def _path_around(text: str, start: int, end: int) -> str:
    """The path in ``text`` that spans ``start``..``end``. A quote ends it only
    where it closes against code (``open('.vibe/x', 'a')``), not inside a
    quoted segment (``sk''ills``, ``~/".vibe"``).
    """
    while start > 0 and not _ends_path(text, start - 1, -1):
        start -= 1
    while end < len(text) and not _ends_path(text, end, 1):
        end += 1
    return text[start:end]


def _ends_path(text: str, index: int, step: int) -> bool:
    if text[index] in _AROUND_PATH:
        return True
    if text[index] not in _QUOTES:
        return False
    while 0 <= index < len(text) and text[index] in _QUOTES:
        index += step
    return not 0 <= index < len(text) or text[index] in _AROUND_PATH


def _reaches_what_vibe_loads(text: str) -> bool:
    """Whether ``text`` names, or may be rewritten into, something Vibe loads
    in a ``.vibe`` or ``.agents`` folder.
    """
    if _rewritten_loading_directory(text):
        return True
    for match in _LOADING_DIRECTORY.finditer(text):
        rest = text[match.end() :]
        end = _PATH_END.search(rest)
        rest = rest if end is None else rest[: end.start()]
        quote = rest[-1:]
        if quote in {"'", '"'} and text[: match.start()].count(quote) % 2 == 1:
            rest = rest[:-1]
        if _loaded_below(match.group(1).lower(), rest):
            return True
    return False


def _loaded_below(folder: str, rest: str) -> bool:
    """Whether ``rest``, what follows a ``.vibe`` or ``.agents`` segment, is the
    folder itself or something Vibe loads in it.
    """
    if not rest or rest[0] not in "/\\":
        return True
    body = rest[1:]
    segments = [
        segment for segment in _SEPARATORS.split(body) if segment not in {"", "."}
    ]
    if not segments:
        return True
    # In a worktree only a segment that may become ``..`` leaves the checkout,
    # also once the shell drops its escapes (``\\.\\.``).
    # Under POSIX a backslash is no separator: ``worktrees\\x`` is no worktree.
    first = body.split("/")[0] if rest[0] == "/" else segments[0]
    if first.lower() == "worktrees" and folder == "vibe":
        escaped = body.split("/") if rest[0] == "/" else []
        return any(
            "\\" in segment and segment.replace("\\", "") == ".." for segment in escaped
        ) or any(_may_climb(segment) for segment in segments)
    rewritten = any(_REWRITING & set(segment) for segment in segments) or (
        rest[0] == "/" and "\\" in body
    )
    if rewritten:
        return True
    names = [segment.lower() for segment in segments]
    if folder == "agents":
        return names[0] in _AGENTS_LOADED_FOLDERS
    return (
        names[0] in _VIBE_LOADED_FOLDERS
        or names[0].startswith("hooks")
        # Anything directly under .vibe, however it is spelled (``config.toml/``).
        or (len(names) == 1 and "." in names[0])
        or (
            names[0] != "worktrees"
            and any(name in _VIBE_LOADED_ANYWHERE for name in names)
        )
    )


def _may_climb(segment: str) -> bool:
    """Whether the shell may rewrite ``segment`` into ``..``: an expansion,
    or a quote, escape, brace or hidden-name glob that spells or matches it.
    A plain ``..`` is ``_normalisations``' to cancel.
    """
    if not (_REWRITING | {"\\"}) & set(segment):
        return False
    if "$" in segment or "`" in segment:
        return True
    forms = _brace_forms(_UNQUOTED.sub("", segment))
    if forms is None:
        return True
    return any(
        form == ".."
        or (
            _GLOBBING & set(form)
            and form.startswith((".", "["))
            and fnmatch.fnmatchcase("..", form)
        )
        for form in forms
    )


def _rewritten_loading_directory(text: str) -> bool:
    """Whether a segment of ``text`` the shell rewrites may become ``.vibe`` or
    ``.agents``: quoted or escaped into one, a glob or brace that matches one,
    or an expansion in a hidden name or right below the home folder.
    """
    segments = text.split("/")
    for index, segment in enumerate(segments):
        if not (_REWRITING | {"\\"}) & set(segment):
            continue
        plain = _UNQUOTED.sub("", segment)
        forms = _brace_forms(plain)
        if forms is None:
            return True
        if any(
            form.lower() in {".vibe", ".agents"}
            or (
                # A glob reaches a hidden name only from a leading dot.
                _GLOBBING & set(form)
                and form.startswith((".", "["))
                and any(
                    fnmatch.fnmatchcase(name, form.lower())
                    for name in (".vibe", ".agents")
                )
            )
            for form in forms
        ):
            return True
        after_home = index > 0 and _HOME_SEGMENT.search(segments[index - 1])
        expands = bool(_EXPANDING & set(plain))
        if expands and (plain.startswith(".") or after_home):
            return True
    return False


def _brace_forms(text: str) -> list[str] | None:
    """Every brace expansion of ``text``; ``None`` past ``_MAX_BRACE_FORMS``,
    which the callers take as possibly anything. Duplicate forms count toward
    the cap.
    """
    done: list[str] = []
    pending = [text]
    while pending:
        form = pending.pop()
        group = _BRACES.search(form)
        if group is None:
            done.append(form)
            continue
        pending.extend(
            form[: group.start()] + choice + form[group.end() :]
            for choice in group.group(1).split(",")
        )
        if len(done) + len(pending) > _MAX_BRACE_FORMS:
            return None
    return done


def protected_target(
    tool_name: str,
    args: Mapping[str, JsonValue],
    *,
    shell_read_allowlisted: bool = False,
) -> str | None:
    """The execution-deciding path this call may write, or the file that
    grants access it names; ``None`` when neither.

    A write builtin states its path as an argument, so the answer is exact. A
    shell line that names a file granting access is held, read allowlist or
    not. Any other line is judged by main's whole-line scan, plus the paths
    main does not protect, unless the Host matched the whole line to its
    read-only allowlist (``shell_read_allowlisted``): then the classifier
    judges it. No Host, or text written to a live process, gets the scan.
    """
    text_argument = _SHELL_TEXT_ARGUMENTS.get(tool_name)
    if text_argument is not None:
        text = _shell_text(tool_name, args.get(text_argument), args)
        if text is None:
            return None
        # A file that grants access is held when named, read allowlist or not.
        named = _names_access_file(text)
        if named is not None or shell_read_allowlisted:
            return named
        return _whole_line_match(tool_name, text_argument, text)
    if tool_name not in _WRITE_TOOLS:
        return None
    return next(
        (
            _names_written_protected_path(value) or value
            for name in _PATH_ARGUMENTS
            if isinstance(value := args.get(name), str)
            and (_names_written_protected_path(value) or _reaches_access_file(value))
        ),
        None,
    )


def _shell_text(
    tool_name: str, text: object, args: Mapping[str, JsonValue]
) -> str | None:
    """The shell text of a call: its text argument, or for a write to a live
    process the ``bytesBase64`` it sends, decoded; ``None`` when neither.
    """
    if isinstance(text, str):
        return text
    raw = args.get("bytesBase64")
    if tool_name != "process.write" or not isinstance(raw, str):
        return None
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8", "replace")
    except ValueError:
        return None


def _reaches_access_file(path: str) -> bool:
    """Whether a write tool's ``path`` names a file that grants access: by
    its path, or, when it climbs with ``..`` or starts with ``~``, in any
    folder once ``..`` is cancelled.
    """
    climbs = path.startswith("~") or ".." in _SEPARATORS.split(path)
    pattern = _ACCESS_ANYWHERE if climbs else _ACCESS_FILE
    return any(pattern.search(form) for form in _normalisations(path))


def _names_access_file(text: str) -> str | None:
    """The file that grants access, or the program that writes one, that a
    spelling of ``text`` names; ``None`` when none does.
    """
    for form in _normalisations(text):
        if match := _ACCESS_NAME.search(form):
            return _path_around(form, match.start(), match.end())
    return None


def _names_written_protected_path(path: str) -> str | None:
    """What a write builtin's ``path`` reaches that decides what runs next, as
    ``_names_protected_path`` reports it; this adds the toolchain config, which
    only a write builtin's exact path is matched against.
    """
    if named := _names_protected_path(path):
        return named
    for form in _normalisations(path):
        if match := _TOOLCHAIN_CONFIG.search(form):
            return _path_around(form, match.start(), match.end())
    return None


def _whole_line_match(tool_name: str, text_argument: str, text: str) -> str | None:
    """The first token of ``text`` main's scan holds, or that names a path
    main does not protect; ``None`` when neither does. Main's scan holds a line
    exactly when one of its tokens alone would be held, so each is asked alone.
    """
    tokens = _ARGV_SPAN.findall(text)
    # Main's scan sees each word alone, so a relative write after a ``cd`` to a
    # literal directory (``cd .git && echo x >> config``) escapes it: each word
    # after a move is also scanned joined to that directory. This only adds
    # holds. The directory a ``cd`` command moves to is not joined itself; a
    # ``cd`` word that is only an argument (``touch cd config``) still is.
    moves = _moves(text)
    words = [
        (start, word)
        for span in _ARGV_SPAN.finditer(text)
        for piece in _BETWEEN_OPERATORS.finditer(span.group())
        for start in [span.start() + piece.start()]
        if not any(begin <= start < end for begin, end, _, command in moves if command)
        # An option's value (``of=x``, ``--output=x``) may be the path written.
        for word in {piece.group(), piece.group().partition("=")[2]}
        if _PLAIN_WORD.fullmatch(word) and not word.startswith(("/", "-"))
    ]
    joined = [
        _canonical(posixpath.normpath(f"{directory}/{word}"))
        for _, end, directory, _ in moves
        if not _UNSPELLED.search(directory)
        for start, word in words
        if start >= end
    ]
    # A joined path is judged by what this guard protects, not by main's scan
    # of any ``.vibe`` word: a read of ``../../x`` from a worktree climbs into
    # ``~/.vibe`` without reaching anything Vibe loads. The written word
    # usually comes last: name it, not the program.
    named = next(
        (
            named
            for path in reversed(joined)
            if _protected_place(posixpath.dirname(path))
            and (named := _names_protected_path(path))
        ),
        None,
    )
    if named is not None:
        return named
    token = next(
        (
            token
            for token in tokens
            if _main_scan_holds(tool_name, text_argument, token, text)
            or any(_BEYOND_MAIN.search(form) for form in _normalisations(token))
        ),
        None,
    )
    # Named in the reason only: the protected path, not what is glued on.
    if token is None:
        return None
    return _names_protected_path(token) or token.strip(_GLUED) or token


def _main_scan_holds(tool_name: str, text_argument: str, token: str, text: str) -> bool:
    """Whether main's scan holds ``token``. Main's scan holds all of
    ``.vibe``, but Vibe never loads a projectless session's
    ``.vibe/scratch/<id>`` folder nor a session's scratchpad: a word only
    there is judged by this guard, unless ``text`` may leave it.

    The scratchpad check is a deliberate stopgap: a carve-out in front of
    the frozen main scan for a folder that sits under ``.vibe/logs``, not a
    judgement of resolved paths. Remove it once the scratchpad lives outside
    ``.vibe/logs`` or paths are judged resolved.
    """
    if _only_in_scratch(token) and not _may_escape_scratch(text):
        return _names_protected_path(token.strip(_QUOTES_AROUND)) is not None
    if _scratchpad_word(token) is not None and not _may_leave_scratchpad(text):
        return _names_protected_path(token) is not None
    return _main_scan.protected_target(tool_name, {text_argument: token}) is not None


_QUOTES_AROUND = "'\""
_VIBE_WORD = re.compile(r"(?<![\w.-])\.vibe(?![\w-])", re.IGNORECASE)
# A folder below ``scratch``, not the scratch root, ``.`` or ``..``.
_SCRATCH_BELOW = re.compile(
    r"[/\\]scratch[/\\]+(?!\.\.?(?:[/\\]|$))[^/\\]", re.IGNORECASE
)
_CONTINUATION = re.compile(r"\\\r?\n")
# A line the scratch exemption reads: literal words, quoted or not, with no
# expansion, glob, brace, subshell or comment, which may compute any path.
_LITERAL_LINE = re.compile(r"[\w.@%+,/:=~\\\s'\"<>|&;-]*")
# Once quotes and backslashes are gone: an append, which may build a path;
# a move to ``OLDPWD`` (a ``-`` word, also glued to an operator) or the
# directory stack; or a variable ``cd`` or ``~`` reads.
_SCRATCH_MOVES = re.compile(
    r"\+=|(?<![^\s;&|<>])-(?![^\s;&|<>])|~[-+]"
    r"|\b(?:pushd|popd|HOME|CDPATH|OLDPWD|PWD)\b"
)
_OPTION_CLIMB = re.compile(r"-\w+\.\.")
_UNSPELLING = re.compile(r"['\"\\]")
_QUOTE_MARKS = re.compile(r"['\"]")


def _only_in_scratch(token: str) -> bool:
    """Whether every ``.vibe`` that any spelling of ``token`` names is a
    projectless session's folder in ``scratch``, which Vibe never loads.
    """
    forms = list(_normalisations(token.strip(_QUOTES_AROUND)))
    found = [(form, match) for form in forms for match in _VIBE_WORD.finditer(form)]
    return bool(found) and all(
        _SCRATCH_BELOW.match(form, match.end()) for form, match in found
    )


@functools.lru_cache(maxsize=16)
def _may_escape_scratch(text: str) -> bool:
    """Whether ``text`` may leave a scratch folder or write what Vibe loads in
    it: anything but literal words, a ``..`` (alone or glued to a short
    option, with ``/`` or ``\\`` as separator), a move ``_SCRATCH_MOVES``
    names, a protected path however it is quoted, or a name in
    ``_VIBE_LOADED_ANYWHERE``.
    """
    text = _CONTINUATION.sub("", text)
    if not _LITERAL_LINE.fullmatch(text):
        return True
    plain = _UNSPELLING.sub("", text)
    if _SCRATCH_MOVES.search(plain):
        return True
    # A protected name spelled with quotes or backslashes, which main's scan
    # matches only as written, also glued to a scratch path by an operator.
    if any(
        not _only_in_scratch(word)
        and (
            _main_scan.protected_target("file_system.bash", {"command": word})
            or _BEYOND_MAIN.search(word)
        )
        for word in re.split(r"[\s;&|<>]+", plain)
    ):
        return True
    segments = {
        *re.split(r"[\s/;&|<>=:]+", plain),
        *re.split(r"[\s/\\;&|<>=:]+", _QUOTE_MARKS.sub("", text)),
    }
    return any(
        segment == ".."
        or _OPTION_CLIMB.fullmatch(segment)
        or segment.lower() in _VIBE_LOADED_ANYWHERE
        for segment in segments
    )


# The scratchpad of any session in ``~/.vibe``, written without anything the
# shell rewrites: ``~/.vibe/logs/session/unified/<session id>/scratchpad/...``.
_SCRATCHPAD_WORD = re.compile(
    r"(?P<root>(?:~|(?:/[\w.@%+-]+)*)/\.vibe/logs/session/unified/"
    r"(?P<id>[\w-][\w.-]*)/scratchpad)(?:/[\w.@%+-]*)*"
)
# Past this many entries a scratchpad is taken to hold a link.
_MAX_SCRATCHPAD_ENTRIES = 20_000
_MOVING_VARIABLES = re.compile(r"\b(?:HOME|CDPATH|OLDPWD)\b")
# A link made, a directory moved to, or ``xargs`` splitting a word into
# others may lead out of the scratchpad. So may an archive, copy or clone
# tool: each can put a link in the scratchpad, and an archive or a clone
# also writes the paths its input (the archive, the repository) names, not
# only the ones on the line.
_LINKS_OR_MOVES = frozenset(
    {"ln", "cd", "pushd", "popd", "xargs"}
    | {"tar", "bsdtar", "unzip", "cpio", "7z", "7za", "rsync", "git"}
)
# A second command may make the link the first one's word then follows
# (``git clone`` or ``tar x`` into the scratchpad, then a write in it).
# ``2>&1``, ``&>`` and ``>&`` are one command's redirections.
_MORE_THAN_ONE_COMMAND = re.compile(r"[;\n\r`|]|\$\(|[<>]\(|(?<!>)&(?!>)")
_SEGMENT_SPLIT = re.compile(r"[\s/;&|()<>=:]+")


def _scratchpad_word(token: str) -> str | None:
    """``token``, bare or out of one pair of quotes, when it is a path in the
    scratchpad of a session in ``~/.vibe`` that no link takes elsewhere.
    """
    word = token.rstrip(";&|)")
    # A quoted ``~`` stays literal, so only an absolute path is unquoted.
    if word[:1] in _QUOTES and word[1:2] == "/" and word.endswith(word[0]):
        word = word[1:-1]
    match = _SCRATCHPAD_WORD.fullmatch(word)
    if match is None or ".." in word:
        return None
    root = Path(match["root"]).expanduser()
    vibe_home = Path("~/.vibe").expanduser()
    if root != vibe_home / "logs" / "session" / "unified" / match["id"] / "scratchpad":
        return None
    return word if _stays_in(Path(word).expanduser(), root) else None


def _stays_in(path: Path, root: Path) -> bool:
    """Whether ``path`` stays in ``root``, however the shell opens it:
    ``root`` is a real directory holding no symlink and no file with another
    hard link, and ``path`` is a directory or a file in it, or a new name in
    one of its directories.
    """
    try:
        if not path.is_relative_to(root) or os.path.realpath(root) != str(root):
            return False
        pending, seen = [str(root)], 0
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if seen > _MAX_SCRATCHPAD_ENTRIES or entry.is_symlink():
                        return False
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.stat(follow_symlinks=False).st_nlink > 1:
                        return False
        try:
            found = path.lstat()
        except FileNotFoundError:
            return path.parent.is_dir()
        return stat.S_ISDIR(found.st_mode) or stat.S_ISREG(found.st_mode)
    except (OSError, ValueError):
        return False


def _may_leave_scratchpad(text: str) -> bool:
    """Whether ``text`` may leave a scratchpad it names, or write what Vibe
    loads in it: more than one command, a ``..`` in any spelling (plain,
    quoted, escaped, globbed, braced, expanded or split by a line
    continuation), a move through ``HOME``, ``CDPATH`` or ``OLDPWD``, a word
    that may name one of ``_LINKS_OR_MOVES`` (``ln``, ``cd``, ``xargs``, an
    archive tool, ``rsync`` or ``git``), or one of ``_VIBE_LOADED_ANYWHERE``.
    """
    text = _CONTINUATION.sub("", text)
    return (
        ".." in text
        or _MORE_THAN_ONE_COMMAND.search(text) is not None
        or _MOVING_VARIABLES.search(text) is not None
        or any(
            _may_climb(segment)
            or _may_name(segment, _VIBE_LOADED_ANYWHERE | _LINKS_OR_MOVES)
            for segment in _SEGMENT_SPLIT.split(text)
        )
    )


def _may_name(segment: str, names: frozenset[str]) -> bool:
    """Whether ``segment``, quoted, escaped, braced or globbed, may name one
    of ``names``.
    """
    forms = _brace_forms(_UNQUOTED.sub("", segment).lower())
    if forms is None:
        return True
    return any(
        form == name or (_GLOBBING & set(form) and fnmatch.fnmatchcase(name, form))
        for form in forms
        for name in names
    )


_GLUED = ";&|)},'\""
# The literal directory any ``cd`` or ``pushd`` word moves to, once quotes
# and backslashes are gone: also behind ``command``, ``builtin``, an
# assignment or a keyword, and spelled ``\cd`` or ``'cd'``. A word that only
# looks like one (``echo cd .git``) may add a hold, never drop one.
_MOVED_TO = re.compile(
    r"(?<![\w./=-])(?:cd|pushd)\s+(?:-[LPe@]+\s+|--\s+)*([^\s;&|()<>]+)"
)
# What may come before a ``cd`` that is the command: a separator, then
# keywords, ``command``, ``builtin`` or assignments.
_AT_COMMAND = re.compile(
    r"(?:^|[;&|(\n{])\s*(?:(?:then|do|else|elif|if|!|time|command|builtin"
    r"|\w+=\S*)\s+)*$"
)
_SPELLING_MARKS = frozenset("'\"\\")


def _moves(text: str) -> list[tuple[int, int, str, bool]]:
    """Each literal directory a ``cd`` or ``pushd`` moves to, with where it
    starts and ends in ``text`` and whether the ``cd`` is the command.
    """
    kept = [index for index, char in enumerate(text) if char not in _SPELLING_MARKS]
    plain = "".join(text[index] for index in kept)
    return [
        (
            kept[move.start(1)],
            kept[move.end(1) - 1] + 1,
            move.group(1),
            _AT_COMMAND.search(plain[: move.start()]) is not None,
        )
        for move in _MOVED_TO.finditer(plain)
    ]


_UNSPELLED = re.compile(r"[$`*?\[{]")
# A word a relative path may be: no quote, brace, glob or expansion that the
# joined path would only spell, not reach. An ``a=b`` word is not one, but
# its value ``b`` is tried on its own.
_PLAIN_WORD = re.compile(r"[\w.@%+,/-]+")
# A word between the operators it may be glued to (``x>config``,
# ``.git;echo``, ``config)``).
_BETWEEN_OPERATORS = re.compile(r"[^<>;&|()]+")
_PROTECTED_NAMES_ANY_CASE = re.compile(
    r"(?<![^/])\.(git|husky|vibe)(?=/|$)", re.IGNORECASE
)


def _canonical(path: str) -> str:
    """``path`` with ``.git``, ``.husky`` and ``.vibe`` in lower case: the
    file system may not tell the cases apart.
    """
    return _PROTECTED_NAMES_ANY_CASE.sub(lambda match: match.group(0).lower(), path)


def _protected_place(directory: str) -> bool:
    """Whether a relative write from ``directory`` may land on a protected
    path: the home folder, ``.ssh`` or ``.config/git`` (whose ``config``
    is protected), or a folder in ``.git``, ``.husky`` or a ``.vibe`` other
    than its worktrees. Elsewhere a joined word only over-matches (a read of
    ``../x`` from a worktree climbs into ``~/.vibe``).
    """
    if directory in {"~", "$HOME", "${HOME}"}:
        return True
    parts = [part.lower() for part in directory.split("/")]
    return any(
        part in {".git", ".husky", ".ssh"}
        or (part == ".config" and parts[index + 1 : index + 2] == ["git"])
        or (part == ".vibe" and parts[index + 1 : index + 2] != ["worktrees"])
        for index, part in enumerate(parts)
    )


def writes_protected_file(tool_name: str, args: Mapping[str, JsonValue]) -> bool:
    """Whether a file write tool writes a path that decides what runs later."""
    return tool_name in _WRITE_TOOLS and protected_target(tool_name, args) is not None


def protected_write_reason(tool_name: str, target: str) -> str:
    """Why a call that may write ``target`` goes to the user."""
    if tool_name in _WRITE_TOOLS and _reaches_access_file(target):
        return f"This writes {target}, which grants access to this machine."
    if tool_name not in _WRITE_TOOLS and _ACCESS_NAME.search(target):
        return f"This command names {target}, which can grant access to a machine."
    if tool_name in _WRITE_TOOLS:
        return f"This writes {target}, which decides what runs later."
    return (
        f"Vibe couldn't tell whether this command writes {target}, which "
        "decides what runs later."
    )


__all__ = ["protected_target", "protected_write_reason", "writes_protected_file"]
