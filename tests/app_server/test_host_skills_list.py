"""``skills/list`` without a session answers for a session not opened yet.

Desktop's new-session composer offers ``/skill-name`` before any session
exists, so the passive Host has to report what a session at ``cwd`` would list.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from vibe.app_server._connection_protocol import ClientInfo
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import SkillsListParams, SkillsListResponse
from vibe.core.config.harness_files import HarnessFilesManager


def _write_skill(root: Path, name: str, description: str) -> None:
    skill = root / ".vibe" / "skills" / name / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nDo the thing.\n",
        encoding="utf-8",
    )


_CLIENT = ClientInfo(name="test-client", version="0.0.0")


async def _list(handler: HostRequestHandler, params: SkillsListParams) -> list[str]:
    result = await handler.dispatch(
        "skills/list",
        params.model_dump(mode="json", by_alias=True),
        client_info=_CLIENT,
    )
    return [skill.name for skill in cast(SkillsListResponse, result.response).skills]


@pytest.mark.asyncio
async def test_lists_a_trusted_projects_skills_without_a_session(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """Prepare a project skill.

    Do list skills for that project with workspace trust.

    Assert the project skill is offered.
    """
    _write_skill(tmp_path, "code-review", "Review a diff.")
    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user", "project")),
        builtin_plugin_roots=[],
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )

    names = await _list(
        handler, SkillsListParams(cwd=str(tmp_path), trust_workspace=True)
    )

    assert "code-review" in names


@pytest.mark.asyncio
async def test_does_not_list_an_untrusted_projects_skills(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """Prepare a project skill in a folder nobody trusted.

    Do list skills for it without asking for trust.

    Assert the project skill is withheld, as a session there would withhold it.
    """
    _write_skill(tmp_path, "code-review", "Review a diff.")
    harness_files = HarnessFilesManager(sources=("user", "project"))
    handler = HostRequestHandler(
        harness_files,
        builtin_plugin_roots=[],
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )

    names = await _list(handler, SkillsListParams(cwd=str(tmp_path)))

    assert "code-review" not in names


@pytest.mark.asyncio
async def test_trust_for_a_listing_does_not_outlive_it(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """Prepare a project skill and list it with workspace trust.

    Do list again without trust.

    Assert the second listing withholds it: the grant was scoped to one read.
    """
    _write_skill(tmp_path, "code-review", "Review a diff.")
    harness_files = HarnessFilesManager(sources=("user", "project"))
    handler = HostRequestHandler(
        harness_files,
        builtin_plugin_roots=[],
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )

    await _list(handler, SkillsListParams(cwd=str(tmp_path), trust_workspace=True))
    names = await _list(handler, SkillsListParams(cwd=str(tmp_path)))

    assert "code-review" not in names
    assert harness_files.trust_store.is_trusted(tmp_path) is not True


@pytest.mark.asyncio
async def test_a_named_session_is_not_the_hosts_to_answer(
    process_services: ProcessServices,
) -> None:
    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )

    with pytest.raises(RequestFailure):
        await handler.dispatch(
            "skills/list",
            SkillsListParams(session_id="missing").model_dump(
                mode="json", by_alias=True
            ),
        )


@pytest.mark.asyncio
async def test_minimal_harness_prompt_hides_packaged_self_help_skills_without_a_session(
    tmp_path: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    """Prepare user config with `experimental_minimal_harness_prompt = true`
    and a client-supplied built-in plugin alongside the packaged self-help roots.

    Do list skills without an active session.

    Assert packaged Vibe/CLI self-help skills are withheld while the client
    built-in plugin skill stays offered.
    """
    from vibe.app_server._plugins import (
        packaged_builtin_plugin_roots,
        packaged_cli_plugin_root,
    )

    client_root = tmp_path / "client-plugins"
    plugin_dir = client_root / "desktop-feature"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(
        '{"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", '
        '"name": "desktop-feature", "version": "1.0.0", "description": "Desktop feature"}',
        encoding="utf-8",
    )
    skill_dir = plugin_dir / "skills" / "feature-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: feature-skill\ndescription: Client skill.\n---\n\nRun it.\n",
        encoding="utf-8",
    )

    import tomllib

    import tomli_w

    config_file = config_dir / "config.toml"
    cfg = tomllib.loads(config_file.read_text(encoding="utf-8"))
    cfg["experimental_minimal_harness_prompt"] = True
    config_file.write_text(tomli_w.dumps(cfg), encoding="utf-8")

    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        builtin_plugin_roots=[
            *packaged_builtin_plugin_roots(),
            packaged_cli_plugin_root(),
            client_root,
        ],
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )

    names = await _list(handler, SkillsListParams(cwd=str(tmp_path)))

    assert "vibe:vibe" not in names
    assert "desktop-feature:feature-skill" in names
