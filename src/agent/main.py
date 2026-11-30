# Copyright (c) 2026 a-1ro-ava
# SPDX-License-Identifier: MIT
"""Entry point of the personal information-gathering Hosted Agent.

Microsoft Agent Framework agent served over the Foundry Responses protocol. Capabilities are
enabled from environment variables (see agent_core/config.py); missing settings simply disable
the related tools so the agent can be run and verified incrementally.
"""

from __future__ import annotations

import logging
from typing import Any

from agent_framework import Agent
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import ResponsesHostServer
from azure.identity import DefaultAzureCredential
from azure.identity.aio import DefaultAzureCredential as AsyncDefaultAzureCredential
from dotenv import load_dotenv

from agent_core.activity_log import ActivityLoggingMiddleware
from agent_core.browser_probe import BrowserProbe
from agent_core.config import Settings
from agent_core.history import HistoryRepairMiddleware
from agent_core.illustrations import IllustrationDisplayMiddleware, IllustrationGenerator, create_image_client
from agent_core.instructions import INSTRUCTIONS
from agent_core.knowledge import KnowledgeClient
from agent_core.reports import ReportWriter
from agent_core.routing import DecisionRouter, ModelRoutingMiddleware, decision_endpoint
from agent_core.store import Store
from agent_core.tools import Services, build_tools
from agent_core.web_research import WebResearcher

load_dotenv(override=False)
logger = logging.getLogger("personal_agent")


def build_agent(settings: Settings) -> Agent:
    """Wire the chat client, tools and middleware into an Agent."""
    client = FoundryChatClient(
        project_endpoint=settings.project_endpoint,
        model=settings.model,
        credential=DefaultAzureCredential(),
    )
    async_credential = AsyncDefaultAzureCredential()
    researcher = None
    if settings.web_research_enabled:
        researcher = WebResearcher(
            FoundryChatClient(
                project_endpoint=settings.project_endpoint,
                model=settings.web_search_model,
                credential=DefaultAzureCredential(),
            )
        )
    reports = ReportWriter(settings, async_credential) if settings.reports_enabled else None
    illustrator = None
    if settings.illustrations_enabled and reports is not None:
        illustrator = IllustrationGenerator(create_image_client(settings.project_endpoint, async_credential), reports, settings.image_model)
    services = Services(
        settings=settings,
        knowledge=KnowledgeClient(settings, async_credential) if settings.knowledge_enabled else None,
        store=Store(settings, async_credential) if settings.store_enabled else None,
        reports=reports,
        researcher=researcher,
        illustrator=illustrator,
        browser_probe=BrowserProbe(settings.project_endpoint, settings.browser_toolbox_name, async_credential)
        if settings.browser_toolbox_name
        else None,
    )
    tools = build_tools(services)
    if settings.web_search_enabled and researcher is None:
        # Without a dedicated deployment, search runs on the main model (results consume its TPM).
        tools.append(
            client.get_web_search_tool(
                user_location={"type": "approximate", "country": "JP", "city": "Tokyo"},
                search_context_size="low",
            )
        )
    logger.info(
        "capabilities: knowledge=%s topic_graph=%s store=%s reports=%s web_search=%s web_search_model=%s illustrations=%s routing=%s",
        settings.knowledge_enabled,
        settings.topic_graph_enabled,
        settings.store_enabled,
        settings.reports_enabled,
        settings.web_search_enabled,
        settings.web_search_model if researcher else "(main model)",
        settings.image_model if illustrator else "(disabled)",
        f"{settings.router_model} -> light={settings.light_model or '-'} writing={settings.writing_model or '-'} deep={settings.model}"
        if settings.routing_enabled
        else "(disabled)",
    )
    middleware: list[Any] = [HistoryRepairMiddleware(), ActivityLoggingMiddleware(services.store)]
    if settings.routing_enabled:
        router = DecisionRouter(decision_endpoint(settings.project_endpoint), settings.router_model, async_credential)
        middleware.append(
            ModelRoutingMiddleware(
                router,
                {"light": settings.light_model, "writing": settings.writing_model, "deep": settings.model},
                settings.model,
                min_confidence=settings.router_min_confidence,
            )
        )
    if illustrator is not None:
        middleware.append(IllustrationDisplayMiddleware(illustrator))
    return Agent(
        client=client,
        name="personal-agent",
        instructions=INSTRUCTIONS,
        tools=tools,
        middleware=middleware,
        # History is managed by the hosting infrastructure.
        default_options={"store": False},
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("azure").setLevel(logging.WARNING)
    ResponsesHostServer(build_agent(Settings.from_env())).run()


if __name__ == "__main__":
    main()
