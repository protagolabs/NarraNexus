"""
@file_name: test_job_run_judgement.py
@author: Bin Liang
@date: 2026-12-02
@description: Whether a job run that reported an error FAILED — judged on the
real path: a RunCollection from the runtime client goes through
``JobTrigger._run_agent`` (the judgement, the room failure notice, the room
fallback post), then ``_finalize_job_execution`` (backoff / pause / counter /
completion in the DB).

``collection.is_error`` alone used to fail every such run: a non-fatal error
after the agent had already delivered sent the job into COOLING, to FAILED
after eight, and posted "Scheduled task failed" over a delivered report.
Delivery is proven on the job's origin — the turn's own room post for a
room job, a reply-tool call otherwise — never by plain text, which reaches
nobody.
"""
from datetime import datetime, timezone as dt_tz

import pytest

from narranexus.platform.agent_runtime.run_collector import RunCollection, RunError
from narranexus.platform.channel.message_source_handler import MessageSourceRegistry
from narranexus.platform.schema.hook_schema import WorkingSource
from narranexus.platform.repository import JobRepository
from narranexus.platform.schema.job_schema import JobStatus
from narranexus_plugins.job_module.job_trigger import JobTrigger

SCHEDULED = '{"cron":"0 8 * * *","timezone":"Asia/Shanghai"}'
ONE_OFF = '{"run_at":"2026-12-01T08:00:00","timezone":"Asia/Shanghai"}'
ROOM = "ch_team_room"
NOTICE = "Scheduled task failed"
REPLY_TOOL = "mcp__job__notify_owner"
RECOVERED = RunError("APIConnectionError", "stream reset", severity="recovered_after_reply")


async def _run(db, monkeypatch, collection, *, job_type="scheduled", room=False):
    """Run the job once through the real trigger; return (result, job row,
    instance status, room messages)."""
    async def _db():
        return db

    monkeypatch.setattr("narranexus.platform.utils.db.db_factory.get_db_client", _db)
    now = datetime(2026, 12, 1, tzinfo=dt_tz.utc).isoformat().replace("+00:00", "Z")
    await db.insert("instance_jobs", {
        "job_id": "job_j", "instance_id": "ins_job_j", "agent_id": "agent_1",
        "user_id": "user_1", "title": "t", "description": "d", "payload": "p",
        "job_type": job_type, "trigger_config": SCHEDULED if job_type == "scheduled" else ONE_OFF,
        "status": "active", "notification_method": "inbox",
        "consecutive_failure_count": 2, "created_at": now, "updated_at": now,
        **({"origin_source": "message_bus", "origin_channel_id": ROOM} if room else {}),
    })
    # The instance whose completion releases downstream dependents.
    await db.insert("module_instances", {
        "instance_id": "ins_job_j", "module_class": "JobModule", "agent_id": "agent_1",
        "user_id": "user_1", "status": "in_progress",
    })
    if room:
        await db.insert("bus_channels", {"channel_id": ROOM, "name": "Desk",
                                         "channel_type": "group", "created_by": "team_t"})

    class _Client:
        async def run_and_collect(self, **_kwargs):
            return collection

    monkeypatch.setattr(
        "narranexus_plugins.job_module.job_trigger.get_agent_runtime_client", lambda: _Client()
    )
    trigger = JobTrigger(database_client=db)
    job = await JobRepository(db).get_job("job_j")
    result = await trigger._run_agent(job, "do the thing")
    await trigger._finalize_job_execution(job, result)
    row = await db.get_one("instance_jobs", {"job_id": "job_j"})
    instance = await db.get_one("module_instances", {"instance_id": "ins_job_j"})
    posts = [m["content"] for m in await db.get("bus_messages", {"channel_id": ROOM})]
    return result, row, instance["status"], posts


@pytest.mark.asyncio
async def test_a_fatal_error_fails_the_run_and_backs_off(db_client, monkeypatch):
    result, row, _, posts = await _run(db_client, monkeypatch, RunCollection(
        tool_calls=[REPLY_TOOL],
        error=RunError("TimeoutError", "provider timed out", severity="fatal"),
    ), room=True)
    assert result["success"] is False
    assert row["status"] == JobStatus.COOLING.value
    assert row["consecutive_failure_count"] == 3
    assert any(NOTICE in p for p in posts)


@pytest.mark.asyncio
async def test_an_adapter_crash_with_nothing_delivered_still_fails(db_client, monkeypatch):
    """An adapter-caught crash carries no ``fatal`` flag and is labelled
    recoverable — severity alone must not turn it into a success."""
    result, row, _, _ = await _run(db_client, monkeypatch, RunCollection(
        error=RunError("RuntimeError", "nexus_power runner failed", severity="recoverable"),
    ))
    assert result["success"] is False
    assert row["status"] == JobStatus.COOLING.value


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type", ["scheduled", "one_off"])
async def test_narration_is_not_delivery(db_client, monkeypatch, job_type):
    """claude_code streams interim narration into output_text and reports an
    inline rate limit without a ``fatal`` flag. Plain text reaches nobody:
    the run failed, and a one-off must not complete and release dependents."""
    result, row, instance, _ = await _run(db_client, monkeypatch, RunCollection(
        output_text="Let me fetch the latest numbers first...",
        tool_calls=["WebFetch"],
        error=RunError("rate_limit", "429 too many requests", severity="recoverable"),
    ), job_type=job_type)
    assert result["success"] is False
    assert row["status"] == JobStatus.COOLING.value
    assert row["consecutive_failure_count"] == 3
    assert instance != "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type", ["scheduled", "one_off"])
async def test_a_reply_tool_call_then_a_non_fatal_error_is_a_successful_run(
    db_client, monkeypatch, job_type
):
    result, row, instance, _ = await _run(db_client, monkeypatch, RunCollection(
        tool_calls=[REPLY_TOOL], error=RECOVERED,
    ), job_type=job_type)
    assert result["success"] is True
    assert row["consecutive_failure_count"] == 0
    # Visible on the row, without counting as a failure.
    assert row["last_error"] == "Recovered after delivery: APIConnectionError: stream reset"
    if job_type == "one_off":
        assert row["status"] == JobStatus.COMPLETED.value
        assert instance == "completed"
    else:
        assert row["status"] == JobStatus.ACTIVE.value


def test_the_reply_tool_is_judged_by_the_job_sources_own_registration():
    """The default handler also knows ``notify_owner``; pin the reply-tool
    cases to builtin.job's ``MessageSourceSpec`` (loaded by the root conftest),
    so dropping or renaming it cannot pass unnoticed."""
    handler = MessageSourceRegistry.get(WorkingSource.JOB.value)
    assert handler.name == "job"
    assert handler.is_user_reply_tool(REPLY_TOOL)


@pytest.mark.asyncio
async def test_a_room_job_that_only_notified_the_owner_still_fails(db_client, monkeypatch):
    """The proof follows the origin: a room job's report belongs in the room.
    A ``notify_owner`` call went to the owner's private chat, so the room
    must still hear that the run failed."""
    result, row, _, posts = await _run(db_client, monkeypatch, RunCollection(
        tool_calls=[REPLY_TOOL], event_id="evt_turn",
        error=RunError("rate_limit", "429 too many requests", severity="recoverable"),
    ), room=True)
    assert result["success"] is False
    assert row["status"] == JobStatus.COOLING.value
    assert row["consecutive_failure_count"] == 3
    assert any(NOTICE in p for p in posts)


@pytest.mark.asyncio
async def test_a_room_job_that_posted_its_report_then_hit_an_error_succeeded(
    db_client, monkeypatch
):
    """Under NexusPower a job's output_text is empty: the report goes to the
    room with message_team, stamped with the turn's event id. That post is the
    delivery — no failure notice, no platform copy on top of it."""
    await db_client.insert("bus_messages", {
        "message_id": "msg_1", "channel_id": ROOM, "from_agent": "agent_1",
        "content": "Today's report", "event_id": "evt_turn",
        "created_at": "2026-12-01T00:00:00Z",
    })
    result, row, _, posts = await _run(db_client, monkeypatch, RunCollection(
        tool_calls=["mcp__message_bus__message_team"], event_id="evt_turn", error=RECOVERED,
    ), room=True)
    assert result["success"] is True
    assert row["consecutive_failure_count"] == 0
    assert posts == ["Today's report"]


@pytest.mark.asyncio
async def test_a_room_job_with_no_post_from_its_turn_still_fails(db_client, monkeypatch):
    """A post from another turn proves nothing about this one."""
    await db_client.insert("bus_messages", {
        "message_id": "msg_0", "channel_id": ROOM, "from_agent": "agent_1",
        "content": "yesterday", "event_id": "evt_old",
        "created_at": "2026-11-30T00:00:00Z",
    })
    result, row, _, posts = await _run(db_client, monkeypatch, RunCollection(
        event_id="evt_turn", error=RECOVERED,
    ), room=True)
    assert result["success"] is False
    assert row["status"] == JobStatus.COOLING.value
    assert any(NOTICE in p for p in posts)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    RunError("auth_expired", "credentials expired", severity="recovered_after_reply"),
    RunError("NoProviderConfiguredError", "no provider configured", severity="recovered_after_reply"),
])
async def test_auth_or_quota_after_a_reply_still_pauses_the_job(db_client, monkeypatch, error):
    """These recur every run until the owner acts, delivered or not."""
    result, row, _, _ = await _run(db_client, monkeypatch, RunCollection(
        tool_calls=[REPLY_TOOL], error=error,
    ))
    assert result["success"] is False
    assert row["status"] == JobStatus.PAUSED_NO_QUOTA.value


@pytest.mark.asyncio
async def test_a_clean_run_is_unchanged(db_client, monkeypatch):
    result, row, _, _ = await _run(db_client, monkeypatch, RunCollection(output_text="done"))
    assert result["success"] is True
    assert row["status"] == JobStatus.ACTIVE.value
    assert row["consecutive_failure_count"] == 0
    assert row["last_error"] is None


@pytest.mark.asyncio
async def test_a_recovered_error_is_cleared_by_the_next_clean_run(db_client, monkeypatch):
    """The recovered note stays visible only until a run succeeds cleanly."""
    _, row, _, _ = await _run(db_client, monkeypatch, RunCollection(
        tool_calls=[REPLY_TOOL], error=RECOVERED,
    ))
    assert row["last_error"] == "Recovered after delivery: APIConnectionError: stream reset"

    class _Clean:
        async def run_and_collect(self, **_kwargs):
            return RunCollection(output_text="done")

    monkeypatch.setattr(
        "narranexus_plugins.job_module.job_trigger.get_agent_runtime_client", lambda: _Clean()
    )
    trigger = JobTrigger(database_client=db_client)
    job = await JobRepository(db_client).get_job("job_j")
    await trigger._finalize_job_execution(job, await trigger._run_agent(job, "do the thing"))
    row = await db_client.get_one("instance_jobs", {"job_id": "job_j"})
    assert row["last_error"] is None
