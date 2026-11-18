"""Hub secimini /yedek/uyg/docker-compose.yml dosyasina yazar.

Proje adi uyg. Etiket sabittir. Imaj makinede yoksa cekilmez.
Yedek compose dosyasina dokunulmaz.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

logger = logging.getLogger("yedek-agent.uyg")

COMPOSE_PATH = "/yedek/uyg/docker-compose.yml"
_TEMP_PATH = "/yedek/config/.uyg-compose.yml.tmp"
_DIR = "/yedek/uyg"

_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,240}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_NAME_RE = re.compile(r"^uyg-[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
_IP_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")

_compose_bin: list[str] | None = None


def _uyg_enabled() -> bool:
    from agent.metrics import configured_products

    return "uyg" in configured_products()


def _nsenter_ok() -> bool:
    return os.path.exists("/usr/bin/nsenter") and os.path.exists("/proc/1/ns/mnt")


def _host(argv: list[str], timeout: float = 60) -> dict[str, object]:
    if not _nsenter_ok():
        return {"ok": False, "code": 127, "stdout": "", "stderr": "nsenter yok"}
    cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "--", *argv]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": 124, "stdout": "", "stderr": "timeout"}
    except OSError as exc:
        return {"ok": False, "code": 1, "stdout": "", "stderr": str(exc)[:200]}
    return {
        "ok": proc.returncode == 0,
        "code": int(proc.returncode or 0),
        "stdout": proc.stdout or "",
        "stderr": (proc.stderr or "")[:400],
    }


def pin_image(image: str, version: str) -> str:
    image = (image or "").strip()
    version = (version or "").strip()
    if not _IMAGE_RE.fullmatch(image) or not _TAG_RE.fullmatch(version):
        return ""
    if "/" in image:
        head, last = image.rsplit("/", 1)
        if ":" in last:
            last = last.split(":", 1)[0]
        base = f"{head}/{last}"
    elif ":" in image:
        base = image.split(":", 1)[0]
    else:
        base = image
    pinned = f"{base}:{version}"
    if not _IMAGE_RE.fullmatch(pinned):
        return ""
    return pinned


def _clean_env(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    env: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not _ENV_KEY.fullmatch(name):
            continue
        text = str(value or "").replace("\x00", "").replace("\r", "").replace("\n", "").strip()
        if not text or len(text) > 500:
            continue
        env[name] = text
    return env


def _port_num(value: str) -> str:
    if not _PORT_RE.fullmatch(value or ""):
        return ""
    number = int(value)
    if number < 1 or number > 65535:
        return ""
    return str(number)


def _publish_port(env: dict[str, str]) -> str:
    return _port_num(env.get("port", ""))


def _first_port_list(value: str) -> str:
    for part in (value or "").replace(";", ",").split(","):
        port = _port_num(part.strip())
        if port:
            return port
    return ""


def _port_from_urls(value: str) -> str:
    for match in re.finditer(r":(\d{1,5})\b", value or ""):
        port = _port_num(match.group(1))
        if port:
            return port
    return ""


def _parse_listen_ports(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[3] != "0A" or ":" not in parts[1]:
            continue
        ip_hex, port_hex = parts[1].rsplit(":", 1)
        if ip_hex == "0B00007F":
            continue
        try:
            port = _port_num(str(int(port_hex, 16)))
        except ValueError:
            continue
        if not port or port in seen:
            continue
        seen.add(port)
        found.append(port)
    return found


def _proc_listen_ports(name: str, wait: float = 0) -> list[str]:
    if not _NAME_RE.fullmatch(name):
        return []
    deadline = time.monotonic() + max(wait, 0)
    while True:
        result = _host(["docker", "exec", name, "cat", "/proc/net/tcp", "/proc/net/tcp6"], timeout=15)
        found = _parse_listen_ports(str(result["stdout"])) if result["ok"] else []
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(0.4)


def _image_listen_port(image: str) -> str:
    if not _IMAGE_RE.fullmatch(image):
        return ""
    result = _host(
        ["docker", "image", "inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", image],
        timeout=20,
    )
    if not result["ok"]:
        return ""
    env: dict[str, str] = {}
    for line in str(result["stdout"]).splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key] = value
    for key in ("ASPNETCORE_URLS", "URLS"):
        port = _port_from_urls(env.get(key, ""))
        if port:
            return port
    for key in ("ASPNETCORE_HTTP_PORTS", "HTTP_PORTS"):
        port = _first_port_list(env.get(key, ""))
        if port:
            return port
    return ""


def _choose_target(host: str, listened: list[str], image_port: str) -> str:
    if host and host in listened:
        return host
    if image_port and image_port in listened:
        return image_port
    if len(listened) == 1:
        return listened[0]
    if listened:
        return listened[0]
    if image_port:
        return image_port
    return host


def _targets_for(pinned: list[dict[str, str]], wait: float = 0) -> dict[str, str]:
    targets: dict[str, str] = {}
    for item in pinned:
        host = item["port"]
        if not host:
            continue
        listened = _proc_listen_ports(f"uyg-{item['id']}", wait=wait)
        image_port = _image_listen_port(item["image"])
        targets[item["id"]] = _choose_target(host, listened, image_port)
    return targets


def render_compose(
    repos: list,
    targets: dict[str, str] | None = None,
) -> tuple[str, list[dict[str, str]], list[str], bool]:
    """yaml, pinned services, etiketsiz id'ler, acik bos secim."""
    pinned: list[dict[str, str]] = []
    held: list[str] = []
    seen: set[str] = set()
    for raw in repos:
        if not isinstance(raw, dict):
            continue
        service_id = str(raw.get("id") or "").strip()
        if not _ID_RE.fullmatch(service_id) or service_id in seen:
            continue
        seen.add(service_id)
        image = pin_image(str(raw.get("image") or ""), str(raw.get("version") or ""))
        if not image:
            held.append(service_id)
            continue
        env = _clean_env(raw.get("env"))
        port = _publish_port(env)
        pinned.append({"id": service_id, "image": image, "port": port, "env": env})
    pinned.sort(key=lambda item: item["id"])
    lines = ["name: uyg", "services:"]
    if not pinned:
        lines = ["name: uyg", "services: {}"]
    for item in pinned:
        lines.append(f"  {item['id']}:")
        lines.append(f"    image: {item['image']}")
        lines.append(f"    container_name: uyg-{item['id']}")
        lines.append("    restart: unless-stopped")
        env = dict(item["env"])
        if not any(key.lower() == "tz" for key in env):
            env["TZ"] = "Europe/Istanbul"
        lines.append("    environment:")
        for key in sorted(env):
            lines.append(f"      {key}: {json.dumps(env[key], ensure_ascii=False)}")
        if item["port"]:
            target = _port_num((targets or {}).get(item["id"], "")) or item["port"]
            lines.append("    ports:")
            lines.append(f"      - {json.dumps(item['port'] + ':' + target)}")
    text = "\n".join(lines) + "\n"
    return text, pinned, held, not repos


def _compose() -> list[str] | None:
    global _compose_bin
    if _compose_bin is not None:
        return _compose_bin or None
    if _host(["docker", "compose", "version"], timeout=20)["ok"]:
        _compose_bin = ["docker", "compose"]
    elif _host(["docker-compose", "version"], timeout=20)["ok"]:
        _compose_bin = ["docker-compose"]
    else:
        _compose_bin = []
        logger.warning("uyg docker compose yok")
    return _compose_bin or None


def _read() -> str | None:
    result = _host(["cat", COMPOSE_PATH], timeout=10)
    if not result["ok"]:
        return None
    return str(result["stdout"])


def _write(text: str) -> None:
    path = Path(_TEMP_PATH)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    try:
        made = _host(["mkdir", "-p", _DIR], timeout=15)
        if not made["ok"]:
            raise RuntimeError(str(made["stderr"])[:200] or "dizin yok")
        _host(["chmod", "700", _DIR], timeout=15)
        installed = _host(
            ["install", "-m", "600", "-o", "root", "-g", "root", _TEMP_PATH, COMPOSE_PATH],
            timeout=15,
        )
        if not installed["ok"]:
            raise RuntimeError(str(installed["stderr"])[:200] or "dosya yazilamadi")
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _ipv4(text: str) -> str:
    if not _IP_RE.fullmatch(text):
        return ""
    if any(int(part) > 255 for part in text.split(".")):
        return ""
    return text


def listen_ip() -> str:
    """Varsayilan ag gecidinin bulundugu bloktaki yerel adres."""
    route = _host(["ip", "-4", "route", "show", "default"], timeout=10)
    if not route["ok"]:
        return ""
    gateway = ""
    for line in str(route["stdout"]).splitlines():
        parts = line.split()
        if "via" in parts:
            gateway = parts[parts.index("via") + 1]
            break
    gateway = _ipv4(gateway)
    if not gateway:
        return ""
    got = _host(["ip", "-4", "route", "get", gateway], timeout=10)
    if not got["ok"]:
        return ""
    parts = str(got["stdout"]).split()
    if "src" not in parts:
        return ""
    return _ipv4(parts[parts.index("src") + 1])


def _published_port(ports: str) -> str:
    match = re.search(r":(\d+)->", ports or "")
    if not match:
        return ""
    number = int(match.group(1))
    if number < 1 or number > 65535:
        return ""
    return str(number)


def _version_of(image: str) -> str:
    last = image.rsplit("/", 1)[-1]
    if ":" not in last:
        return ""
    return last.rsplit(":", 1)[-1]


def _container_started_at(names: list[str]) -> dict[str, str]:
    """name -> StartedAt (RFC3339)."""
    clean = [n for n in names if _NAME_RE.fullmatch(n)]
    if not clean:
        return {}
    result = _host(
        [
            "docker",
            "inspect",
            "--format",
            "{{.Name}}\t{{.State.StartedAt}}",
            *clean,
        ],
        timeout=20,
    )
    if not result["ok"]:
        return {}
    out: dict[str, str] = {}
    for line in str(result["stdout"]).splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        name = parts[0].strip().lstrip("/")
        started = parts[1].strip()
        if name and started and started != "0001-01-01T00:00:00Z":
            out[name] = started
    return out


def _containers() -> list[dict[str, str]]:
    result = _host(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            "label=com.docker.compose.project=uyg",
            "--format",
            "{{.Label \"com.docker.compose.service\"}}\t{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}",
        ],
        timeout=20,
    )
    if not result["ok"]:
        return []
    rows: list[dict[str, str]] = []
    for line in str(result["stdout"]).splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        service, name, image, status = (part.strip() for part in parts[:4])
        ports = parts[4].strip() if len(parts) > 4 else ""
        if not _ID_RE.fullmatch(service) or not _NAME_RE.fullmatch(name):
            continue
        rows.append(
            {
                "service": service,
                "name": name,
                "image": image,
                "status": status,
                "ports": ports,
                "version": _version_of(image),
                "up": "1" if status.startswith("Up") else "",
            }
        )
    started = _container_started_at([row["name"] for row in rows])
    for row in rows:
        ts = started.get(row["name"]) or ""
        if ts:
            row["started_at"] = ts
    return rows


def _remove(name: str) -> None:
    if not _NAME_RE.fullmatch(name):
        return
    result = _host(["docker", "rm", "-f", name], timeout=60)
    if result["ok"]:
        logger.info("uyg kaldirildi: %s", name)
    else:
        logger.warning("uyg kaldirilamadi: %s code=%s", name, result["code"])
    poke_status()


def _up(service_ids: list[str], *, orphans: bool) -> None:
    compose = _compose()
    if not compose:
        return
    argv = [*compose, "-p", "uyg", "-f", COMPOSE_PATH, "up", "-d", "--no-deps"]
    if orphans:
        argv.append("--remove-orphans")
    argv.extend(service_ids)
    result = _host(argv, timeout=600)
    if result["ok"]:
        logger.info("uyg compose up services=%s", ",".join(service_ids))
    else:
        detail = ""
        lines = str(result["stderr"]).splitlines()
        if lines:
            detail = lines[-1][:200]
        logger.warning("uyg compose up olmadi code=%s %s", result["code"], detail)
    poke_status()


def _down() -> None:
    compose = _compose()
    if not compose:
        return
    result = _host(
        [*compose, "-p", "uyg", "-f", COMPOSE_PATH, "down", "--remove-orphans"],
        timeout=120,
    )
    if result["ok"]:
        logger.info("uyg durduruldu")
    else:
        logger.warning("uyg durdurulamadi code=%s", result["code"])
    poke_status()


def apply_repos(repos: list) -> None:
    if not _uyg_enabled():
        return
    if not isinstance(repos, list):
        logger.warning("uyg sync bozuk, dokunulmadi")
        return
    if not _nsenter_ok():
        logger.warning("uyg nsenter yok, dosya yazilmadi")
        return
    _draft, pinned, held, clear = render_compose(repos)
    if repos and not pinned and not held:
        logger.warning("uyg sync bozuk, dokunulmadi")
        return
    if held and not pinned:
        logger.warning("uyg etiket yok, dosya duruyor: %s", ",".join(held))
        return
    targets = _targets_for(pinned)
    text, pinned, held, clear = render_compose(repos, targets)
    current = _read()
    if text != current:
        _write(text)
        logger.info("uyg dosya yazildi services=%s", ",".join(item["id"] for item in pinned) or "-")
    containers = _containers()
    keep = {item["id"] for item in pinned} | set(held)
    for item in containers:
        if item["service"] not in keep:
            _remove(item["name"])
    if clear:
        if containers:
            _down()
        return
    runnable = [item["id"] for item in pinned]
    if not runnable:
        return
    running = {item["service"] for item in containers if item["up"] and item["service"] in keep}
    extras = [item for item in containers if item["service"] not in keep]
    if text != current or set(runnable) != running or extras:
        _up(runnable, orphans=not held)
    targets_live = _targets_for(pinned, wait=8)
    if targets_live == targets:
        return
    corrected, pinned, held, clear = render_compose(repos, targets_live)
    if corrected == text:
        return
    _write(corrected)
    logger.info("uyg dosya yazildi services=%s", ",".join(item["id"] for item in pinned) or "-")
    _up(runnable, orphans=not held)


def uyg_report() -> dict[str, list]:
    if not _uyg_enabled():
        return {"repos": []}
    try:
        ip = listen_ip()
        rows = []
        for item in _containers():
            running = bool(item["up"])
            port = _published_port(item.get("ports", "")) if running else ""
            row = {
                "id": item["service"],
                "version": item["version"],
                "status": "running" if running else "stopped",
                "endpoint": f"{ip}:{port}" if ip and port else "",
            }
            started = str(item.get("started_at") or "").strip()
            if started:
                row["updated_at"] = started
            rows.append(row)
    except Exception:
        logger.warning("uyg durum okunamadi")
        return {"repos": []}
    return {"repos": rows}


class UygSync:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._latest: list | None = None
        self._last: list | None = None
        self._busy = False
        self.changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    async def submit(self, repos: list) -> None:
        async with self._lock:
            self._latest = list(repos)
            self._last = list(repos)
            if self._busy:
                return
            self._busy = True
        await self._drain()

    async def recheck(self) -> None:
        if self._last is None:
            return
        await self.submit(self._last)

    async def _drain(self) -> None:
        while True:
            async with self._lock:
                batch = self._latest
                self._latest = None
                if batch is None:
                    self._busy = False
                    return
            try:
                await asyncio.to_thread(apply_repos, batch)
            except Exception:
                logger.exception("uyg compose uygulanamadi")


def poke_status() -> None:
    loop = SYNC._loop
    if loop is None or loop.is_closed():
        return
    loop.call_soon_threadsafe(SYNC.changed.set)


SYNC = UygSync()
