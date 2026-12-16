"""FastFlowLM (AMD XDNA NPU) upstreams: status, a managed model, and a chat guard.

An upstream is FLM when SYSBRIDGE_LLAMA_SERVERS names it with a ``flm+`` URL,
e.g. ``npu=flm+http://127.0.0.1:52625``. FLM differs from llama-server in ways
that break naive clients, and this module exists to encode them:

* ``GET /v1/models`` lists FLM's whole CATALOGUE, installed or not, and a chat
  that names a model that is not installed wedges the server (inference times
  out forever while /v1/models keeps answering). So the resident model comes
  from ``GET /health`` only, the installed list from ``flm list``, and every
  load is validated against that list.
* FLM serves one model per process and ignores the request body's ``model``
  field, so chat is refused unless ``/health`` reports the model asked for;
  otherwise replies would be silently mislabelled.
* Two FLM server processes on one NPU deadlock it. The managed server is one
  systemd user unit (SYSBRIDGE_FLM_UNIT, default flm-npu.service) that reads
  its model from an env file in the bridge's state directory; any other
  ``flm serve`` process is reported as EXTERNAL and makes the bridge refuse
  loads. The bridge never kills a process it did not start.
* ``/v1/flm/devices`` reports ``accelerator_busy`` and queue depth without
  waking the NPU; that is the "generating" signal. Never health-check with an
  inference: it pins the device awake.
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from .util import RunError, run

UNIT = os.environ.get("SYSBRIDGE_FLM_UNIT", "flm-npu.service")
STATE_DIR = os.environ.get("STATE_DIRECTORY") or os.path.join(os.path.expanduser("~"), ".local", "state", "sysbridge")
ENV_FILE = os.path.join(STATE_DIR, "flm-npu.env")
DEFAULT_CTX = int(os.environ.get("SYSBRIDGE_FLM_CTX", "65536"))
TAG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}:[A-Za-z0-9._-]{1,32}$")
_LIST_RE = re.compile(r"^\s*-\s+(\S+)\s+✅")   # "  - qwen3.5:4b ✅ (requires …)"

_installed_cache: dict = {"ts": 0.0, "tags": None, "error": None}
INSTALLED_TTL_S = 30.0


class FlmError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ parsers (pure)
def parse_flm_list(text: str) -> list[str]:
    """``flm list`` output → installed model tags, in listed order."""
    return [m.group(1) for line in (text or "").splitlines() if (m := _LIST_RE.match(line))]


def parse_systemctl_show(text: str) -> dict:
    kv = dict(line.split("=", 1) for line in (text or "").splitlines() if "=" in line)
    try:
        pid = int(kv.get("MainPID", "0"))
    except ValueError:
        pid = 0
    return {"active": kv.get("ActiveState", "unknown"), "sub": kv.get("SubState", ""), "main_pid": pid,
            "enabled": kv.get("UnitFileState", ""), "loaded": kv.get("LoadState", "") == "loaded"}


def read_env_file(path: str = None) -> dict:
    out: dict = {}
    try:
        with open(path or ENV_FILE, encoding="utf-8") as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and k and not k.startswith("#"):
                    out[k] = v
    except OSError:
        pass
    return out


def classify(serve_procs: list[dict], unit: dict) -> tuple[list[dict], bool]:
    """Split ``flm serve`` processes into external ones and whether the unit's own is running."""
    main = unit.get("main_pid") or 0
    managed = any(p["pid"] == main or p.get("ppid") == main for p in serve_procs) if main else False
    external = [p for p in serve_procs if not main or (p["pid"] != main and p.get("ppid") != main)]
    return external, managed


# ------------------------------------------------------------------ system reads
def installed_models(fresh: bool = False) -> list[str]:
    now = time.monotonic()
    c = _installed_cache
    if fresh or c["tags"] is None or now - c["ts"] > INSTALLED_TTL_S:
        try:
            r = run(["flm", "list"], timeout=20)
            c["tags"] = parse_flm_list(r["stdout"]) if r["exit_code"] == 0 else []
            c["error"] = None if r["exit_code"] == 0 else f"flm list exit {r['exit_code']}"
        except RunError as e:
            c["tags"], c["error"] = [], str(e)
        c["ts"] = now
    return list(c["tags"] or [])


def flm_processes() -> list[dict]:
    """Every process named flm: pid, ppid, argv. /proc is readable for the bridge's own user."""
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/comm", encoding="utf-8") as f:
                if f.read().strip() != "flm":
                    continue
            with open(f"/proc/{d}/cmdline", "rb") as f:
                argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
            with open(f"/proc/{d}/stat", encoding="utf-8") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        out.append({"pid": int(d), "ppid": ppid, "argv": argv})
    return out


def unit_state() -> dict:
    try:
        r = run(["systemctl", "--user", "show", UNIT, "-p", "ActiveState", "-p", "SubState", "-p", "MainPID",
                 "-p", "UnitFileState", "-p", "LoadState"], timeout=5)
    except RunError as e:
        return {"active": "unknown", "main_pid": 0, "enabled": "", "loaded": False, "error": str(e)}
    return parse_systemctl_show(r["stdout"])


# ------------------------------------------------------------------ probe
def fetch(name: str, url: str, get, err) -> dict:
    """One FLM upstream in the llama probe's shape, plus an ``flm`` block. Never raises.

    ``get``/``err`` are llama._get/_err, passed in to keep one HTTP client.
    """
    out: dict = {"name": name, "url": url, "ok": False, "mode": "flm", "health": None, "props": None,
                 "models": [], "error": None}
    unit = unit_state()
    serve = [p for p in flm_processes() if "serve" in p["argv"][1:2]]
    external, managed = classify(serve, unit)
    conf = read_env_file()
    info: dict = {"unit": UNIT, "unit_state": unit.get("active"), "enabled": unit.get("enabled"),
                  "unit_installed": unit.get("loaded", False), "managed": managed,
                  "external": [{"pid": p["pid"], "cmd": " ".join(p["argv"])[:200]} for p in external],
                  "configured_model": conf.get("FLM_MODEL"), "resident": None, "busy": None, "queued": None}
    try:
        h = get(url + "/health")
        out["health"] = h
        out["ok"] = isinstance(h, dict) and h.get("status") == "ok"
        info["resident"] = h.get("model") if isinstance(h, dict) else None
    except Exception as e:  # noqa: BLE001
        out["error"] = err(e)
    if out["ok"]:
        try:
            d = get(url + "/v1/flm/devices")
            srv = (d or {}).get("server") or {}
            info["busy"] = srv.get("accelerator_busy")
            info["queued"] = srv.get("queued_requests")
        except Exception:  # noqa: BLE001 — older FLM builds lack the endpoint; busy stays unknown
            pass
    if external:
        info["state"] = "external"
    elif managed and out["ok"] and info["resident"] == info["configured_model"]:
        info["state"] = "running"
    elif unit.get("active") in ("active", "activating", "reloading"):
        info["state"] = "starting"
    elif unit.get("active") == "failed":
        info["state"] = "failed"
    else:
        info["state"] = "stopped"
    tags = installed_models()
    resident = info["resident"] if out["ok"] else None
    if resident and resident not in tags:
        tags = [resident] + tags
    out["models"] = [{"id": t, "status": {"value": "loaded" if t == resident else "unloaded"}, "installed": True} for t in tags]
    if _installed_cache["error"]:
        info["list_error"] = _installed_cache["error"]
    out["flm"] = info
    return out


def slots(sv: dict) -> dict:
    """llama_slots-shaped entry: one pseudo-slot for the resident model."""
    info = sv.get("flm") or {}
    res = info.get("resident")
    if not sv.get("ok") or not res:
        return {}
    return {res: {"slots": [{"id": 0, "is_processing": bool(info.get("busy")), "n_queued": info.get("queued")}], "error": None}}


# ------------------------------------------------------------------ writes
def write_env(model: str, ctx: int, port: int, path: str = None) -> None:
    path = path or ENV_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(f"# written by sysbridge; the flm-npu unit reads it\nFLM_MODEL={model}\nFLM_CTX={ctx}\nFLM_PORT={port}\n")
    os.replace(tmp, path)


def _systemctl(*args: str, timeout: float = 30) -> dict:
    try:
        r = run(["systemctl", "--user", *args], timeout=timeout)
    except RunError as e:
        raise FlmError(f"systemctl {' '.join(args)}: {e}", 502)
    if r["exit_code"] != 0:
        raise FlmError(f"systemctl {' '.join(args)} failed: {(r['stderr'] or r['stdout']).strip()[:300]}", 502)
    return r


def load_unload(name: str, url: str, action: str, model: str) -> dict:
    unit = unit_state()
    if not unit.get("loaded"):
        raise FlmError(f"{UNIT} is not installed; run ./install.sh to add it", 409)
    serve = [p for p in flm_processes() if "serve" in p["argv"][1:2]]
    external, _ = classify(serve, unit)
    if external:
        pids = ", ".join(str(p["pid"]) for p in external)
        raise FlmError(f"another FLM server is using the NPU (pid {pids}); two would deadlock it. "
                       "Stop it where it was started; the bridge never kills what it did not start.", 409)
    if action == "unload":
        _systemctl("disable", "--now", UNIT)
        return {"ok": True, "server": name, "action": action, "model": model, "upstream_status": None, "error": None}
    if not isinstance(model, str) or not TAG_RE.match(model):
        raise FlmError("model must be an FLM tag like qwen4:35b-a3b")
    if model not in installed_models(fresh=True):
        raise FlmError(f"{model!r} is not installed (flm pull it first); asking FLM for it would wedge the server", 404)
    port = int(re.search(r":(\d+)$", url).group(1)) if re.search(r":(\d+)$", url) else 52625
    write_env(model, DEFAULT_CTX, port)
    _systemctl("enable", UNIT)
    _systemctl("restart", UNIT)
    return {"ok": True, "server": name, "action": action, "model": model, "upstream_status": None, "error": None,
            "pending": True, "note": "the NPU model is loading; the dashboard shows it running once /health reports it"}


def check_chat(name: str, url: str, model: str, get, err) -> None:
    """Refuse a chat unless FLM reports exactly this model resident."""
    try:
        h = get(url + "/health")
    except Exception as e:  # noqa: BLE001
        raise FlmError(f"{name} unreachable: {err(e)}", 502)
    res = h.get("model") if isinstance(h, dict) else None
    if not res:
        raise FlmError(f"{name} has no model loaded; load one from the dashboard", 409)
    if res != model:
        raise FlmError(f"{name} is serving {res!r}, not {model!r} (FLM ignores the model field, so the reply would be mislabelled)", 409)
