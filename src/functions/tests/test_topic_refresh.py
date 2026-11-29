# Copyright (c) 2026 a-1ro-ava
# SPDX-License-Identifier: MIT
"""Tests for the automatic topic graph refresh."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from topic_refresh import TopicRefreshConfig, TopicRefresher, should_rebuild, stale_generations
from topic_refresh.refresh import TopicGraphCli, TopicGraphCliError

PREFIX = "topicgraph-personal-agent-"


def make_config(tmp_path: Path, **overrides: Any) -> TopicRefreshConfig:
    values = dict(
        enabled=True, search_endpoint="https://srch.search.windows.net", search_service="srch", tenant_id="t",
        subscription_id="s", resource_group="rg", content_index="content-blob-ks-index",
        indexer_name="content-blob-ks-indexer", knowledge_source="content-topic-ks", knowledge_base="personal-topic-kb",
        dataset="personal-agent", embedding_model_id="text-embedding-3-large",
        model_endpoint="https://acct.openai.azure.com", model_deployment="gpt-5.4-mini", model_name="gpt-5.4-mini",
        growth_ratio=1.5, min_chunks=100, storage_account_url="https://st.blob.core.windows.net",
        state_container="topicgraph", search_api_version="2026-11-01-preview", work_root=tmp_path,
    )
    values.update(overrides)
    return TopicRefreshConfig(**values)


class FakeSearch:
    def __init__(self, count: int, bound: str | None, indexes: list[str]) -> None:
        self.count, self.bound, self.indexes = count, bound, list(indexes)
        self.deleted: list[str] = []

    def knowledge_source_exists(self) -> bool:
        return True

    def indexer_running(self) -> bool:
        return False

    def chunk_count(self) -> int:
        return self.count

    def bound_topic_index(self) -> str | None:
        return self.bound

    def index_names(self) -> list[str]:
        return list(self.indexes)

    def delete_index(self, name: str) -> None:
        self.deleted.append(name)
        self.indexes.remove(name)


class FakeStore:
    def __init__(self, status: dict[str, Any] | None = None) -> None:
        self.saved: list[dict[str, Any]] = []
        self._status = status or {}

    def load(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._status))

    def save(self, status: dict[str, Any]) -> None:
        self._status = json.loads(json.dumps(status))
        self.saved.append(self._status)

    def upload_archive(self, run_id: str, state_dir: Path) -> str:
        return f"runs/{run_id}.zip"


class FakeCli:
    """Plays the topic-graph-build CLI; configure-retrieval rebinds the fake search service."""

    def __init__(self, search: FakeSearch, fail_on: str | None = None) -> None:
        self.search, self.fail_on = search, fail_on
        self.calls: list[tuple[str, ...]] = []

    def run(self, verb: str, *args: str) -> dict[str, Any]:
        self.calls.append((verb, *args))
        if verb == self.fail_on:
            raise TopicGraphCliError(verb, "MODEL_CALL_BUDGET_EXHAUSTED", "cap reached")
        new_index = f"{PREFIX}new"
        if verb == "plan":
            return {"plan_id": "p1", "target_index_prefix": PREFIX}
        if verb == "apply":
            self.search.indexes.append(new_index)
            return {"generation_id": "new"}
        if verb == "plan-retrieval":
            return {"plan_id": "r1", "topic_index": new_index}
        if verb == "configure-retrieval":
            self.search.bound = new_index
        if verb == "verify-retrieval":
            return {"state": "configured"}
        return {}


@pytest.mark.parametrize(
    ("count", "last", "force", "expected"),
    [
        (50, None, True, False),  # below the minimum even when forced
        (149, None, False, True),  # nothing recorded yet
        (200, 149, False, False),  # 200 < 149 x 1.5
        (224, 149, False, True),  # 224 >= 223.5
        (150, 149, True, True),
    ],
)
def test_should_rebuild(count: int, last: int | None, force: bool, expected: bool):
    assert should_rebuild(count, last, ratio=1.5, min_chunks=100, force=force)[0] is expected


def test_stale_generations_keeps_new_and_previous_and_ignores_other_indexes():
    names = ["content-blob-ks-index", f"{PREFIX}old1", f"{PREFIX}old2", f"{PREFIX}prev", f"{PREFIX}new"]
    assert stale_generations(names, PREFIX, keep={f"{PREFIX}new", f"{PREFIX}prev"}) == [f"{PREFIX}old1", f"{PREFIX}old2"]
    assert stale_generations(names, PREFIX, keep={f"{PREFIX}new", None}) == [f"{PREFIX}old1", f"{PREFIX}old2", f"{PREFIX}prev"]


def test_rebuild_runs_cli_sequence_binds_new_generation_and_deletes_older(tmp_path: Path):
    search = FakeSearch(1055, f"{PREFIX}prev", ["content-blob-ks-index", f"{PREFIX}old", f"{PREFIX}prev"])
    store = FakeStore({"lastBuild": {"chunkCount": 149}})
    cli = FakeCli(search)
    refresher = TopicRefresher(make_config(tmp_path), credential=None, search=search, store=store,
                               cli_factory=lambda _: cli)

    result = refresher.run()

    assert [c[0] for c in cli.calls] == [
        "plan", "apply", "verify", "plan-retrieval", "configure-retrieval", "verify-retrieval"]
    assert cli.calls[1] == ("apply", "--plan-id", "p1", "--confirm-writes")
    assert cli.calls[4] == ("configure-retrieval", "--plan-id", "r1", "--confirm-writes")
    assert ("--knowledge-source", "content-topic-ks") == cli.calls[3][5:7]
    assert search.deleted == [f"{PREFIX}old"]
    assert result["result"] == "succeeded"
    final = store.saved[-1]
    assert final["state"] == "succeeded"
    assert final["lastBuild"]["chunkCount"] == 1055
    assert final["lastBuild"]["previousTopicIndex"] == f"{PREFIX}prev"


def test_no_rebuild_without_enough_growth(tmp_path: Path):
    search = FakeSearch(200, f"{PREFIX}prev", [f"{PREFIX}prev"])
    store = FakeStore({"lastBuild": {"chunkCount": 149}})
    cli = FakeCli(search)
    refresher = TopicRefresher(make_config(tmp_path), credential=None, search=search, store=store,
                               cli_factory=lambda _: cli)

    assert refresher.run()["result"] == "skipped"
    assert cli.calls == []
    assert store.saved[-1]["lastCheck"]["chunkCount"] == 200
    assert store.saved[-1]["lastBuild"]["chunkCount"] == 149


def test_failed_build_records_error_and_keeps_old_generations(tmp_path: Path):
    search = FakeSearch(1055, f"{PREFIX}prev", [f"{PREFIX}old", f"{PREFIX}prev"])
    store = FakeStore()
    cli = FakeCli(search, fail_on="apply")
    refresher = TopicRefresher(make_config(tmp_path), credential=None, search=search, store=store,
                               cli_factory=lambda _: cli)

    with pytest.raises(TopicGraphCliError):
        refresher.run()

    assert search.deleted == []
    final = store.saved[-1]
    assert final["state"] == "failed"
    assert final["lastError"]["stage"] == "apply"
    assert final["lastError"]["code"] == "MODEL_CALL_BUDGET_EXHAUSTED"
    assert "lastBuild" not in final


def test_running_refresh_is_not_started_twice(tmp_path: Path):
    from datetime import UTC, datetime

    search = FakeSearch(1055, None, [])
    store = FakeStore({"state": "running", "startedAt": datetime.now(UTC).isoformat()})
    cli = FakeCli(search)
    refresher = TopicRefresher(make_config(tmp_path), credential=None, search=search, store=store,
                               cli_factory=lambda _: cli)

    assert refresher.run(force=True)["result"] == "skipped"
    assert cli.calls == []


def test_cli_parses_blocked_error_from_stderr(tmp_path: Path):
    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        assert cmd[1:3] == ["-m", "topicgraph_build"]
        assert cmd.index("--json") < cmd.index("apply")
        assert kwargs["env"]["TOPICGRAPH_NATIVE_CACHE"].startswith(str(tmp_path))
        err = json.dumps({"status": "blocked", "error_code": "RECONCILE_REQUIRED", "error": "uncertain write"})
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr=f"log line\n{err}\n")

    cli = TopicGraphCli(make_config(tmp_path), tmp_path / "state", runner=runner)
    with pytest.raises(TopicGraphCliError) as info:
        cli.run("apply", "--plan-id", "p1", "--confirm-writes")
    assert info.value.code == "RECONCILE_REQUIRED"
