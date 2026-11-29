# Copyright (c) 2026 a-1ro-ava
# SPDX-License-Identifier: MIT
"""Azure Functions app: daily collection at 06:00 JST, topic graph refresh at 07:00 JST, and HTTP triggers."""

from __future__ import annotations

import json
import logging

import azure.functions as func
from azure.identity import DefaultAzureCredential

from collector.pipeline import Collector, CollectorConfig
from topic_refresh import TopicRefreshConfig, TopicRefresher

app = func.FunctionApp()

# Flex Consumption on Linux evaluates CRON in UTC: 21:00 UTC = 06:00 JST (Japan has no DST).
DAILY_SCHEDULE = "0 0 21 * * *"
# One hour after collection so the indexer has ingested the new documents.
TOPIC_REFRESH_SCHEDULE = "0 0 22 * * *"
# A rebuild takes minutes, longer than an HTTP request may stay open, so manual runs go through a queue.
TOPIC_REFRESH_QUEUE = "topicgraph-refresh"


def _collector() -> Collector:
    return Collector(CollectorConfig.from_env(), DefaultAzureCredential())


def _topic_refresher() -> TopicRefresher:
    return TopicRefresher(TopicRefreshConfig.from_env(), DefaultAzureCredential())


@app.timer_trigger(schedule=DAILY_SCHEDULE, arg_name="timer", run_on_startup=False, use_monitor=True)
def daily_collect(timer: func.TimerRequest) -> None:
    if timer.past_due:
        logging.warning("daily_collect is running late (past due).")
    run = _collector().run(trigger="timer")
    logging.info("daily_collect totals: %s", json.dumps(run["totals"]))


@app.route(route="collect", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def collect_now(req: func.HttpRequest) -> func.HttpResponse:
    """Manual (re)run. Body (optional): {"sourceIds": ["rss-..."]}."""
    try:
        body = req.get_json() if req.get_body() else {}
    except ValueError:
        return func.HttpResponse("invalid JSON body", status_code=400)
    source_ids = body.get("sourceIds") if isinstance(body, dict) else None
    run = _collector().run(source_ids=source_ids or None, trigger="http")
    summary = {k: run[k] for k in ("id", "runDate", "totals", "indexer", "sources")}
    return func.HttpResponse(json.dumps(summary, ensure_ascii=False), mimetype="application/json")


@app.timer_trigger(schedule=TOPIC_REFRESH_SCHEDULE, arg_name="timer", run_on_startup=False, use_monitor=True)
def daily_topic_refresh(timer: func.TimerRequest) -> None:
    """Rebuild the topic graph when the content index grew by TOPIC_GRAPH_GROWTH_RATIO since the last build."""
    result = _topic_refresher().run(trigger="timer")
    logging.info("daily_topic_refresh: %s", json.dumps(result, ensure_ascii=False))


@app.route(route="topic-graph/refresh", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
@app.queue_output(arg_name="msg", queue_name=TOPIC_REFRESH_QUEUE, connection="AzureWebJobsStorage")
def request_topic_refresh(req: func.HttpRequest, msg: func.Out[str]) -> func.HttpResponse:
    """Queue a refresh. Body (optional): {"force": true} rebuilds regardless of growth."""
    try:
        body = req.get_json() if req.get_body() else {}
    except ValueError:
        return func.HttpResponse("invalid JSON body", status_code=400)
    force = bool(body.get("force")) if isinstance(body, dict) else False
    msg.set(json.dumps({"force": force}))
    return func.HttpResponse(json.dumps({"queued": True, "force": force}), status_code=202, mimetype="application/json")


@app.route(route="topic-graph/status", methods=["GET"], auth_level=func.AuthLevel.FUNCTION)
def topic_refresh_status(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(_topic_refresher().status(), ensure_ascii=False), mimetype="application/json")


@app.queue_trigger(arg_name="msg", queue_name=TOPIC_REFRESH_QUEUE, connection="AzureWebJobsStorage")
def run_topic_refresh(msg: func.QueueMessage) -> None:
    try:
        body = json.loads(msg.get_body() or b"{}")
    except ValueError:
        body = {}
    force = bool(body.get("force")) if isinstance(body, dict) else False
    result = _topic_refresher().run(force=force, trigger="http")
    logging.info("run_topic_refresh: %s", json.dumps(result, ensure_ascii=False))
