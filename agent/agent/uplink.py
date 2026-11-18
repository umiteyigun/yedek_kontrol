"""Host-agent loopback uplink — hub WS yerine metrik/durum gönderimi."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger("yedek-agent.uplink")


async def post_uplink(settings, snapshot: dict[str, Any] | None) -> bool:
    url = (settings.host_uplink_url or "").strip()
    if not url:
        return False
    snap = snapshot if isinstance(snapshot, dict) else {}
    body: dict[str, Any] = {
        "agent_kind": getattr(settings, "side_agent_kind", None) or "yedek",
        "agent_id": settings.agent_id or settings.hostname,
        "ts": datetime.now(timezone.utc).isoformat(),
        "version": str(snap.get("version") or snap.get("agent_version") or ""),
        "metrics": {
            "cpu": snap.get("cpu"),
            "mem_used": snap.get("mem_used") or snap.get("memory_used"),
            "instance_count": snap.get("instance_count"),
        },
        "backup": snap.get("backup_status")
        if isinstance(snap.get("backup_status"), dict)
        else {"status": snap.get("backup_status")},
        "extra": {
            "container_images": snap.get("container_images"),
            "uyg": snap.get("uyg"),
        },
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json=body)
            if resp.status_code >= 400:
                logger.warning("uplink HTTP %s: %s", resp.status_code, resp.text[:200])
                return False
        return True
    except Exception as exc:
        logger.warning("uplink basarisiz: %s", exc)
        return False
