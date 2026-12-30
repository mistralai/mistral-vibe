from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import math
from uuid import uuid4

from acp import Client, PromptResponse
from acp.schema import (
    AgentMessageChunk,
    AvailableCommand,
    AvailableCommandInput,
    AvailableCommandsUpdate,
    TextContentBlock,
    UnstructuredCommandInput,
    UserMessageChunk,
)

from vibe.acp._schema import ContentBlock
from vibe.acp.commands.registry import AcpCommand, AcpCommandKind
from vibe.acp.content import is_assistant_content
from vibe.acp.exceptions import from_app_server_error
from vibe.acp.session import AcpSession
from vibe.acp.utils import (
    compact_end_update,
    compact_error_update,
    compact_start_update,
    get_proxy_help_text,
)
from vibe.app_server.models import (
    AccountBudgetView,
    AccountBudgetWindowView,
    AccountPlanKind,
    AccountPlanView,
    AccountStatus,
    AccountView,
    turn_retryable,
)
from vibe.app_server.protocol import AppServerResponseError
from vibe.observability.logging import logger
from vibe.utils.data_retention import DATA_RETENTION_MESSAGE

_NOTHING_TO_RETRY_MESSAGE = "No failed or interrupted response to retry."
_USAGE_READ_FAILED_MESSAGE = "Couldn't read your Vibe plan usage. Try again later."
_FULL_ALLOWANCE_PERCENT = 100
# The budget windows /usage shows, by Billing's name; any other window is left out.
_WINDOW_LABELS = {"week": "Week"}


@dataclass(frozen=True)
class RetryTurn:
    turn_id: str
    instructions: str


class AcpCommandController:
    def __init__(
        self,
        client: Callable[[], Client],
        dollar_skills: Callable[[], bool] = lambda: False,
    ) -> None:
        self._client = client
        # T3 Code lists only `$`-prefixed commands as skills and sends `$name`.
        self._dollar_skills = dollar_skills

    async def send_commands(self, session: AcpSession) -> None:
        commands = [
            self._available_command(command)
            for command in session.commands.commands.values()
        ]
        builtin = set(session.commands.commands)
        prefix = "$" if self._dollar_skills() else ""
        commands.extend(
            AvailableCommand(
                name=f"{prefix}{skill.name}",
                description=skill.description,
                input=AvailableCommandInput(
                    root=UnstructuredCommandInput(hint="instructions for the skill")
                ),
            )
            for skill in session.app_server.resources.runtime.skills
            if skill.user_invocable and skill.name not in builtin
        )
        commands.sort(key=lambda command: command.name)
        await self._client().session_update(
            session_id=session.id,
            update=AvailableCommandsUpdate(
                session_update="available_commands_update", available_commands=commands
            ),
        )

    def dollar_skill_to_slash(
        self, session: AcpSession, prompt: list[ContentBlock]
    ) -> list[ContentBlock]:
        if not self._dollar_skills():
            return prompt
        typed = [
            (index, block)
            for index, block in enumerate(prompt)
            if isinstance(block, TextContentBlock)
            and is_assistant_content(block)
            and not (block.field_meta and block.field_meta.get("automatic"))
        ]
        if not typed:
            return prompt
        index, block = typed[0]
        token = next(iter(block.text.split(None, 1)), "")
        if not token.startswith("$") or not self._is_skill(session, token[1:]):
            return prompt
        text = block.text.replace("$", "/", 1)
        return [
            *prompt[:index],
            block.model_copy(update={"text": text}),
            *prompt[index + 1 :],
        ]

    @staticmethod
    def _is_skill(session: AcpSession, name: str) -> bool:
        if session.commands.get(name.lower()) is not None:
            return False
        return any(
            skill.user_invocable and skill.name.casefold() == name.casefold()
            for skill in session.app_server.resources.runtime.skills
        )

    async def execute(
        self, session: AcpSession, text: str, message_id: str, *, echo: bool = True
    ) -> PromptResponse | RetryTurn | None:
        parts = text.strip().split(None, 1)
        if not parts or not parts[0].startswith("/"):
            return None
        name = parts[0][1:].lower()
        command = session.commands.get(name)
        if command is None:
            return None
        arguments = parts[1] if len(parts) > 1 else ""
        if echo:
            await self._user_message(session, text, message_id)
        session.app_server.resources.telemetry.record(
            "vibe.slash_command_used", {"command": name, "command_type": "builtin"}
        )
        # A builtin kind without its own dispatcher here (teleport) still
        # answers explicitly: the command stays discoverable through
        # commands/list, and the caller never gets a recorded-but-handled
        # builtin back as a plain turn.
        response: PromptResponse | RetryTurn | None = None
        match command.kind:
            case AcpCommandKind.HELP:
                response = await self._help(session)
            case AcpCommandKind.COMPACT:
                response = await self._compact(session, arguments)
            case AcpCommandKind.RELOAD:
                response = await self._reload(session)
            case AcpCommandKind.LOG:
                response = await self._log(session)
            case AcpCommandKind.MCP:
                response = await self._mcp(session, arguments)
            case AcpCommandKind.PROXY_SETUP:
                response = await self._proxy_setup(session, arguments)
            case AcpCommandKind.RETRY:
                response = await self._retry(session, arguments)
            case AcpCommandKind.DATA_RETENTION:
                response = await self._reply(session, DATA_RETENTION_MESSAGE)
            case AcpCommandKind.TELEPORT:
                # The dispatcher for teleporting to Vibe Code Web is still
                # in flight; the command answers as unavailable until then.
                response = await self._reply(
                    session, "Teleport is not available in this build yet."
                )
            case AcpCommandKind.USAGE:
                response = await self._usage(session)
        return response

    async def message(
        self,
        session: AcpSession,
        text: str,
        *,
        field_meta: dict[str, object] | None = None,
    ) -> None:
        await self._client().session_update(
            session_id=session.id,
            update=AgentMessageChunk(
                session_update="agent_message_chunk",
                content=TextContentBlock(type="text", text=text),
                message_id=str(uuid4()),
                field_meta=field_meta,
            ),
        )

    @staticmethod
    def _available_command(command: AcpCommand) -> AvailableCommand:
        input_spec = (
            AvailableCommandInput(
                root=UnstructuredCommandInput(hint=command.input_hint)
            )
            if command.input_hint
            else None
        )
        return AvailableCommand(
            name=command.name, description=command.description, input=input_spec
        )

    async def _help(self, session: AcpSession) -> PromptResponse:
        lines = ["### Available Commands", ""]
        for command in sorted(
            session.commands.commands.values(), key=lambda item: item.name
        ):
            hint = f" `<{command.input_hint}>`" if command.input_hint else ""
            lines.append(f"- `/{command.name}`{hint}: {command.description}")
        skills = [
            skill
            for skill in session.app_server.resources.runtime.skills
            if skill.user_invocable and skill.name not in session.commands.commands
        ]
        if skills:
            lines.extend(["", "### Available Skills", ""])
            lines.extend(
                f"- `/{skill.name}`: {skill.description}"
                for skill in sorted(skills, key=lambda item: item.name)
            )
        return await self._reply(session, "\n".join(lines))

    async def _compact(self, session: AcpSession, instructions: str) -> PromptResponse:
        if not session.app_server.history:
            return await self._reply(session, "No conversation history to compact yet.")
        call_id = str(uuid4())
        await self._client().session_update(
            session_id=session.id, update=compact_start_update(call_id)
        )
        try:
            summary = await session.app_server.compact(instructions)
        except AppServerResponseError as exc:
            error = from_app_server_error(exc.error)
            await self._client().session_update(
                session_id=session.id,
                update=compact_error_update(call_id, exc.error.message),
            )
            raise error from exc
        await self._client().session_update(
            session_id=session.id, update=compact_end_update(call_id, summary)
        )
        return PromptResponse(stop_reason="end_turn")

    async def _reload(self, session: AcpSession) -> PromptResponse:
        try:
            await session.app_server.resources.config.reload(reload_runtime=True)
        except Exception as exc:
            return await self._reply(session, f"Failed to reload config: {exc}")
        session.commands.refresh()
        try:
            await self.send_commands(session)
        except Exception as exc:
            return await self._reply(
                session,
                "Configuration reloaded, but failed to advertise updated commands: "
                f"{exc}",
            )
        return await self._reply(
            session, "Configuration reloaded (includes agent instructions and skills)."
        )

    async def _log(self, session: AcpSession) -> PromptResponse:
        log = session.app_server.resources.runtime.session_log
        message = (
            f"## Current Log Directory\n\n`{log.path}`\n\n"
            "You can send this directory to share your interaction."
            if log.enabled and log.path is not None
            else "Session logging is disabled in configuration."
        )
        return await self._reply(session, message)

    async def _mcp(self, session: AcpSession, arguments: str) -> PromptResponse:
        parts = arguments.split(None, 1)
        subcommand = parts[0].lower() if parts else "status"
        alias = parts[1] if len(parts) > 1 else ""
        match subcommand:
            case "status" if alias:
                response = await self._reply(session, "Usage: `/mcp status`")
            case "status":
                response = await self._mcp_status(session)
            case "logout" if alias:
                response = await self._mcp_logout(session, alias)
            case "logout":
                response = await self._reply(session, "Usage: `/mcp logout <alias>`")
            case "login" if alias:
                response = await self._mcp_login(session, alias)
            case "login":
                response = await self._reply(session, "Usage: `/mcp login <alias>`")
            case _:
                response = await self._reply(
                    session,
                    "Usage: `/mcp status`, `/mcp login <alias>`, "
                    "or `/mcp logout <alias>`",
                )
        return response

    async def _mcp_status(self, session: AcpSession) -> PromptResponse:
        try:
            state = await session.app_server.resources.mcp.read()
        except AppServerResponseError as exc:
            return await self._reply(session, exc.error.message)
        if not state.sources:
            return await self._reply(session, "No MCP servers configured.")
        lines = ["### MCP auth status", ""]
        lines.extend(
            f"- `{source.name}`: `{source.status.value}`"
            for source in sorted(state.sources, key=lambda item: item.name)
        )
        return await self._reply(session, "\n".join(lines))

    async def _mcp_login(self, session: AcpSession, alias: str) -> PromptResponse:
        try:
            state = await session.app_server.resources.mcp.read()
            if not any(source.name == alias for source in state.sources):
                return await self._reply(session, f"Unknown MCP server: `{alias}`")
            async for event in session.app_server.resources.mcp.login(alias):
                await self.message(
                    session, f"Authenticate MCP server `{alias}`: {event.url}"
                )
        except AppServerResponseError as exc:
            return await self._reply(session, exc.error.message)
        return await self._reply(session, f"MCP server `{alias}` authenticated.")

    async def _mcp_logout(self, session: AcpSession, alias: str) -> PromptResponse:
        try:
            await session.app_server.resources.mcp.logout(alias)
        except AppServerResponseError as exc:
            return await self._reply(session, exc.error.message)
        return await self._reply(session, f"MCP server `{alias}` logged out.")

    async def _proxy_setup(self, session: AcpSession, arguments: str) -> PromptResponse:
        settings = await session.app_server.resources.config.read_proxy()
        if not arguments:
            return await self._reply(session, get_proxy_help_text(settings))
        parts = arguments.split(None, 1)
        key = parts[0].upper()
        value = parts[1] if len(parts) > 1 else ""
        if key not in settings.values:
            return await self._reply(
                session, f"Error: Unsupported proxy variable: {key}"
            )
        resolved_value = value.strip() or None
        try:
            await session.app_server.resources.config.update_proxy({
                key: resolved_value
            })
        except AppServerResponseError as exc:
            return await self._reply(session, f"Error: {exc.error.message}")
        if resolved_value is None:
            message = (
                f"Removed `{key}` from ~/.vibe/.env\n\n"
                "Please start a new chat for changes to take effect."
            )
        else:
            message = (
                f"Set `{key}={resolved_value}` in ~/.vibe/.env\n\n"
                "Please start a new chat for changes to take effect."
            )
        return await self._reply(session, message)

    async def _retry(
        self, session: AcpSession, instructions: str
    ) -> PromptResponse | RetryTurn:
        turn = session.app_server.state.latest_turn
        if turn is None or not turn_retryable(turn):
            return await self.reply_nothing_to_retry(session)
        return RetryTurn(turn.id, instructions)

    async def reply_nothing_to_retry(self, session: AcpSession) -> PromptResponse:
        return await self._reply(session, _NOTHING_TO_RETRY_MESSAGE)

    async def _usage(self, session: AcpSession) -> PromptResponse:
        try:
            account = await session.app_server.resources.account.read()
        except Exception as exc:
            logger.warning("Account read for /usage failed", exc_info=exc)
            return await self._reply(session, _USAGE_READ_FAILED_MESSAGE)
        return await self._reply(session, _usage_message(account))

    async def _reply(
        self,
        session: AcpSession,
        text: str,
        *,
        field_meta: dict[str, object] | None = None,
    ) -> PromptResponse:
        await self.message(session, text, field_meta=field_meta)
        return PromptResponse(stop_reason="end_turn", field_meta=field_meta)

    async def _user_message(
        self, session: AcpSession, text: str, message_id: str
    ) -> None:
        await self._client().session_update(
            session_id=session.id,
            update=UserMessageChunk(
                session_update="user_message_chunk",
                content=TextContentBlock(type="text", text=text),
                message_id=message_id,
            ),
        )


def _usage_message(account: AccountView) -> str:
    if account.budget is not None:
        return _budget_message(account.budget)
    if account.status in {AccountStatus.MISSING_KEY, AccountStatus.UNAUTHORIZED}:
        return "Sign in to Mistral to see your Vibe plan usage."
    plan = account.plan
    if plan is None:
        return "No Vibe plan usage to show. It needs a Vibe plan and a Mistral model."
    return _plan_without_budget_message(plan, account.status)


def _plan_without_budget_message(plan: AccountPlanView, status: AccountStatus) -> str:
    if plan.kind is AccountPlanKind.API:
        return "Your API key is billed per use, so there is no Vibe plan usage to show."
    if plan.kind is AccountPlanKind.MISTRAL_CODE:
        return "Codestral keys have no Vibe plan usage to show."
    # The app server reports a known plan as unavailable only when the active model is not Mistral.
    if status is AccountStatus.UNAVAILABLE:
        return (
            "Vibe plan usage only counts Mistral models. "
            "Switch to a Mistral model to see it."
        )
    if _is_team_plan(plan):
        return "Couldn't read your Team plan usage. Your admin can see it."
    return "Couldn't read your Vibe plan usage. Try again in a moment."


def _is_team_plan(plan: AccountPlanView) -> bool:
    return any(
        (value or "").strip().upper() == "TEAM" for value in (plan.name, plan.title)
    )


def _budget_message(budget: AccountBudgetView) -> str:
    lines = [_month_line(budget)]
    lines += (
        _window_line(window, _WINDOW_LABELS[window.name], budget.payg_enabled)
        for window in budget.windows
        if window.name in _WINDOW_LABELS
    )
    return "\n".join(lines)


def _month_line(budget: AccountBudgetView) -> str:
    # Rounded down, and spent only at 100% itself: Billing still serves 99.6%.
    used = math.floor(budget.usage_percentage)
    reset = _reset_date(budget.reset_at)
    message = f"Vibe plan: {used}% used" + (f", resets on {reset}." if reset else ".")
    if budget.payg_enabled:
        return f"{message} Pay-as-you-go is on: usage past 100% is billed."
    if budget.usage_percentage >= _FULL_ALLOWANCE_PERCENT:
        return f"{message} Vibe Code is paused until it resets."
    return message


def _reset_date(reset_at: str | None) -> str | None:
    if not reset_at:
        return None
    try:
        reset = datetime.fromisoformat(reset_at)
    except ValueError:
        return None
    return f"{reset.day} {reset:%b %Y}"


def _window_line(
    window: AccountBudgetWindowView, label: str, payg_enabled: bool
) -> str:
    used = math.floor(window.usage_percentage)
    if window.resets_at is None and window.usage_percentage <= 0:
        return f"- {label}: starts with your next request."
    reset = _reset_time(window.resets_at) if window.resets_at else None
    line = f"- {label}: {used}% used" + (f", resets {reset}." if reset else ".")
    if window.usage_percentage >= _FULL_ALLOWANCE_PERCENT and not payg_enabled:
        return f"{line} Vibe Code is paused until it resets."
    return line


def _reset_time(resets_at: str) -> str | None:
    """``Mon 14 Dec 09:00`` in local time: unlike the month, the week resets at a time of day."""
    try:
        reset = datetime.fromisoformat(resets_at)
    except ValueError:
        return None
    reset = (reset if reset.tzinfo else reset.replace(tzinfo=UTC)).astimezone()
    return f"{reset:%a} {reset.day} {reset:%b %H:%M}"
