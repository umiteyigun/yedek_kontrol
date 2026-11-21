"""Host-agent loopback uplink — hub WS yerine metrik/durum gönderimi."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger("yedek-agent.uplink")


async def post_uplink(settings, snapshot: dict[str, Any] | None) -> bool:
    """Tam panel snapshot'ını host-agent üzerinden hub'a nested_uplink olarak ilet."""
    url = (settings.host_uplink_url or "").strip()
    if not url:
        return False
    snap = snapshot if isinstance(snapshot, dict) else {}
    body: dict[str, Any] = {
        "agent_kind": getattr(settings, "side_agent_kind", None) or "yedek",
        "agent_id": settings.agent_id or settings.hostname,
        "ts": datetime.now(timezone.utc).isoformat(),
        "version": str(
            snap.get("version")
            or snap.get("agent_version")
            or snap.get("config_version")
            or ""
        ),
        # Hub Yedek Central dashboard: host + instances + backup
        "metrics": {
            "ok": bool(snap.get("ok", True)),
            "host": snap.get("host") if isinstance(snap.get("host"), dict) else {},
            "instances": snap.get("instances")
            if isinstance(snap.get("instances"), list)
            else [],
            "instance_count": snap.get("instance_count"),
            "reported_at": snap.get("reported_at"),
            "products": snap.get("products"),
            "config_version": snap.get("config_version"),
            "cpu": snap.get("cpu"),
            "mem_used": snap.get("mem_used") or snap.get("memory_used"),
        },
        "backup": snap.get("backup_status")
        if isinstance(snap.get("backup_status"), dict)
        else {"status": snap.get("backup_status")},
        "extra": {
            "container_images": snap.get("container_images"),
            "uyg": snap.get("uyg"),
            "release": snap.get("release"),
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
