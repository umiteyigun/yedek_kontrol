"""Panel snapshot toplama ve hub'a metrik gonderimi."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from pathlib import Path

import httpx

logger = logging.getLogger("yedek-agent.metrics")

METRICS_INTERVAL_SEC = 900  # 15 dk
METRICS_INTERVAL_RUNNING_SEC = 15  # yedek calisirken
UYG_STATUS_SEC = 60

_CONTAINER_PREFIX = re.compile(r"^(trtek-vlan-|radius-)")
_IMAGE_ID = re.compile(r"^[0-9a-f]{12,64}$", re.I)


def _resolve_container_image(name: str, image: str) -> str:
    """docker ps bazen tag yerine kisa image id gosterir — Config.Image ile coz."""
    img = (image or "").strip()
    if not img or ":" in img or "/" in img or not _IMAGE_ID.match(img):
        return img
    try:
        proc = subprocess.run(
            ["docker", "inspect", "--format", "{{.Config.Image}}", name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            resolved = proc.stdout.strip()
            if resolved:
                return resolved
    except Exception:
        pass
    return img


def _service_from_container(name: str) -> str:
    if name.startswith("trtek-vlan-"):
        return name[len("trtek-vlan-") :]
    if name.startswith("radius-"):
        return name[len("radius-") :]
    return name


def _version_from_image(image: str) -> str:
    img = (image or "").strip()
    if not img:
        return "—"
    last = img.split("/")[-1]
    if ":" in last:
        return last.rsplit(":", 1)[-1] or "latest"
    if _IMAGE_ID.match(img):
        return img[:12]
    if last.startswith("ana-proje-") or "/" not in img:
        return "local"
    return "latest"


def collect_radius_container_images() -> list[dict[str, str]]:
    """Host docker.sock uzerinden radius stack container surumleri."""
    try:
        proc = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            return []
        rows: list[dict[str, str]] = []
        for line in proc.stdout.splitlines():
            if not _CONTAINER_PREFIX.match(line):
                continue
            parts = line.split("\t", 2)
            if len(parts) < 2:
                continue
            name, image = parts[0], parts[1]
            image = _resolve_container_image(name, image)
            status_raw = parts[2] if len(parts) > 2 else ""
            rows.append(
                {
                    "service": _service_from_container(name),
                    "container": name,
                    "image": image,
                    "version": _version_from_image(image),
                    "status": "running" if status_raw.startswith("Up") else "stopped",
                }
            )
        rows.sort(key=lambda r: r["service"])
        return rows
    except Exception as exc:
        logger.warning("Radius container listesi alinamadi: %s", exc)
        return []


def configured_products() -> list[str]:
    """Ajan urun listesi. Dosya veya AGENT_PRODUCTS bos ise bildirim oldugu gibi kalir."""
    chunks: list[str] = []
    env = os.getenv("AGENT_PRODUCTS", "")
    if env.strip():
        chunks.append(env)
    path = Path(os.getenv("AGENT_PRODUCTS_FILE", "/yedek/config/products"))
    try:
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    found: list[str] = []
    for chunk in chunks:
        for line in chunk.splitlines():
            line = line.split("#", 1)[0]
            for piece in line.replace(";", ",").split(","):
                token = piece.strip().lower()
                if token and token not in found:
                    found.append(token)
    return found


def apply_agent_products(snapshot: dict) -> dict:
    extra = configured_products()
    if not extra:
        return snapshot
    current: list[str] = []
    raw = snapshot.get("products")
    if isinstance(raw, list):
        for item in raw:
            token = str(item or "").strip().lower()
            if token and token not in current:
                current.append(token)
    single = str(snapshot.get("product") or "").strip().lower()
    if single and single not in current:
        current.append(single)
    for token in extra:
        if token not in current:
            current.append(token)
    return {**snapshot, "products": current}


def enrich_radius_snapshot(snapshot: dict) -> dict:
    if snapshot.get("product") != "radius":
        return snapshot
    images = collect_radius_container_images()
    if not images:
        return snapshot
    snapshot = {**snapshot, "container_images": images}
    radius_status = snapshot.get("radius_status")
    if isinstance(radius_status, dict):
        snapshot["radius_status"] = {**radius_status, "container_images": images}
    return snapshot


async def fetch_panel_snapshot(panel_url: str, *, verify_tls: bool) -> dict:
    base = panel_url.rstrip("/")
    url = f"{base}/api/v1/agent/snapshot"
    async with httpx.AsyncClient(timeout=90.0, verify=verify_tls) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "snapshot basarisiz")
    return data


async def send_metrics_report(ws, settings) -> dict | None:
    try:
        snapshot = await fetch_panel_snapshot(
            settings.panel_local_url,
            verify_tls=settings.verify_tls,
        )
        snapshot = await asyncio.to_thread(enrich_radius_snapshot, snapshot)
        snapshot = apply_agent_products(snapshot)
        if "uyg" in configured_products():
            from agent.uyg_compose import SYNC, uyg_report

            snapshot = {**snapshot, "uyg": uyg_report()}
            asyncio.create_task(SYNC.recheck())
        if ws is not None:
            await ws.send(json.dumps({"type": "metrics_report", "payload": snapshot}))
        if getattr(settings, "host_uplink_url", ""):
            from agent.uplink import post_uplink

            await post_uplink(settings, snapshot)
        logger.info(
            "Metrik gonderildi: instances=%s containers=%s",
            snapshot.get("instance_count"),
            len(snapshot.get("container_images") or []),
        )
        return snapshot
    except Exception as exc:
        logger.warning("Metrik toplanamadi: %s", exc)
        return None


def _backup_is_running(snapshot: dict | None) -> bool:
    if not snapshot:
        return False
    status = snapshot.get("backup_status")
    if isinstance(status, dict) and str(status.get("state") or "") == "running":
        return True
    return False


async def uyg_status_loop(ws) -> None:
    """Calisan repo surumunu hub'a yazar. Yedek metriginden bagimsiz."""
    from agent.uyg_compose import SYNC, uyg_report

    SYNC._loop = asyncio.get_running_loop()
    while True:
        if "uyg" in configured_products():
            try:
                report = await asyncio.to_thread(uyg_report)
                await ws.send(json.dumps({"type": "uyg_status", "payload": report}))
                summary = ",".join(
                    f"{item.get('id')}={item.get('version')}:{item.get('status')}"
                    for item in report.get("repos") or []
                    if isinstance(item, dict)
                )
                logger.info("uyg durum: %s", summary or "-")
            except Exception as exc:
                logger.warning("uyg durum gonderilemedi: %s", exc)
        try:
            await asyncio.wait_for(SYNC.changed.wait(), timeout=UYG_STATUS_SEC)
        except asyncio.TimeoutError:
            pass
        SYNC.changed.clear()


async def metrics_loop(ws, settings, is_enabled) -> None:
    """Onayli agent icin panel snapshot gonder; yedek calisirken daha sik."""
    await asyncio.sleep(5)
    last_snapshot: dict | None = None
    while True:
        if is_enabled():
            last_snapshot = await send_metrics_report(ws, settings)
        delay = METRICS_INTERVAL_RUNNING_SEC if _backup_is_running(last_snapshot) else METRICS_INTERVAL_SEC
        await asyncio.sleep(delay)
