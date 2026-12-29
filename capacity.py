"""Read account meters only. Null = unknown. Percentages are not interchangeable."""

import argparse
import json
import shutil
import subprocess
from datetime import datetime, timezone


def meter(command):
    try:
        data = json.loads(
            subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
                check=True,
            ).stdout
        )
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def snapshot(codex, agy):
    rows = []

    def add(pool, windows, is_codex=False):
        row = {"pool": pool}
        if not isinstance(windows, list):
            windows = []
        for key, label in [("5h", "Session"), ("weekly", "Weekly")]:
            row[key] = row[key + "_reset"] = None
            matches = [
                w
                for w in windows
                if isinstance(w, dict)
                and (w.get("label") == label if is_codex else w.get("window") == key)
            ]
            if len(matches) != 1:
                continue
            item = matches[0]
            value = item.get("used_percent" if is_codex else "remaining_fraction")
            if type(value) not in (int, float) or not 0 <= value <= (
                100 if is_codex else 1
            ):
                continue
            remaining = 100 - value if is_codex else value * 100
            row[key] = min(99.99, round(remaining, 2)) if remaining < 100 else 100
            reset = item.get("resets_at" if is_codex else "reset_time")
            if isinstance(reset, str):
                try:
                    parsed = datetime.fromisoformat(reset)
                    if parsed.tzinfo:
                        row[key + "_reset"] = parsed.astimezone(
                            timezone.utc
                        ).isoformat()
                except ValueError:
                    pass
        rows.append(row)

    add("openai-codex", codex.get("windows") or [], True)
    groups = agy
    for field in ("command", "data", "groups"):
        groups = groups.get(field) if isinstance(groups, dict) else None
    if not isinstance(groups, list):
        groups = []
    for group in groups:
        if (
            isinstance(group, dict)
            and isinstance(group.get("name"), str)
            and group["name"]
        ):
            add("agy:" + group["name"], group.get("buckets") or [])
    return rows


def complete(rows):
    """Full windows may have no running timer. Do not invent one."""
    return (
        len(rows) >= 2
        and len({r["pool"] for r in rows}) == len(rows)
        and all(
            row[key] is not None
            and (row[key] == 100 or row[key + "_reset"] is not None)
            for row in rows
            for key in ("5h", "weekly")
            if not (row["pool"] == "openai-codex" and key == "5h" and row[key] is None)
        )
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--agy", required=True, help="Path to official Antigravity CLI")
    args = cli.parse_args()
    hermes = shutil.which("hermes")
    codex = (
        meter([hermes, "usage", "--provider", "openai-codex", "--json"])
        if hermes
        else {}
    )
    rows = snapshot(codex, meter([args.agy, "usage", "--json"]))
    print(
        json.dumps(
            {
                "observed_utc": datetime.now(timezone.utc).isoformat(),
                "remaining_percent": rows,
            }
        )
    )
    raise SystemExit(0 if complete(rows) else 2)
