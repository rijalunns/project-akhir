import asyncio
import json
import os
import socket
import subprocess

ENV_FILE = "/opt/hyperheal/project-akhir/.env"


def _load_env_file() -> None:
    if not os.path.isfile(ENV_FILE):
        return
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                    val = val[1:-1]
                if key:
                    os.environ[key] = val
    except Exception:
        pass


def _get_env(name: str, fallback: str = "") -> str:
    _load_env_file()
    return os.getenv(name, fallback).strip()


def _get_bool(name: str, fallback: bool = False) -> bool:
    val = _get_env(name, "").lower()
    if not val:
        return fallback
    return val in {"1", "true", "yes", "on"}


def _get_int(name: str, fallback: int) -> int:
    val = _get_env(name, "")
    return int(val) if val.isdigit() else fallback


def _parse_target_entry(entry: str, fallback_user: str, fallback_port: int) -> dict:
    entry = entry.strip()
    user = fallback_user
    port = fallback_port

    if "@" in entry:
        user, host_part = entry.split("@", 1)
    else:
        host_part = entry

    if ":" in host_part and not host_part.startswith("["):
        host, port_str = host_part.rsplit(":", 1)
        if port_str.isdigit():
            port = int(port_str)
    else:
        host = host_part

    return {"host": host.strip(), "user": user.strip(), "port": port}


def _load_map(fallback_user: str, fallback_port: int) -> dict:
    raw_map = _get_env("SSH_TARGET_MAP", "")
    if not raw_map:
        return {}
    try:
        raw = json.loads(raw_map)
        return {
            str(k): _parse_target_entry(str(v), fallback_user, fallback_port)
            for k, v in raw.items()
        }
    except Exception:
        return {}


def resolve_targets(vmid: str | None = None, explicit_host: str | None = None) -> list[dict]:
    default_host = _get_env("SSH_TARGET_HOST", "")
    default_user = _get_env("SSH_TARGET_USER", "")
    default_port = _get_int("SSH_TARGET_PORT", 22)
    target_hosts = _get_env("SSH_TARGET_HOSTS", "")
    target_map = _load_map(default_user, default_port)

    candidates: list[dict] = []

    if explicit_host and explicit_host.strip():
        candidates.append(_parse_target_entry(explicit_host, default_user, default_port))

    if vmid and str(vmid).strip() in target_map:
        candidates.append(target_map[str(vmid).strip()])

    if target_hosts:
        for item in target_hosts.split(","):
            if item.strip():
                candidates.append(_parse_target_entry(item, default_user, default_port))

    if not candidates and default_host:
        candidates.append(_parse_target_entry(default_host, default_user, default_port))

    unique: list[dict] = []
    seen = set()
    for t in candidates:
        key = (t["user"], t["host"], t["port"])
        if t["host"] and t["user"] and key not in seen:
            seen.add(key)
            unique.append(t)
    return unique


def is_configured(vmid: str | None = None, explicit_host: str | None = None) -> bool:
    key_path = _get_env("SSH_KEY_PATH", "")
    targets = resolve_targets(vmid=vmid, explicit_host=explicit_host)
    if not targets:
        return False
    for t in targets:
        if _is_local_host(t["host"]) or (key_path and os.path.isfile(key_path)):
            return True
    return False


def _is_local_host(host: str) -> bool:
    h = host.strip().lower()
    if h in {"127.0.0.1", "localhost", "::1"}:
        return True
    try:
        return h == socket.gethostname().lower()
    except Exception:
        return False


def _run_on_single_target(target: dict, script: str) -> dict:
    host = target["host"]
    user = target["user"]
    port = target["port"]
    key_path = _get_env("SSH_KEY_PATH", "")
    timeout_val = _get_int("SSH_TIMEOUT", 60)
    use_sudo = _get_bool("SSH_USE_SUDO", False)

    if _is_local_host(host):
        cmd = ["bash", "-lc", script]
        node_label = f"local:{host}"
        use_stdin = False
    else:
        if not key_path or not os.path.isfile(key_path):
            raise RuntimeError("SSH_KEY_PATH belum diatur atau file key tidak ditemukan.")
        remote_cmd = "sudo -n bash -s" if (use_sudo and user != "root") else "bash -s"
        cmd = [
            "ssh",
            "-i", key_path,
            "-p", str(port),
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10",
            f"{user}@{host}",
            remote_cmd,
        ]
        node_label = f"ssh:{user}@{host}"
        use_stdin = True

    try:
        proc = subprocess.run(
            cmd,
            input=script if use_stdin else None,
            capture_output=True,
            text=True,
            timeout=timeout_val,
        )
        return {
            "node": node_label,
            "exited": True,
            "exitcode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "node": node_label,
            "exited": False,
            "exitcode": None,
            "stdout": exc.stdout or "",
            "stderr": f"Command timed out after {timeout_val}s",
        }
    except Exception as exc:
        raise RuntimeError(f"SSH execution error ke {node_label}: {exc}") from exc


def _run_sync(script: str, vmid: str | None = None, explicit_host: str | None = None) -> dict:
    targets = resolve_targets(vmid=vmid, explicit_host=explicit_host)
    if not targets:
        raise RuntimeError("Target SSH belum diatur di .env.")

    last_err: Exception | None = None
    for target in targets:
        try:
            return _run_on_single_target(target, script)
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(str(last_err) if last_err else "Semua target SSH gagal dihubungi.")


async def execute_script(vmid: str, script: str, explicit_host: str | None = None) -> dict:
    return await asyncio.to_thread(_run_sync, script, vmid, explicit_host)
