from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.stubs.process_services import fake_process_services
from vibe.app_server._plugins import (
    packaged_builtin_plugin_roots,
    resolve_plugin_skills,
)
from vibe.app_server._runtime import _build_unified_system_instructions
from vibe.app_server._skills import discover_session_skills
from vibe.app_server._workspace_assets import WorkspaceAssetsCache
from vibe.core.agents.manager import AgentManager
from vibe.core.agents.models import AgentProfile
from vibe.core.config import build_default_orchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.plugins import PluginResolver, _content as plugin_content
from vibe.core.skills.manager import SkillManager
from vibe.core.skills.models import SkillScope
from vibe.core.tools.builtins.skill import render_skill_result, sample_skill_files
from vibe.core.trusted_folders import TrustedFoldersManager


def _write_skill(root: Path, name: str, description: str, body: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_md


def _write_plugin(
    root: Path,
    name: str,
    *,
    skill_name: str = "helper",
    skill_body: str = "Helper body.",
    extra_files: dict[str, str] | None = None,
) -> Path:
    plugin_dir = root / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": f"{name} plugin",
        }),
        encoding="utf-8",
    )
    _write_skill(plugin_dir / "skills", skill_name, f"{skill_name} desc", skill_body)
    for rel, text in (extra_files or {}).items():
        path = plugin_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return plugin_dir


def _harness_files(cwd: Path, *, trusted: bool, tmp_path: Path) -> HarnessFilesManager:
    trust_store = TrustedFoldersManager().for_session()
    if trusted:
        trust_store.trust_for_session(cwd)
    return HarnessFilesManager(sources=("project",), cwd=cwd, trust_store=trust_store)


def test_builtin_plugin_skills_and_rendered_payloads_share_string_identity(
    tmp_path: Path,
) -> None:
    cache = WorkspaceAssetsCache()
    builtin_roots = packaged_builtin_plugin_roots()
    assert builtin_roots

    first = PluginResolver(
        builtin_roots=builtin_roots, data_root_base=tmp_path / "data", asset_cache=cache
    ).resolve()
    second = PluginResolver(
        builtin_roots=builtin_roots, data_root_base=tmp_path / "data", asset_cache=cache
    ).resolve()

    assert first.skills
    assert set(first.skills) == set(second.skills)
    for name, first_skill in first.skills.items():
        second_skill = second.skills[name]
        assert first_skill.prompt is second_skill.prompt
        files_a = sample_skill_files(first_skill.skill_dir)
        files_b = sample_skill_files(second_skill.skill_dir)
        rendered_a = render_skill_result(first_skill, files_a)
        rendered_b = render_skill_result(second_skill, files_b)
        assert rendered_a.content is rendered_b.content


def test_plugin_digest_cache_avoids_rehash_and_invalidates_on_nested_edit(
    tmp_path: Path,
) -> None:
    cache = WorkspaceAssetsCache()
    plugins_dir = tmp_path / "plugins"
    plugin_root = _write_plugin(
        plugins_dir, "acme", extra_files={"skills/helper/nested/ref.txt": "version-1"}
    )

    real_digest_file = plugin_content._digest_file
    hash_calls = 0

    def spy_digest_file(path: Path) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return real_digest_file(path)

    with patch.object(plugin_content, "_digest_file", side_effect=spy_digest_file):
        first = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        calls_after_first = hash_calls
        assert calls_after_first > 0

        second = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert hash_calls == calls_after_first
        assert first.plugins[0].content_digest == second.plugins[0].content_digest
        assert first.skills["acme:helper"].prompt is second.skills["acme:helper"].prompt

        # Nested file edit must invalidate immediately.
        (plugin_root / "skills" / "helper" / "nested" / "ref.txt").write_text(
            "version-2-updated", encoding="utf-8"
        )
        third = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert third.plugins[0].content_digest != first.plugins[0].content_digest
        assert hash_calls > calls_after_first

        # Adding a deeply nested file must invalidate immediately.
        added = plugin_root / "skills" / "helper" / "nested" / "extra.txt"
        added.write_text("added", encoding="utf-8")
        fourth = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert fourth.plugins[0].content_digest != third.plugins[0].content_digest

        # Removing the added file must restore the previous digest immediately.
        added.unlink()
        fifth = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert fifth.plugins[0].content_digest == third.plugins[0].content_digest


@pytest.mark.asyncio
async def test_discover_session_skills_reuses_cache_and_invalidates_on_file_changes(
    tmp_path: Path,
) -> None:
    from vibe.core.skills import manager as skill_manager_mod

    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    skill_md = _write_skill(
        project / ".vibe" / "skills", "demo", "Original desc", "Body v1"
    )
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orchestrator = await build_default_orchestrator(harness_files=hf)

    real_read_skill = skill_manager_mod._read_skill_file
    parse_calls = 0

    def spy_read_skill(path: Path) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return real_read_skill(path)

    with patch.object(
        skill_manager_mod, "_read_skill_file", side_effect=spy_read_skill
    ):
        _, first = discover_session_skills(
            lambda: orchestrator.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        _, second = discover_session_skills(
            lambda: orchestrator.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        assert parse_calls == 1
        assert first.payloads["demo"] is second.payloads["demo"]
        assert first.catalogue[0].prompt is second.catalogue[0].prompt

        # Editing the skill file invalidates immediately.
        skill_md.write_text(
            "---\nname: demo\ndescription: Updated desc\n---\n\nBody v2 updated\n",
            encoding="utf-8",
        )
        _, third = discover_session_skills(
            lambda: orchestrator.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        assert parse_calls == 2
        assert "Body v2 updated" in third.payloads["demo"]

        # Adding a new skill invalidates immediately.
        second_md = _write_skill(
            project / ".vibe" / "skills", "extra", "Extra desc", "Extra body"
        )
        _, fourth = discover_session_skills(
            lambda: orchestrator.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        assert "extra" in fourth.payloads

        # Deleting the skill invalidates immediately.
        second_md.unlink()
        second_md.parent.rmdir()
        _, fifth = discover_session_skills(
            lambda: orchestrator.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        assert "extra" not in fifth.payloads


@pytest.mark.asyncio
async def test_agent_discovery_reuses_cache_and_invalidates_on_edit(
    tmp_path: Path,
) -> None:
    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    agents_dir = project / ".vibe" / "agents"
    agents_dir.mkdir(parents=True)
    agent_file = agents_dir / "reviewer.toml"
    agent_file.write_text(
        'display_name = "Reviewer"\ndescription = "Reviews PRs"\n', encoding="utf-8"
    )
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orch1 = await build_default_orchestrator(harness_files=hf)
    orch2 = await build_default_orchestrator(harness_files=hf)

    real_from_toml = AgentProfile.from_toml
    parse_calls = 0

    def spy_from_toml(path: Path) -> AgentProfile:
        nonlocal parse_calls
        parse_calls += 1
        return real_from_toml(path)

    with patch.object(AgentProfile, "from_toml", side_effect=spy_from_toml):
        first = AgentManager(orch1, None, harness_files=hf, agent_cache=cache)
        second = AgentManager(orch2, None, harness_files=hf, agent_cache=cache)
        assert parse_calls == 1
        assert first.available_agents["reviewer"] is second.available_agents["reviewer"]

        # Editing the agent file invalidates immediately.
        agent_file.write_text(
            'display_name = "Reviewer v2"\ndescription = "Reviews PRs thoroughly"\n',
            encoding="utf-8",
        )
        orch3 = await build_default_orchestrator(harness_files=hf)
        third = AgentManager(orch3, None, harness_files=hf, agent_cache=cache)
        assert parse_calls == 2
        assert third.available_agents["reviewer"].display_name == "Reviewer v2"


@pytest.mark.asyncio
async def test_untrusted_and_trusted_channels_never_share_workspace_assets(
    tmp_path: Path,
) -> None:
    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    _write_skill(
        project / ".vibe" / "skills", "project-only", "Secret skill", "Secret body"
    )
    agents_dir = project / ".vibe" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "project-agent.toml").write_text(
        'display_name = "Project Agent"\ndescription = "Trusted only"\n',
        encoding="utf-8",
    )
    _write_plugin(project / ".vibe" / "plugins", "project-plugin")

    trusted_hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    untrusted_hf = _harness_files(project, trusted=False, tmp_path=tmp_path)
    trusted_orch = await build_default_orchestrator(harness_files=trusted_hf)
    untrusted_orch = await build_default_orchestrator(harness_files=untrusted_hf)

    # Trusted populates cache first.
    _, trusted_skills = discover_session_skills(
        lambda: trusted_orch.config,
        harness_files=trusted_hf,
        plugin_skills={},
        plugin_contexts=(),
        skill_tool_available=True,
        workspace_assets=cache,
    )
    trusted_agents = AgentManager(
        trusted_orch, None, harness_files=trusted_hf, agent_cache=cache
    )
    trusted_plugin_skills, _ = await resolve_plugin_skills(
        trusted_hf,
        config_orchestrator=trusted_orch,
        builtin_plugin_roots=[],
        workspace_assets=cache,
    )
    assert "project-only" in trusted_skills.payloads
    assert "project-agent" in trusted_agents.available_agents
    assert "project-plugin:helper" in trusted_plugin_skills

    # Untrusted channel in the same cwd MUST NOT see any project asset.
    _, untrusted_skills = discover_session_skills(
        lambda: untrusted_orch.config,
        harness_files=untrusted_hf,
        plugin_skills={},
        plugin_contexts=(),
        skill_tool_available=True,
        workspace_assets=cache,
    )
    untrusted_agents = AgentManager(
        untrusted_orch, None, harness_files=untrusted_hf, agent_cache=cache
    )
    untrusted_plugin_skills, _ = await resolve_plugin_skills(
        untrusted_hf,
        config_orchestrator=untrusted_orch,
        builtin_plugin_roots=[],
        workspace_assets=cache,
    )
    assert "project-only" not in untrusted_skills.payloads
    assert "project-agent" not in untrusted_agents.available_agents
    assert "project-plugin:helper" not in untrusted_plugin_skills


@pytest.mark.asyncio
async def test_system_instructions_template_shares_string_identity(
    tmp_path: Path,
) -> None:
    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    project.mkdir()
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orch = await build_default_orchestrator(harness_files=hf)
    config = orch.config.model_copy(update={"include_project_context": True})

    first = _build_unified_system_instructions(
        config,
        hf,
        cwd=project,
        surface="cli",
        loadable_skills=("vibe:vibe", "vibe:worktree"),
        worktree_rule=True,
        orchestration=True,
        workspace_assets=cache,
    )
    second = _build_unified_system_instructions(
        config,
        hf,
        cwd=project,
        surface="cli",
        loadable_skills=("vibe:worktree", "vibe:vibe"),
        worktree_rule=True,
        orchestration=True,
        workspace_assets=cache,
    )
    assert first is second

    # Editing AGENTS.md immediately produces a fresh prompt.
    (project / "AGENTS.md").write_text(
        "# Project rules\nBe concise.\n", encoding="utf-8"
    )
    updated = _build_unified_system_instructions(
        config,
        hf,
        cwd=project,
        surface="cli",
        loadable_skills=("vibe:vibe", "vibe:worktree"),
        worktree_rule=True,
        orchestration=True,
        workspace_assets=cache,
    )
    assert updated != first
    assert "Be concise." in updated

    different = _build_unified_system_instructions(
        config,
        hf,
        cwd=project,
        surface="desktop",
        loadable_skills=("vibe:vibe", "vibe:worktree"),
        worktree_rule=True,
        orchestration=True,
        workspace_assets=cache,
    )
    assert different != updated


@pytest.mark.asyncio
async def test_process_services_plugin_package_store_is_singleton_per_root(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe.plugins import PluginPackageStore

    services = fake_process_services()
    try:
        root_a = tmp_path / "store-a"
        root_b = tmp_path / "store-b"
        sweep_calls = 0
        real_sweep = PluginPackageStore._sweep_temporaries

        def spy_sweep(self: PluginPackageStore) -> None:
            nonlocal sweep_calls
            sweep_calls += 1
            real_sweep(self)

        with patch.object(
            PluginPackageStore,
            "_sweep_temporaries",
            autospec=True,
            side_effect=spy_sweep,
        ):
            s1 = services.plugin_stores.get(root_a)
            s2 = services.plugin_stores.get(root_a)
            s3 = services.plugin_stores.get(root_b)

        assert s1 is s2
        assert s1 is not s3
        assert sweep_calls == 2
    finally:
        await services.close()


def test_skill_watch_change_invalidates_workspace_assets(tmp_path: Path) -> None:
    services = fake_process_services()
    project = tmp_path / "repo"
    plugin_root = _write_plugin(project / ".vibe" / "plugins", "demo")

    first = services.workspace_assets.digest_tree(plugin_root)
    assert first
    assert len(services.workspace_assets._tree_digests) == 1

    services.skill_watch.notify_change(plugin_root / "skills" / "helper" / "SKILL.md")
    assert len(services.workspace_assets._tree_digests) == 0


def test_copied_checkout_and_builtin_share_interned_skill_prompt(
    tmp_path: Path,
) -> None:
    cache = WorkspaceAssetsCache()
    plugins_a = tmp_path / "a"
    plugins_b = tmp_path / "b"
    _write_plugin(plugins_a, "shared", skill_body="Long shared body " * 50)
    _write_plugin(plugins_b, "shared", skill_body="Long shared body " * 50)

    res_a = PluginResolver(
        project_roots=[plugins_a], data_root_base=tmp_path / "data", asset_cache=cache
    ).resolve()
    res_b = PluginResolver(
        project_roots=[plugins_b], data_root_base=tmp_path / "data", asset_cache=cache
    ).resolve()

    assert res_a.skills["shared:helper"].prompt is res_b.skills["shared:helper"].prompt
    assert res_a.skills["shared:helper"].scope is SkillScope.PROJECT


@pytest.mark.asyncio
async def test_two_sessions_on_shared_process_services_share_assets_and_store(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe.plugins import PluginPackageStore
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.protocol import SessionOptions

    project = tmp_path / "repo"
    _write_skill(project / ".vibe" / "skills", "local-one", "Local skill", "Local body")
    _write_plugin(project / ".vibe" / "plugins", "local-plug")
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    services = fake_process_services()
    proc_a = HarnessProcess(hf, services=services)
    proc_b = HarnessProcess(hf, services=services)
    sweep_calls = 0
    real_sweep = PluginPackageStore._sweep_temporaries

    def spy_sweep(self: PluginPackageStore) -> None:
        nonlocal sweep_calls
        sweep_calls += 1
        real_sweep(self)

    try:
        with patch.object(
            PluginPackageStore,
            "_sweep_temporaries",
            autospec=True,
            side_effect=spy_sweep,
        ):
            ctx_a = await proc_a.build_unified_session_context(
                SessionOptions(cwd=str(project)), require_api_key=False
            )
            ctx_b = await proc_b.build_unified_session_context(
                SessionOptions(cwd=str(project)), require_api_key=False
            )
        deriv_a = ctx_a.derive(UnifiedSessionSettings())
        deriv_b = ctx_b.derive(UnifiedSessionSettings())

        assert ctx_a.plugin_store is not None
        assert ctx_a.plugin_store is ctx_b.plugin_store
        assert sweep_calls == 1
        assert (
            ctx_a.plugins.materialized.resolution.skills["vibe:vibe"].prompt
            is ctx_b.plugins.materialized.resolution.skills["vibe:vibe"].prompt
        )
        assert (
            deriv_a.skill_payloads["vibe:vibe"] is deriv_b.skill_payloads["vibe:vibe"]
        )
        assert (
            deriv_a.skill_payloads["local-one"] is deriv_b.skill_payloads["local-one"]
        )
        assert (
            deriv_a.core_config.system_instructions
            is deriv_b.core_config.system_instructions
        )
    finally:
        await proc_a.close()
        await proc_b.close()
        await services.close()


@pytest.mark.asyncio
async def test_agent_discovery_distinguishes_admin_layer_from_user_layer(
    tmp_path: Path,
) -> None:
    from vibe.core.config.layers.admin import AdminConfigLayer

    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    agents_dir = project / ".vibe" / "agents"
    agents_dir.mkdir(parents=True)
    # Invalid override for an unenforced session, but overridden by admin layer.
    (agents_dir / "custom.toml").write_text(
        'display_name = "Custom"\nauto_compact_threshold = 0\n', encoding="utf-8"
    )
    hf_enforced = _harness_files(project, trusted=True, tmp_path=tmp_path)
    hf_unenforced = HarnessFilesManager(
        sources=("user", "project"),
        cwd=project,
        trust_store=hf_enforced.trust_store,
        user_config={"auto_compact_threshold": 50_000},
    )

    enforced = await build_default_orchestrator(harness_files=hf_enforced)
    enforced.replace_or_append_layer(
        AdminConfigLayer.NAME, AdminConfigLayer(data={"auto_compact_threshold": 50_000})
    )
    await enforced.arebuild()

    unenforced = await build_default_orchestrator(harness_files=hf_unenforced)

    # Both have identical merged config JSON, yet different layer precedence.
    assert enforced.config.model_dump_json() == unenforced.config.model_dump_json()

    enforced_mgr = AgentManager(
        enforced, None, harness_files=hf_enforced, agent_cache=cache
    )
    unenforced_mgr = AgentManager(
        unenforced, None, harness_files=hf_unenforced, agent_cache=cache
    )

    assert enforced_mgr.available_agents["custom"].config_error is None
    assert unenforced_mgr.available_agents["custom"].config_error is not None


def test_sample_skill_files_skips_ignored_dirs_and_caps_walk(tmp_path: Path) -> None:
    cache = WorkspaceAssetsCache()
    skill_dir = _write_skill(tmp_path, "heavy", "Heavy skill", "Body").parent
    (skill_dir / "guide.md").write_text("guide", encoding="utf-8")
    scripts = skill_dir / "scripts"
    scripts.mkdir()
    (scripts / "build").write_text("#!/bin/sh\n", encoding="utf-8")
    nm = skill_dir / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    for i in range(250):
        (nm / f"mod-{i}.js").write_text("x", encoding="utf-8")

    files = cache.sample_skill_files(skill_dir)
    assert files == ["guide.md", "scripts/build"]
    resolved = skill_dir.resolve()
    assert resolved in cache._sampled_skill_files
    cached_fp = cache._sampled_skill_files[resolved][0]
    assert all("node_modules" not in entry[0] for entry in cached_fp.entries)

    # A skill dir exceeding MAX_WALKED_SKILL_ENTRIES must not retain unbounded stats.
    huge_dir = _write_skill(tmp_path, "huge", "Huge skill", "Body").parent
    for i in range(210):
        (huge_dir / f"f-{i:03d}.txt").write_text("x", encoding="utf-8")
    huge_files = cache.sample_skill_files(huge_dir)
    assert len(huge_files) == 10
    assert huge_dir.resolve() not in cache._sampled_skill_files


def test_skill_watch_notify_change_tolerates_symlink_loop(tmp_path: Path) -> None:
    services = fake_process_services()
    project = tmp_path / "repo"
    plugin_root = _write_plugin(project / ".vibe" / "plugins", "demo")
    services.workspace_assets.digest_tree(plugin_root)
    assert len(services.workspace_assets._tree_digests) == 1

    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    services.skill_watch.notify_change(loop_a)
    assert len(services.workspace_assets._tree_digests) == 0


def test_transient_plugin_read_error_is_not_cached(tmp_path: Path) -> None:
    from vibe.core.plugins import _native as native_mod

    cache = WorkspaceAssetsCache()
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "flaky")

    real_read_safe = native_mod.read_safe
    calls = 0

    def flaky_read(path: Path, *args: object, **kwargs: object) -> object:
        nonlocal calls
        if path.name == "plugin.json" and calls == 0:
            calls += 1
            raise PermissionError("temporary AV lock")
        return real_read_safe(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(native_mod, "read_safe", side_effect=flaky_read):
        first = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert not first.plugins

        second = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert [p.name for p in second.plugins] == ["flaky"]


@pytest.mark.asyncio
async def test_registry_skill_openai_metadata_edit_invalidates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.skills.models import ManifestEntry
    from vibe.core.skills.registry import _store as reg_store

    cache = WorkspaceAssetsCache()
    store_root = tmp_path / "reg-store"
    skill_dir = store_root / "skill-1" / "1"
    _write_skill(skill_dir.parent, "1", "Registry skill", "Body")
    # Rename frontmatter name to valid skill name
    (skill_dir / "SKILL.md").write_text(
        "---\nname: reg-demo\ndescription: Registry skill\n---\n\nBody\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(reg_store, "store_root", lambda: store_root)

    project = tmp_path / "repo"
    project.mkdir()
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orch = await build_default_orchestrator(harness_files=hf)
    pins = (ManifestEntry(name="reg-demo", skill_id="skill-1", version=1),)

    _, first = discover_session_skills(
        lambda: orch.config,
        harness_files=hf,
        plugin_skills={},
        plugin_contexts=(),
        skill_tool_available=True,
        session_pins=pins,
        workspace_assets=cache,
    )
    assert "reg-demo" in first.model_payloads

    meta_path = skill_dir / "agents" / "openai.yaml"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        "policy:\n  allow_implicit_invocation: false\n", encoding="utf-8"
    )

    _, second = discover_session_skills(
        lambda: orch.config,
        harness_files=hf,
        plugin_skills={},
        plugin_contexts=(),
        skill_tool_available=True,
        session_pins=pins,
        workspace_assets=cache,
    )
    assert "reg-demo" not in second.model_payloads


def test_plugin_package_stores_serializes_concurrent_first_creation(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import time

    from mistralai_vibe_local_harness.vibe.plugins import PluginPackageStore
    from vibe.app_server._workspace_assets import PluginPackageStores

    stores = PluginPackageStores()
    root = tmp_path / "storage"
    sweep_calls = 0
    real_sweep = PluginPackageStore._sweep_temporaries

    def slow_sweep(self: PluginPackageStore) -> None:
        nonlocal sweep_calls
        sweep_calls += 1
        time.sleep(0.05)
        real_sweep(self)

    with patch.object(
        PluginPackageStore, "_sweep_temporaries", autospec=True, side_effect=slow_sweep
    ):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: stores.get(root), range(4)))

    assert sweep_calls == 1
    assert len({id(s) for s in results}) == 1


def test_transient_plugin_skill_read_error_is_not_cached(tmp_path: Path) -> None:
    from vibe.core.plugins import _native as native_mod

    cache = WorkspaceAssetsCache()
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "flaky-skill")

    real_read_safe = native_mod.read_safe
    skill_fails = 0

    def flaky_read(path: Path, *args: object, **kwargs: object) -> object:
        nonlocal skill_fails
        if path.name == "SKILL.md" and skill_fails == 0:
            skill_fails += 1
            raise PermissionError("temporary lock on SKILL.md")
        return real_read_safe(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(native_mod, "read_safe", side_effect=flaky_read):
        first = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert [p.name for p in first.plugins] == ["flaky-skill"]
        assert "flaky-skill:helper" not in first.skills

        second = PluginResolver(
            project_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert "flaky-skill:helper" in second.skills


@pytest.mark.asyncio
async def test_transient_root_skill_read_error_is_not_cached(tmp_path: Path) -> None:
    from vibe.core.skills import manager as skill_manager_mod

    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    _write_skill(project / ".vibe" / "skills", "flaky", "Flaky skill", "Body")
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orch = await build_default_orchestrator(harness_files=hf)

    real_read_safe = skill_manager_mod.read_safe
    fails = 0

    def flaky_read(path: Path, *args: object, **kwargs: object) -> object:
        nonlocal fails
        if path.name == "SKILL.md" and fails == 0:
            fails += 1
            raise PermissionError("temporary lock on root SKILL.md")
        return real_read_safe(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(skill_manager_mod, "read_safe", side_effect=flaky_read):
        _, first = discover_session_skills(
            lambda: orch.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        assert "flaky" not in first.payloads

        _, second = discover_session_skills(
            lambda: orch.config,
            harness_files=hf,
            plugin_skills={},
            plugin_contexts=(),
            skill_tool_available=True,
            workspace_assets=cache,
        )
        assert "flaky" in second.payloads


@pytest.mark.asyncio
async def test_transient_agent_read_error_is_not_cached(tmp_path: Path) -> None:
    from vibe.core.agents.models import AgentProfile

    cache = WorkspaceAssetsCache()
    project = tmp_path / "repo"
    agents_dir = project / ".vibe" / "agents"
    agents_dir.mkdir(parents=True)
    agent_path = agents_dir / "flaky-agent.toml"
    agent_path.write_text('display_name = "Flaky"\n', encoding="utf-8")
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orch = await build_default_orchestrator(harness_files=hf)

    real_from_toml = AgentProfile.from_toml
    fails = 0

    def flaky_from_toml(path: Path) -> AgentProfile:
        nonlocal fails
        if path == agent_path and fails == 0:
            fails += 1
            raise PermissionError("temporary lock on agent toml")
        return real_from_toml(path)

    with patch.object(AgentProfile, "from_toml", side_effect=flaky_from_toml):
        first = AgentManager(orch, None, harness_files=hf, agent_cache=cache)
        assert "flaky-agent" not in first.available_agents

        second = AgentManager(orch, None, harness_files=hf, agent_cache=cache)
        assert "flaky-agent" in second.available_agents


def test_packaged_native_plugin_transient_error_is_not_cached(tmp_path: Path) -> None:
    from vibe.core.plugins import _native as native_mod

    cache = WorkspaceAssetsCache()
    plugins_dir = tmp_path / "builtin-plugins"
    _write_plugin(plugins_dir, "packaged-flaky", skill_name="helper")

    real_read_safe = native_mod.read_safe
    skill_fails = 0

    def flaky_read(path: Path, *args: object, **kwargs: object) -> object:
        nonlocal skill_fails
        if path.name == "SKILL.md" and skill_fails == 0:
            skill_fails += 1
            raise PermissionError("temporary lock on packaged SKILL.md")
        return real_read_safe(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(native_mod, "read_safe", side_effect=flaky_read):
        first = PluginResolver(
            builtin_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert [p.name for p in first.plugins] == ["packaged-flaky"]
        assert "packaged-flaky:helper" not in first.skills

        second = PluginResolver(
            builtin_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert "packaged-flaky:helper" in second.skills


def test_editing_builtin_plugin_updates_digest_and_avoids_pin_mismatch(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe.plugins import PluginPackageStore

    cache = WorkspaceAssetsCache()
    plugins_dir = tmp_path / "builtin-plugins"
    plugin_root = _write_plugin(
        plugins_dir, "editable-builtin", skill_name="helper", skill_body="Body v1"
    )
    store = PluginPackageStore(tmp_path / "storage")

    real_digest_file = plugin_content._digest_file
    hash_calls = 0

    def spy_digest_file(path: Path) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return real_digest_file(path)

    with patch.object(plugin_content, "_digest_file", side_effect=spy_digest_file):
        first = PluginResolver(
            builtin_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        first_hashes = hash_calls
        assert first_hashes > 0
        first_digest = first.plugins[0].content_digest
        store.ingest(plugin_root, expected=first_digest)

        second = PluginResolver(
            builtin_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        assert hash_calls == first_hashes
        assert (
            second.skills["editable-builtin:helper"].prompt
            is first.skills["editable-builtin:helper"].prompt
        )

        skill_md = plugin_root / "skills" / "helper" / "SKILL.md"
        skill_md.write_text(
            "---\nname: helper\ndescription: helper desc\n---\n\nBody v2 edited\n",
            encoding="utf-8",
        )

        updated = PluginResolver(
            builtin_roots=[plugins_dir],
            data_root_base=tmp_path / "data",
            asset_cache=cache,
        ).resolve()
        updated_digest = updated.plugins[0].content_digest
        assert updated_digest != first_digest
        assert "Body v2 edited" in updated.skills["editable-builtin:helper"].prompt
        store.ingest(plugin_root, expected=updated_digest)


@pytest.mark.asyncio
async def test_throwaway_storage_root_is_not_retained_in_process_plugin_stores(
    tmp_path: Path,
) -> None:
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server.protocol import SessionOptions

    project = tmp_path / "repo"
    project.mkdir()
    trust_store = TrustedFoldersManager().for_session()
    trust_store.trust_for_session(project)
    hf_off = HarnessFilesManager(
        sources=("user", "project"),
        cwd=project,
        trust_store=trust_store,
        user_config={"session_logging": {"enabled": False}},
    )
    hf_on = HarnessFilesManager(
        sources=("user", "project"),
        cwd=project,
        trust_store=trust_store,
        user_config={
            "session_logging": {"enabled": True, "save_dir": str(tmp_path / "logs")}
        },
    )
    services = fake_process_services()
    proc_off = HarnessProcess(hf_off, services=services)
    proc_on_a = HarnessProcess(hf_on, services=services)
    proc_on_b = HarnessProcess(hf_on, services=services)
    try:
        ctx_off = await proc_off.build_unified_session_context(
            SessionOptions(cwd=str(project)), require_api_key=False
        )
        assert ctx_off.plugin_store is None
        assert len(services.plugin_stores._stores) == 0
        assert len(services.plugin_stores._root_locks) == 0

        ctx_on_a = await proc_on_a.build_unified_session_context(
            SessionOptions(cwd=str(project)), require_api_key=False
        )
        ctx_on_b = await proc_on_b.build_unified_session_context(
            SessionOptions(cwd=str(project)), require_api_key=False
        )
        assert ctx_on_a.plugin_store is not None
        assert ctx_on_a.plugin_store is ctx_on_b.plugin_store
        assert len(services.plugin_stores._stores) == 1
    finally:
        await proc_off.close()
        await proc_on_a.close()
        await proc_on_b.close()
        await services.close()


@pytest.mark.asyncio
async def test_identical_root_skills_across_worktrees_share_interned_prompt(
    tmp_path: Path,
) -> None:
    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    shared_body = "Shared worktree skill body " * 40
    _write_skill(wt_a / ".vibe" / "skills", "shared", "Shared desc", shared_body)
    _write_skill(wt_b / ".vibe" / "skills", "shared", "Shared desc", shared_body)
    hf_a = _harness_files(wt_a, trusted=True, tmp_path=tmp_path)
    hf_b = _harness_files(wt_b, trusted=True, tmp_path=tmp_path)
    orch_a = await build_default_orchestrator(harness_files=hf_a)
    orch_b = await build_default_orchestrator(harness_files=hf_b)

    mgr_a = SkillManager(config_getter=lambda: orch_a.config, harness_files=hf_a)
    mgr_b = SkillManager(config_getter=lambda: orch_b.config, harness_files=hf_b)
    assert (
        mgr_a.available_skills["shared"].prompt
        is mgr_b.available_skills["shared"].prompt
    )


@pytest.mark.asyncio
async def test_transient_openai_metadata_read_error_is_not_cached(
    tmp_path: Path,
) -> None:
    from vibe.core.skills import parser as skill_parser_mod

    project = tmp_path / "repo"
    skill_md = _write_skill(
        project / ".vibe" / "skills", "meta-flaky", "Meta flaky", "Body"
    )
    meta_path = skill_md.parent / "agents" / "openai.yaml"
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(
        "policy:\n  allow_implicit_invocation: true\n", encoding="utf-8"
    )
    hf = _harness_files(project, trusted=True, tmp_path=tmp_path)
    orch = await build_default_orchestrator(harness_files=hf)

    real_read_safe = skill_parser_mod.read_safe
    fails = 0

    def flaky_read(path: Path, *args: object, **kwargs: object) -> object:
        nonlocal fails
        if path == meta_path and fails == 0:
            fails += 1
            raise PermissionError("temporary lock on openai.yaml")
        return real_read_safe(path, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(skill_parser_mod, "read_safe", side_effect=flaky_read):
        first = SkillManager(config_getter=lambda: orch.config, harness_files=hf)
        assert first.available_skills["meta-flaky"].model_invocable is False

        second = SkillManager(config_getter=lambda: orch.config, harness_files=hf)
        assert second.available_skills["meta-flaky"].model_invocable is True
