"""
@file_name: _result_reaction.py
@date: 2026-12-01
@description: The result reaction — one emoji the agent's Matrix account
puts on the inbound message once a text turn has ended (✅ the person
got a usable answer, ❌ they did not), matching what other agent runtimes
on NarraMessenger show.

A fixed channel flow, not an agent tool: ``MatrixTrigger`` records how the
turn ended in a :class:`TurnReport` and hands it to
:class:`ResultReactions`, which sends the ``m.reaction`` in the background.
The reaction is cosmetic: the worker never waits on it and no failure of it
reaches the run, the reply or the credential.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Optional, Protocol

from loguru import logger
from nio import AsyncClient, RoomSendResponse

from narranexus.platform.schema.parsed_message import ParsedMessage

from ._narramessenger_credential_manager import NarramessengerCredential

class TurnOutcome(Enum):
    """How a text turn ended; the value is the reaction key."""

    SUCCEEDED = "✅"
    FAILED = "❌"

    @classmethod
    def of(cls, *, failed: bool) -> "TurnOutcome":
        return cls.FAILED if failed else cls.SUCCEEDED


@dataclass
class TurnReport:
    """Carries a turn's outcome from the run path that knows it to the
    dispatcher that reacts. ``None`` means "no reaction" (refused turn, or
    the path never got to the end)."""

    outcome: Optional[TurnOutcome] = None


def reaction_content(event_id: str, key: str) -> dict:
    """``m.reaction`` content annotating ``event_id`` with ``key``."""
    return {
        "m.relates_to": {"rel_type": "m.annotation", "event_id": event_id, "key": key}
    }


def reaction_txn_id(event_id: str, key: str) -> str:
    """Transaction id fixed by (event, key): every retry of the same reaction
    — nio's own or a later one — is deduplicated by the homeserver."""
    digest = hashlib.sha256(f"{event_id}\n{key}".encode()).hexdigest()
    return f"nx-reaction-{digest[:32]}"


class CosmeticSender(Protocol):
    """``MatrixTrigger._send_cosmetic``: one bounded request on the live
    client that never raises (cancellation aside)."""

    def __call__(
        self,
        credential: NarramessengerCredential,
        what: str,
        request: Callable[[AsyncClient], Awaitable[Any]],
        *,
        ok: type,
        timeout: float,
    ) -> Awaitable[None]: ...


class ResultReactions:
    """Sends result reactions off the worker and owns the in-flight tasks."""

    def __init__(self, send: CosmeticSender) -> None:
        self._send = send
        self._tasks: set[asyncio.Task] = set()

    def react(
        self,
        credential: NarramessengerCredential,
        message: ParsedMessage,
        outcome: TurnOutcome,
        *,
        timeout: float,
    ) -> None:
        """Schedule the reaction for ``message`` and return at once.

        ``timeout`` bounds the request (the trigger's
        ``REACTION_REQUEST_TIMEOUT_SECONDS``, read per turn like the typing
        knobs).

        Called from the turn's ``finally``: raising here would replace the
        turn's result (or its exception), so nothing gets out.
        """
        try:
            self._schedule(credential, message, outcome, timeout)
        except Exception as e:  # noqa: BLE001 — cosmetic, never abort
            logger.debug(
                f"[matrix:{credential.agent_id}] result reaction not "
                f"scheduled (non-fatal): {type(e).__name__}: {e}"
            )

    def _schedule(
        self,
        credential: NarramessengerCredential,
        message: ParsedMessage,
        outcome: TurnOutcome,
        timeout: float,
    ) -> None:
        event_id, room_id = message.message_id, message.chat_id
        if not event_id or not room_id:
            logger.debug(
                f"[matrix:{credential.agent_id}] result reaction skipped: "
                f"no event id / room (room={room_id!r}, event={event_id!r})"
            )
            return
        key = outcome.value
        content = reaction_content(event_id, key)
        txn_id = reaction_txn_id(event_id, key)

        def _request(client: AsyncClient) -> Awaitable[Any]:
            return client.room_send(room_id, "m.reaction", content, tx_id=txn_id)

        task = asyncio.create_task(
            self._send(
                credential,
                f"result reaction {key} (room={room_id}, event={event_id})",
                _request,
                ok=RoomSendResponse,
                timeout=timeout,
            ),
            name=f"matrix-reaction:{credential.agent_id}:{event_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def cancel_all(self) -> list[asyncio.Task]:
        """Cancel every reaction in flight and hand the tasks back, so the
        caller can wait for them before closing the clients."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        return tasks

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        # The sender swallows everything but cancellation; this is the
        # backstop that keeps an unexpected crash from vanishing silently.
        exc = task.exception()
        if exc is not None:
            logger.warning(
                f"result reaction task {task.get_name()} crashed (non-fatal): "
                f"{type(exc).__name__}: {exc}"
            )
