# Copyright (c) 2026 a-1ro-ava
# SPDX-License-Identifier: MIT
"""A restricted, unauthenticated Browser Automation connectivity test."""

from __future__ import annotations

import json
import re
from typing import Any

from azure.core.credentials_async import AsyncTokenCredential
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import CallToolResult

PUBLIC_TEST_URL = "https://demo.playwright.dev/todomvc/"
_TOOLBOX_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_AI_SCOPE = "https://ai.azure.com/.default"


class BrowserProbeError(RuntimeError):
    """The public browser connectivity test could not be completed."""


def _check_result(result: CallToolResult) -> None:
    if result.isError:
        raise BrowserProbeError("Browser Automation returned a tool error.")


def _result_text(result: CallToolResult) -> str:
    _check_result(result)
    parts = [content.text for content in result.content if content.type == "text"]
    if not parts:
        raise BrowserProbeError("Browser Automation returned no text.")
    return "\n".join(parts)


def _tool_name(names: list[str], suffix: str) -> str:
    matches = [name for name in names if name == suffix or name.endswith(f"___{suffix}")]
    if len(matches) != 1:
        raise BrowserProbeError(f"Expected exactly one {suffix} tool; found {len(matches)}.")
    return matches[0]


class BrowserProbe:
    """Open one fixed public test page without exposing raw browser tools to the model."""

    def __init__(self, project_endpoint: str, toolbox_name: str, credential: AsyncTokenCredential) -> None:
        if not project_endpoint.startswith("https://") or not _TOOLBOX_NAME.fullmatch(toolbox_name):
            raise ValueError("A valid HTTPS project endpoint and toolbox name are required.")
        self._endpoint = f"{project_endpoint.rstrip('/')}/toolboxes/{toolbox_name}/mcp?api-version=v1"
        self._credential = credential

    async def run(self) -> dict[str, Any]:
        token = await self._credential.get_token(_AI_SCOPE)
        async with streamablehttp_client(
            self._endpoint, headers={"Authorization": f"Bearer {token.token}"}, timeout=120
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = [tool.name for tool in tools.tools]
                create = _tool_name(names, "create_browser_session")
                navigate = _tool_name(names, "browser_navigate")
                snapshot = _tool_name(names, "browser_snapshot")
                close = _tool_name(names, "close_browser_session")
                try:
                    created = json.loads(_result_text(await session.call_tool(create, {})))
                    session_id = created["browserSessionId"]
                except (ValueError, KeyError, TypeError) as exc:
                    raise BrowserProbeError("Browser session response did not contain a session ID.") from exc
                if not isinstance(session_id, str) or not session_id:
                    raise BrowserProbeError("Browser session response contained an invalid session ID.")
                try:
                    _result_text(await session.call_tool(navigate, {"browserSessionId": session_id, "url": PUBLIC_TEST_URL}))
                    text = _result_text(await session.call_tool(snapshot, {"browserSessionId": session_id}))
                    return {"url": PUBLIC_TEST_URL, "snapshot": text}
                finally:
                    _check_result(await session.call_tool(close, {"browserSessionId": session_id}))
