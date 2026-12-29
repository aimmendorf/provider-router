from __future__ import annotations

import http.client
import json
import os
import re
import socket
import time
import urllib.request
from pathlib import Path
from typing import Any
from bifrost_bootstrap import parse_prometheus_metrics

from .timeutil import _safe_float


def load_local_hosts_config(config_path: Path | None) -> dict[str, Any]:
    """Load optional user local-hosts.json config, falling back to generic localhost defaults."""
    default_cfg: dict[str, Any] = {
        "ollama_url": "http://127.0.0.1:11434",
        "local_servers": [
            {
                "id": "local-server",
                "title": "Local OpenAI / Vulkan Server",
                "ports": [5001, 8080],
                "gguf_dir": "",
                "eval_pool": "local-main",
            }
        ],
        "passive_workers": [],
        "herdr_dir": "",
        "disabled_providers": [],
        "archived_freepool": [],
        "llama_swap": None,
        "bifrost": None,
    }
    if not config_path or not config_path.exists():
        return default_cfg
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return default_cfg
        def ids(key):
            values = raw.get(key)
            if not isinstance(values, list):
                return []
            return [v.strip().lower() for v in values if isinstance(v, str) and v.strip()]

        ollama_raw = raw["ollama_url"] if "ollama_url" in raw else default_cfg["ollama_url"]
        return {
            "ollama_url": str(ollama_raw or "").strip().rstrip("/"),
            "local_servers": list(raw.get("local_servers") or []),
            "passive_workers": list(raw.get("passive_workers") or []),
            "herdr_dir": str(raw.get("herdr_dir") or "").strip(),
            "disabled_providers": ids("disabled_providers"),
            "archived_freepool": ids("archived_freepool"),
            "llama_swap": raw.get("llama_swap") if isinstance(raw.get("llama_swap"), dict) else None,
            "bifrost": raw.get("bifrost") if isinstance(raw.get("bifrost"), dict) else None,
        }
    except (OSError, ValueError):
        return default_cfg


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _local_origin(url):
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?", str(url), re.I | re.ASCII)
    if not match or not 0 < int(match[2] or 80) <= 65535:
        return ""
    return str(url).lower().rstrip("/").replace("localhost", "127.0.0.1")


def _local_get(url, headers, timeout):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)


def _swap_snapshot(url, key):
    headers = {"Authorization": "Bearer " + key}
    deadline = time.monotonic() + 0.8
    with _local_get(url + "/running", headers, 0.8) as response:
        running = json.load(response)["running"]
    with _local_get(url + "/api/events", headers, max(.001, deadline - time.monotonic())) as events:
        while time.monotonic() < deadline:
            line = events.readline(65536)
            if not line:
                break
            if line.startswith(b"data:"):
                event = json.loads(line[5:])
                if event.get("type") == "pauseChanged":
                    state = event["data"]
                    if isinstance(state, str):
                        state = json.loads(state)
                    registered = []
                    remaining = deadline - time.monotonic()
                    if not state['paused'] and remaining > 0:
                        try:
                            with _local_get(url + '/v1/models', headers, remaining) as models:
                                registered = [m['id'] for m in json.load(models)['data'] if isinstance(m, dict) and m.get('id')]
                        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                            registered = []
                    return dict(online=True, running=running, paused=state['paused'],
                                paused_models=state.get('models'), registered_models=registered)
    raise TimeoutError("Missing pause snapshot")


def read_llama_swap_status(cfg_entry, live_data=None, *, no_network=False, configured_models=None):
    if cfg_entry is None and live_data is None:
        return None
    cfg = cfg_entry or {}
    live = live_data or {}
    url = _local_origin(cfg.get("url") or live.get("url"))
    result: dict[str, Any] = dict(id="local-llama-swap", title=cfg.get("title") or live.get("title") or "llama-swap",
                  url=url, loaded_models=[], registered_models=[], configured_models=configured_models or [], status="offline", detail="offline")
    if live_data is None:
        if no_network:
            return dict(result, status="unchecked", detail="not checked")
        if not url:
            return result
        key = os.environ.get("MAIN_SWAP_KEY")
        if not key:
            return dict(result, status="auth_required", detail="configured (run via usage_dashboard.ps1 or set MAIN_SWAP_KEY)")
        try:
            live = _swap_snapshot(url, key)
        except Exception:
            return result  # Never forward server messages or request details.
    if not live.get("online"):
        return result
    if isinstance(live.get('registered_models'), list):
        result['registered_models'] = [name for name in live['registered_models'] if isinstance(name, str) and name]
    labels = []
    running = live.get("running") or []
    if not isinstance(running, list):
        return result
    for model in running:
        if isinstance(model, str):
            model = {"model": model}
        if not isinstance(model, dict):
            continue
        name = model.get("model") or model.get("id") or model.get("name")
        if not isinstance(name, str):
            continue
        result["loaded_models"].append(name)
        ttl = model.get("ttl") if model.get("ttl") is not None else model.get("ttl_seconds")
        seconds = _safe_float(str(ttl).rstrip("s"))
        labels.append(name + (f" (TTL {seconds:g}s)" if seconds is not None else ""))
    if live.get("paused"):
        paused = live.get("paused_models") or live.get("models") or []
        if isinstance(paused, dict):
            paused = [name for name, locked in paused.items() if locked]
        names = ", ".join(labels or ([name for name in paused if isinstance(name, str)] if isinstance(paused, list) else []))
        return dict(result, status="paused", detail="PAUSED (503 lock active)" + (": " + names if names else ""))
    count = len(result['registered_models'] or result['configured_models'])
    if labels:
        if result['registered_models']:
            return dict(result, status='loaded', detail=f"LOADED: {', '.join(labels)} [{len(labels)}/{count}]")
        if count:
            fraction = f"{len(labels)}/{count}"
            name, _, ttl = labels[0].partition(" (TTL ")
            labels[0] = f"{name} ({fraction}, TTL {ttl}" if ttl else f"{name} ({fraction})"
        return dict(result, status="loaded", detail="LOADED: " + ", ".join(labels))
    return dict(result, status="idle", detail=f"idle (0/{count} loaded)" if count else "idle (0 loaded)")


_GATEWAY_FIELDS = {"success": "success", "provider_rate_limited_429": "provider_429",
                   "policy_rate_limited_429": "policy_429", "other_errors": "other_errors",
                   "input_tokens": "input_tokens", "output_tokens": "output_tokens"}


def _gateway_rollup(metrics):
    totals = dict.fromkeys(_GATEWAY_FIELDS, 0)
    totals.update(providers_count=len(metrics), keys_up=0)
    providers = []
    for provider, models in sorted(metrics.items()):
        # The parser repeats provider key health on every model and drops sample counts.
        rows = list(models.values())
        keys = max((row.get("keys_up") or 0 for row in rows), default=0)
        totals["keys_up"] += keys
        latency = [row["avg_upstream_latency_ms"] for row in rows if row.get("avg_upstream_latency_ms") is not None]
        item: dict[str, Any] = dict(provider=provider, models=sorted(filter(None, models)), keys_up=keys,
                    avg_upstream_latency_ms=sum(latency) / len(latency) if latency else None)
        for field, alias in _GATEWAY_FIELDS.items():
            item[alias] = sum(int(row.get(field, 0)) for row in rows)
            totals[field] += item[alias]
        providers.append(item)
    return totals, providers


def read_bifrost_gateway(cfg_entry, live_data=None, *, no_network=False):
    if cfg_entry is None and live_data is None:
        return None
    cfg = cfg_entry or {}
    wrapped = isinstance((live_data or {}).get("online"), bool)
    meta = (live_data or {}) if wrapped else {}
    url = _local_origin(cfg.get("url") or meta.get("url"))
    result = dict(id="bifrost", title=cfg.get("title") or meta.get("title") or "Bifrost Gateway",
                  url=url, status="offline", detail="offline", totals=_gateway_rollup({})[0], providers=[])
    try:
        if live_data is None:
            if no_network:
                return dict(result, status="unchecked", detail="not checked")
            if not url:
                return result
            token = os.environ.get("BIFROST_SETUP_TOKEN")
            if not token:
                return dict(result, status="auth_required", detail="configured (run via usage_dashboard.ps1 or set BIFROST_SETUP_TOKEN)")
            with _local_get(url + "/metrics", {"X-Bifrost-Setup-Token": token}, 1.0) as response:
                metrics = parse_prometheus_metrics(response.read().decode("utf-8"))
        elif wrapped:
            if not meta["online"]:
                if meta.get('error') == 'auth_required':
                    return dict(result, status='auth_required', detail='dashboard login required')
                return result
            metrics = meta["metrics"]
        else:
            metrics = live_data
        totals, providers = _gateway_rollup(metrics)
    except Exception:
        return result
    detail = "online (0 requests)"
    if any(totals[k] for k in ("success", "provider_rate_limited_429", "policy_rate_limited_429", "other_errors")):
        detail = (f"online ({totals['success']} ok, {totals['provider_rate_limited_429']} prov-429, "
                  f"{totals['policy_rate_limited_429']} pol-429, {totals['other_errors']} err, "
                  f"{totals['input_tokens'] + totals['output_tokens']} tok)")
    return dict(result, status="online", totals=totals, providers=providers, detail=detail)


def read_local_endpoints(
    local_hosts_config: Path | None,
    eval_summary: dict[str, Any],
    *, no_network: bool = False, llama_swap_live=None, config=None, configured_models=None,
) -> list[dict[str, Any]]:
    cfg = config or load_local_hosts_config(local_hosts_config)
    local_list: list[dict[str, Any]] = []

    # 1. Ollama passive localhost check
    ollama_url = cfg["ollama_url"]
    ollama_up = False
    ollama_loaded: list[str] = []
    ollama_installed = 0
    if ollama_url:
        if not no_network:
            try:
                with urllib.request.urlopen(f"{ollama_url}/api/ps", timeout=0.6) as r:
                    d = json.loads(r.read().decode("utf-8"))
                    ollama_up = True
                    ollama_loaded = [str(m.get("name") or "") for m in (d.get("models") or [])]
                with urllib.request.urlopen(f"{ollama_url}/api/tags", timeout=0.6) as r:
                    d2 = json.loads(r.read().decode("utf-8"))
                    ollama_installed = len(d2.get("models") or [])
            except Exception:
                pass
        host_label = ollama_url.replace("http://", "").replace("https://", "")
        local_list.append(
            {
                "id": "local-ollama",
                "title": f"Ollama (Local {host_label})",
                "status": "unchecked" if no_network else "listening" if ollama_up else "idle",
                "loaded_models": ollama_loaded,
                "installed_models": ollama_installed,
                "detail": (
                    f"VRAM loaded: {', '.join(ollama_loaded)}"
                    if ollama_loaded
                    else f"service up, 0 loaded in VRAM ({ollama_installed} pulled)"
                    if ollama_up
                    else "not checked" if no_network else "service not listening"
                ),
            }
        )

    # 2. Local OpenAI-compatible / Vulkan / llama-server passive port checks
    for srv in cfg.get("local_servers") or []:
        if not isinstance(srv, dict):
            continue
        ports = [int(p) for p in (srv.get("ports") or [5001, 8080]) if isinstance(p, (int, float, str)) and str(p).isdigit()]
        open_port = None
        for port in ([] if no_network else ports):
            s = socket.socket()
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                open_port = port
                s.close()
                break
            s.close()
        gdir_raw = str(srv.get("gguf_dir") or "").strip()
        gdir = Path(os.path.expandvars(os.path.expanduser(gdir_raw))) if gdir_raw else None
        ggufs = [p.name for p in gdir.glob("*.gguf")] if (gdir and gdir.exists()) else []
        epool = str(srv.get("eval_pool") or "local-main")
        eval_srv = eval_summary["by_pool"].get(epool) or {}
        if no_network:
            det = f"not checked ({len(ggufs)} GGUFs)"
        elif open_port:
            det = f"server listening :{open_port}" + (f" ({len(ggufs)} local GGUFs)" if ggufs else "")
        elif ggufs and gdir:
            det = f"idle ({len(ggufs)} GGUFs in {gdir.name})"
        else:
            port_s = "/".join(f":{p}" for p in ports)
            det = f"idle (ports {port_s})" if port_s else "idle"
        local_list.append(
            {
                "id": str(srv.get("id") or "local-server"),
                "title": str(srv.get("title") or "Local Inference Server"),
                "status": "unchecked" if no_network else "listening" if open_port else "idle",
                "port": open_port,
                "gguf_count": len(ggufs),
                "ggufs": ggufs[:8],
                "evals": eval_srv,
                "detail": det,
            }
        )

    # 3. Optional passive LAN / SSH workers (ledger-only — never SSHed during poll!)
    for wk in cfg.get("passive_workers") or []:
        if not isinstance(wk, dict):
            continue
        epool = str(wk.get("eval_pool") or "local-remote")
        eval_rem = eval_summary["by_pool"].get(epool) or {}
        local_list.append(
            {
                "id": str(wk.get("id") or "local-remote"),
                "title": str(wk.get("title") or "Remote Worker (LAN)"),
                "status": "passive",
                "evals": eval_rem,
                "detail": str(wk.get("detail") or "shared worker (passive; never auto-probed)"),
            }
        )
    swap = read_llama_swap_status(cfg["llama_swap"], llama_swap_live, no_network=no_network,
                                  configured_models=configured_models)
    if swap:
        local_list.append(swap)
    return local_list


def _virtual_limits(virtual_keys):
    keys = {}
    for name, vk in virtual_keys.items():
        if name not in ("local-only", "free-cloud"):
            continue
        limits = keys[name] = {}
        if type(vk.get("request_max_limit")) is int:
            limits["request_max_limit"] = vk["request_max_limit"]
        if re.fullmatch(r"(?:\d+[smhd])+", str(vk.get("request_reset_duration"))):
            limits["request_reset_duration"] = vk["request_reset_duration"]
    return keys


def read_bifrost_spec_summary(spec_path: Path | None) -> dict[str, Any] | None:
    if not spec_path or spec_path.suffix.lower() != ".json":
        return None
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        local, free, ids = [], [], set()
        for name, item in spec["providers"].items():
            if item.get("tier") == "local":
                local.append(name)
            elif item.get("tier") in ("free-cloud", "free"):
                free.append(name)
                source = (item.get("api_key_source") or {}).get("freepool_dpapi")
                for pool_id in (source, item.get("freepool_id")):
                    if isinstance(pool_id, str) and re.fullmatch("[a-z0-9-]+", pool_id):
                        ids.add(pool_id)
        summary = dict(local_providers=local, free_providers=free, freepool_ids=sorted(ids),
                       virtual_keys=_virtual_limits(spec.get("virtual_keys", {})))
        if "routing_aliases" in spec:
            allowed = {p + "/" + m for p in free for m in spec["providers"][p].get("allowed_models", [])}
            aliases = {}
            for name, rule in sorted(spec["routing_aliases"].items(), key=lambda pair: (pair[1]["priority"], pair[0])):
                chain = [rule["primary"], *rule.get("fallbacks", [])]
                if (rule.get("virtual_key") == "free-cloud" and re.fullmatch("free-[a-z0-9-]{0,59}", name)
                        and all(route in allowed for route in chain)):
                    aliases[name] = chain
            summary["free_aliases"] = aliases
        return summary
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def read_llama_swap_models(config_path: Path | None) -> list[str]:
    if not config_path:
        return []
    models = []
    inside = False
    try:
        with config_path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if not line[0].isspace():
                    if inside:
                        break
                    inside = bool(re.fullmatch(r"models:\s*(?:#.*)?", line.rstrip()))
                elif inside and (match := re.match(r"^  ([A-Za-z0-9._-]+):\s*(?:#.*)?$", line)):
                    models.append(match[1])
    except (OSError, UnicodeError):
        return []
    return models
