"""Provider Router usage, dynamic window coupling, and token-to-quota calibration engine.

Zero third-party dependencies (Python stdlib only). Reads local ledgers read-only,
polls official CLIs (agy, hermes) in parallel, persists poll/calibration history in
a private SQLite DB, and never reads or emits secret credentials.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import http.client
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bifrost_bootstrap import parse_prometheus_metrics

from provider_router.timeutil import (
    DEFAULT_LOCALAPPDATA, DEFAULT_TEAMMATES_DB, resolve_data_dir, DEFAULT_DATA_DIR, DEFAULT_DB_PATH,
    DEFAULT_HISTORY_DB, DEFAULT_FREEPOOL_DIR, DEFAULT_CODEX_DIR, DEFAULT_LOCAL_HOSTS_CONFIG, EQ_W_IN,
    EQ_W_CACHE_READ, EQ_W_CACHE_WRITE, EQ_W_OUT, WEEKS_PER_MONTH, weighted_equiv_tokens, WINDOW_ORDER,
    utc_now, iso_utc, parse_dt, norm_window, model_family, parse_retry_after, _percentile,
    _safe_float, _safe_int,
)
from provider_router.herdr import read_herdr_state, herdr_rollout_dirs
from provider_router.teammates import (
    discover_hermes_dbs, DEFAULT_HERMES_DBS, _RUN_FIELDS, _CHANNELS, _run_rows, _route,
    read_teammates_summary, _summary_contract, read_teammates_db, _timing, _run_summary,
    read_teammates_token_totals, _agy_totals, _paid_teammate_totals, read_hermes_token_totals,
)
from provider_router.db import (
    open_db, seed_from_history_db, seed_from_claude_usage, seed_from_astra_usage,
    seed_from_codex_rollouts, cached_buckets,
)
from provider_router.pollers import (
    resolve_exe, run_cli_json, poll_agy, poll_hermes_provider, read_codex_rollout_latest,
)
from provider_router.observations import record_live_observations, compute_burn_rates
from provider_router.calibration import (
    compute_coupling_stats, apply_dynamic_coupling, _solve_linear, fit_nnls_cost_model,
    compute_token_calibrations, build_subscription_rollups,
)
from provider_router.ledger import read_eval_summary, _scorecard_badges, build_model_performance
from provider_router.freepool_catalog import (
    FREEPOOL_META, _OPENROUTER_MODEL_ID_RE, _CF_ACCOUNT_ID_RE, _REMOVED_PAYG_PROVIDERS,
    _has_cloudflare_account_id, _is_openrouter_rolling_alias, _NoRedirectHandler,
    _read_eval_jsonl_rows, refresh_openrouter_free_catalog,
)
from provider_router.freepool import read_freepool_endpoints
from provider_router.local_stack import (
    load_local_hosts_config, _NoRedirect, _local_origin, _local_get, _swap_snapshot,
    read_llama_swap_status, _GATEWAY_FIELDS, _gateway_rollup, read_bifrost_gateway,
    read_local_endpoints, _virtual_limits, read_bifrost_spec_summary, read_llama_swap_models,
)
from provider_router.snapshot import (
    build_bridge_snapshot, write_latest_snapshot, _publish_snapshot, collect_snapshot, main,
)


if __name__ == "__main__":
    raise SystemExit(main())
