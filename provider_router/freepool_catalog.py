from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .timeutil import iso_utc, parse_dt, utc_now


# Documented free-tier reference notes & endpoint nature (clearly tagged as doc_limit vs live vs obs)
FREEPOOL_META: dict[str, dict[str, Any]] = {
    "openrouter": {
        "label": "OpenRouter (:free)",
        "url": "https://openrouter.ai/api/v1",
        "meter_kind": "daily_requests_congestion",
        "daily_req_cap": 1000,
        "doc_limit": "$10+ funded account: 1,000 :free req/day (50/day free tier); $0 key cap; shared congestion & quantization",
    },
    "groq": {
        "label": "Groq Free Tier",
        "url": "https://api.groq.com/openai/v1",
        "meter_kind": "per_model_rpd_tpd",
        "daily_req_cap": 1000,
        "doc_limit": "~1k RPD / 30 RPM / 200k-500k TPD per model",
    },
    "google": {
        "label": "Google AI Studio",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "meter_kind": "per_model_rpd",
        "daily_req_cap": 250,
        "doc_limit": "per-model free RPD/RPM (separate from Antigravity)",
    },
    "nvidia": {
        "label": "NVIDIA NIM",
        "url": "https://integrate.api.nvidia.com/v1",
        "meter_kind": "infinite_congestion",
        "daily_req_cap": None,
        "doc_limit": "infinite daily (40 RPM cap; queue/congestion-bound)",
    },
    "modelscope": {
        "label": "ModelScope",
        "url": "https://api-inference.modelscope.cn/v1",
        "meter_kind": "daily_req_gated",
        "daily_req_cap": 2000,
        "doc_limit": "2,000 req/day (region/identity verification gate may apply)",
    },
    "zai": {
        "label": "Z.AI (GLM)",
        "url": "https://api.z.ai/api/paas/v4",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "Free Flash tier: glm-4.7-flash & glm-4.5-flash (1 concurrent req; glm-5.3-flash is paid)",
    },
    "longcat": {
        "label": "LongCat",
        "url": "https://api.longcat.chat/openai/v1",
        "meter_kind": "daily_tokens",
        "daily_req_cap": None,
        "doc_limit": "Daily free token quota (eligible accounts; 00:00 daily reset)",
    },
    "cloudflare": {
        "label": "Cloudflare Workers AI",
        "url": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        "meter_kind": "daily_neurons",
        "daily_req_cap": 10000,
        "doc_limit": "10,000 neurons/day free (account_id required)",
    },
    "kilo": {
        "label": "Kilo Code Gateway",
        "url": "https://api.kilo.ai/api/gateway",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "Keyless free lane (:free IDs + kilo-auto/free; shared pool)",
    },
    "ovh": {
        "label": "OVHcloud AI Endpoints",
        "url": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "EU keyless anonymous free lane (rate-limited; never add billing key)",
    },
    "blockrun": {
        "label": "BlockRun (free)",
        "url": "https://blockrun.ai/api/v1",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "Keyless free models (IP rate-limited; response names actual model)",
    },
    "vlmrun": {
        "label": "VLM Run Gateway",
        "url": "https://gateway.vlm.run/v1/openai",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "Keyless chat lane (qwen/qwen3.5-0.8b; no tool support)",
    },
    "cohere": {
        "label": "Cohere (Trial)",
        "url": "https://api.cohere.com/compatibility/v1",
        "meter_kind": "monthly_calls",
        "daily_req_cap": None,
        "monthly_req_cap": 1000,
        "doc_limit": "Trial key: 1,000 calls/mo, 20 RPM (north-mini-code-1.0 free on all keys)",
    },
    "requesty": {
        "label": "Requesty (free)",
        "url": "https://router.requesty.ai/v1",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "No-card free lane (gemma-4-31b, nemotron-3-ultra/omni/lightning)",
    },
    "aihubmix": {
        "label": "AIHubMix (-free)",
        "url": "https://aihubmix.com/v1",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "No-card free lane (-free IDs only, 10 RPM; public/synthetic only)",
    },
    "freeinference": {
        "label": "FreeInference (Harvard)",
        "url": "https://freeinference.org/v1",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "Harvard SEAS MadSys Lab free API (glm-5.3-flash, deepseek-v4-flash, qwen3.6-35b)",
    },
}


_OPENROUTER_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9~_./:+-]{1,150}\Z")
_CF_ACCOUNT_ID_RE = re.compile(r"^[a-fA-F0-9]{16,64}$")
_REMOVED_PAYG_PROVIDERS = frozenset({"mistral", "ollama", "huggingface", "sambanova", "siliconflow"})


def _has_cloudflare_account_id(fp_dir: Path) -> bool:
    acct_file = fp_dir / "cloudflare-account-id.txt"
    if acct_file.exists():
        try:
            if _CF_ACCOUNT_ID_RE.match(acct_file.read_text(encoding="utf-8-sig").strip()):
                return True
        except OSError:
            pass
    env_val = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    return bool(_CF_ACCOUNT_ID_RE.match(env_val))


def _is_openrouter_rolling_alias(model_id: str) -> bool:
    return model_id.startswith("~") and model_id.endswith("-latest:free")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _read_eval_jsonl_rows(eval_jsonl_file: Path | None) -> list[dict[str, Any]]:
    if not eval_jsonl_file or not eval_jsonl_file.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = eval_jsonl_file.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("outcome") == "skipped":
            continue
        rows.append(obj)
    return rows


def refresh_openrouter_free_catalog(
    fp_dir: Path,
    now: datetime | None = None,
    max_age_hours: float = 6.0,
    fetch_fn: Any = None,
) -> dict[str, Any] | None:
    """Refresh OpenRouter's public zero-key :free model catalog and track daily rotation diffs."""
    now = now or utc_now()
    cat_path = fp_dir / "catalog-openrouter.json"
    existing: dict[str, Any] | None = None
    if cat_path.exists():
        try:
            parsed = json.loads(cat_path.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, ValueError):
            existing = None

    existing_valid = (
        existing is not None
        and existing.get("status") == "public_catalog"
        and isinstance(existing.get("models"), list)
        and len(existing["models"]) > 0
    )

    if existing is not None and existing_valid and max_age_hours > 0:
        cat_dt = parse_dt(existing.get("utc"))
        if cat_dt is not None and (now - cat_dt).total_seconds() < max_age_hours * 3600.0:
            return existing

    t0 = time.perf_counter()
    try:
        if fetch_fn is not None:
            raw = fetch_fn()
        else:
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/models",
                headers={"User-Agent": "Provider-Router-Usage-Meter/1.0"},
                method="GET",
            )
            opener = urllib.request.build_opener(_NoRedirectHandler())
            with opener.open(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
            return existing
    except Exception:
        return existing
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    models_set: set[str] = set()
    free_set: set[str] = set()
    for item in raw["data"]:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "")
        if not _OPENROUTER_MODEL_ID_RE.fullmatch(mid):
            continue
        models_set.add(mid)
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        if (
            (mid.endswith(":free") or mid == "openrouter/free")
            and str(pricing.get("prompt")) == "0"
            and str(pricing.get("completion")) == "0"
        ):
            free_set.add(mid)

    models = sorted(models_set)
    free = sorted(free_set)
    if not models:
        return existing
    updated: dict[str, Any] = {
        "provider": "openrouter",
        "utc": iso_utc(now),
        "status": "public_catalog",
        "elapsed_ms": elapsed_ms,
        "models": models,
        "zero_price_candidates": free,
    }
    if existing is not None and existing_valid:
        prev_free = sorted(set(str(x) for x in (existing.get("zero_price_candidates") or []) if x))
        added = [m for m in free if m not in prev_free]
        removed = [m for m in prev_free if m not in free]
        prev_diff = existing.get("rotation_diff") if isinstance(existing.get("rotation_diff"), dict) else {}
        prev_changed_utc = prev_diff.get("changed_utc")
        updated["prev_zero_price_candidates"] = prev_free
        updated["rotation_diff"] = {
            "added": added,
            "removed": removed,
            "changed_utc": iso_utc(now) if (added or removed) else prev_changed_utc,
        }

    tmp_path = cat_path.with_name(f".{cat_path.name}.{os.getpid()}.tmp")
    try:
        fp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
        os.replace(tmp_path, cat_path)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return existing
    return updated
