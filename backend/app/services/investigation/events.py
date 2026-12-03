"""Investigation SSE progress publisher reusing RedisStreamEventBroker with DB fallback."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import logging
import time
from typing import Any
from uuid import UUID

from app.core.secret_redaction import redact_obj
from app.services.sse_redis_streams import get_sse_broker

logger = logging.getLogger(__name__)


class InvestigationEventPublisher:
    """Publishes investigation lifecycle updates to `inv:{id}` via the shared SSE broker."""

    def __init__(self, broker: Any | None = None) -> None:
        self._broker = broker if broker is not None else get_sse_broker()

    @staticmethod
    def channel_for(investigation_id: UUID | str) -> str:
        return f"inv:{investigation_id}"

    async def publish(
        self,
        *,
        investigation_id: UUID | str,
        user_id: UUID | str | None,
        event_type: str,
        payload: dict[str, Any],
    ) -> str | None:
        try:
            clean_payload = redact_obj(payload)
            safe_user = str(user_id or "system")
            envelope = await self._broker.publish(
                user_id=safe_user,
                channel=self.channel_for(investigation_id),
                event_type=event_type,
                payload=clean_payload,
            )
            return getattr(envelope, "stream_id", None)
        except Exception as exc:  # noqa: BLE001 - DB polling serves fallback
            logger.debug(
                "investigation_event_publish_failed",
                extra={"investigation_id": str(investigation_id), "event_type": event_type, "error": str(exc)},
            )
            return None

    async def status_changed(self, investigation_id: UUID | str, user_id: Any, status: str, **extra: Any) -> None:
        await self.publish(
            investigation_id=investigation_id,
            user_id=user_id,
            event_type="status",
            payload={"investigation_id": str(investigation_id), "status": status, **extra},
        )

    async def stage_started(self, investigation_id: UUID | str, user_id: Any, stage: str, iteration: int = 0) -> None:
        await self.publish(
            investigation_id=investigation_id,
            user_id=user_id,
            event_type="stage",
            payload={"stage": stage, "iteration": iteration, "status": "RUNNING"},
        )

    async def stage_completed(
        self,
        investigation_id: UUID | str,
        user_id: Any,
        stage: str,
        status: str,
        *,
        iteration: int = 0,
        duration_ms: int | None = None,
        reason: str | None = None,
    ) -> None:
        await self.publish(
            investigation_id=investigation_id,
            user_id=user_id,
            event_type="stage",
            payload={
                "stage": stage,
                "iteration": iteration,
                "status": status,
                "duration_ms": duration_ms,
                "reason": reason,
            },
        )

    async def done(self, investigation_id: UUID | str, user_id: Any, status: str, counts: dict[str, int]) -> None:
        await self.publish(
            investigation_id=investigation_id,
            user_id=user_id,
            event_type="done",
            payload={"investigation_id": str(investigation_id), "status": status, "counts": counts},
        )


async def stream_investigation_sse(
    *,
    investigation_id: UUID,
    user_id: UUID | str | None,
    load_state_fn: Any,
    last_event_id: str | None = None,
    broker: Any | None = None,
) -> AsyncIterator[str]:
    """Stream investigation progress with `Last-Event-ID` cursor resume and Postgres DB fallback."""
    active_broker = broker if broker is not None else get_sse_broker()
    channel = InvestigationEventPublisher.channel_for(investigation_id)
    cursor = last_event_id.strip() if last_event_id and last_event_id.strip() else "0-0"
    seen_stage_sigs: set[tuple[str, int, str]] = set()
    last_keepalive = time.monotonic()

    # Poll Redis Stream with Last-Event-ID cursor, falling back cleanly to Postgres stages on outage (T20)
    safe_user = str(user_id or "system")
    while True:
        emitted_any = False
        try:
            events, new_cursor = await active_broker.read_batch(
                user_id=safe_user,
                channel=channel,
                cursor=cursor,
                count=50,
                block_ms=1000,
            )
            if events:
                cursor = new_cursor
                for ev in events:
                    emitted_any = True
                    eid = getattr(ev, "stream_id", f"db-{int(time.time() * 1000)}")
                    etype = getattr(ev, "event_type", "status")
                    data_json = json.dumps(getattr(ev, "payload", {}), default=str)
                    yield f"id: {eid}\nevent: {etype}\ndata: {data_json}\n\n"
                    if etype == "done":
                        return
        except Exception as exc:  # noqa: BLE001
            logger.debug("investigation_sse_broker_fallback", extra={"error": str(exc)})

        state = await load_state_fn(investigation_id)
        if state is None:
            yield f"event: error\ndata: {json.dumps({'message': 'Investigation not found'})}\n\n"
            return

        if not emitted_any:
            for st in state.get("stages", []):
                sig = (str(st["stage"]), int(st.get("iteration", 0)), str(st["status"]))
                if sig not in seen_stage_sigs:
                    seen_stage_sigs.add(sig)
                    syn_id = f"db-{int(time.time() * 1000)}"
                    yield f"id: {syn_id}\nevent: stage\ndata: {json.dumps(st, default=str)}\n\n"
                    emitted_any = True

        inv_status = str(state.get("status") or "")
        if inv_status in ("COMPLETED", "COMPLETED_PARTIAL", "FAILED", "CANCELLED", "DEAD_LETTER"):
            syn_id = f"db-{int(time.time() * 1000)}"
            payload = {"investigation_id": str(investigation_id), "status": inv_status, "counts": state.get("counts", {})}
            yield f"id: {syn_id}\nevent: done\ndata: {json.dumps(payload, default=str)}\n\n"
            return

        if not emitted_any and (time.monotonic() - last_keepalive) >= 15.0:
            last_keepalive = time.monotonic()
            yield ": keep-alive\n\n"

        await asyncio.sleep(0.25 if emitted_any else 3.0)
