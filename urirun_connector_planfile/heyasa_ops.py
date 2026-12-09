# Author: Tom Sapletta · https://tom.sapletta.com
# Part of the ifURI solution.
"""Heyasa diagnostic (read) and grant-gated repair (write) helpers for proc://planfile/*."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

VALIDATOR_AUTHORITY: dict[str, Any] = {
    "independent_review_required": True,
    "merge_authority_granted": False,
    "bypass_forbidden": True,
}

_PRINCIPAL_RE = re.compile(r"^pa:[A-Za-z0-9._:@/-]{3,128}$")
_GRANT_RECEIPT_RE = re.compile(r"^tmrcpt1\.[A-Za-z0-9._-]{8,512}$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(https?://)[^/\s@]+@"), r"\1[REDACTED]@"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})"), "[REDACTED]"),
    (re.compile(r"\b(?:pa_at|lk_svc)_[A-Za-z0-9._-]{6,}"), "[REDACTED]"),
    (re.compile(r"\btmrcpt1\.[A-Za-z0-9._-]{8,}"), "[REDACTED]"),
)

_CONFIG_OVERLAY_FILES: tuple[str, ...] = (
    ".planfile/config.yaml",
    "github.planfile.yaml",
    ".planfile/github.planfile.yaml",
    "integrations.oql.planfile.yaml",
    ".planfile/integrations.oql.planfile.yaml",
)

_TERMINAL_STATUSES = {"done", "canceled", "cancelled", "archived"}


def redact_sensitive_text(value: str | None) -> str:
    """Scrub known credential markers and URL userinfo from diagnostic output."""
    if not value:
        return ""
    cleaned = str(value)
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def validate_write_grant(principal: str, grant_receipt: str) -> tuple[dict[str, Any] | None, str | None]:
    """Fail closed unless both a verified PersonAuth principal and TellMesh receipt are supplied."""
    clean_principal = (principal or "").strip()
    clean_receipt = (grant_receipt or "").strip()
    if not clean_principal or not _PRINCIPAL_RE.match(clean_principal):
        return None, "Verified PersonAuth principal (pa:...) is required for write operations"
    if not clean_receipt or not _GRANT_RECEIPT_RE.match(clean_receipt):
        return None, "Verified TellMesh grant_receipt (tmrcpt1....) is required for write operations"
    digest = hashlib.sha256(clean_receipt.encode("utf-8")).hexdigest()[:16]
    return {
        "principal": clean_principal,
        "grant_verified": True,
        "grant_digest_sha256": digest,
    }, None


def parse_github_repo_from_remote(remote_url: str) -> str:
    """Normalize a GitHub remote URL into owner/repo, stripping credentials and .git."""
    raw = (remote_url or "").strip()
    if not raw:
        return ""
    path = ""
    if raw.startswith("git@"):
        host_and_path = raw.split("@", 1)[1]
        if ":" in host_and_path:
            host, path = host_and_path.split(":", 1)
            if host.lower() != "github.com":
                return ""
    else:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        if host != "github.com":
            return ""
        path = parsed.path or ""
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not _GITHUB_REPO_RE.match(path):
        return ""
    return path


def _run_git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def resolve_origin_github_repo(root: Path) -> str:
    """Return owner/repo from git remote origin if it points to github.com."""
    rc, out = _run_git(root, "remote", "get-url", "origin")
    if rc != 0:
        return ""
    return parse_github_repo_from_remote(out)


def _read_yaml_raw(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _extract_github_section(data: dict[str, Any]) -> dict[str, Any]:
    integrations = data.get("integrations")
    if isinstance(integrations, dict) and isinstance(integrations.get("github"), dict):
        return dict(integrations["github"])
    if isinstance(data.get("github"), dict):
        return dict(data["github"])
    return {}


def read_github_integration_config(root: Path) -> dict[str, Any]:
    """Inspect Planfile GitHub config safely without expanding env secrets."""
    configured_repo = ""
    enqueue_on_done = False
    config_source = ""
    for rel in _CONFIG_OVERLAY_FILES:
        data = _read_yaml_raw(root / rel)
        gh = _extract_github_section(data)
        if not gh:
            continue
        repo_val = str(gh.get("repo") or "").strip()
        if repo_val:
            configured_repo = repo_val
            config_source = rel
        sync_cfg = gh.get("sync")
        if isinstance(sync_cfg, dict) and "enqueue_on_done" in sync_cfg:
            enqueue_on_done = bool(sync_cfg.get("enqueue_on_done"))
            if not config_source:
                config_source = rel
    return {
        "configured_repo": configured_repo,
        "enqueue_on_done": enqueue_on_done,
        "config_source": config_source,
    }


def read_github_sync_state(root: Path) -> dict[str, Any]:
    """Read allowlisted fields from .planfile/sync/github.state.yaml."""
    state_path = root / ".planfile" / "sync" / "github.state.yaml"
    data = _read_yaml_raw(state_path)
    raw_map = data.get("ticket_map")
    ticket_map: dict[str, str] = {}
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if k is not None and v is not None:
                ticket_map[str(k)] = str(v)
    return {
        "state_present": state_path.is_file(),
        "schema": str(data.get("schema") or ""),
        "repository": str(data.get("repository") or ""),
        "synced_at": str(data.get("synced_at") or ""),
        "inbound_cursor_at": str(data.get("inbound_cursor_at") or ""),
        "ticket_map": ticket_map,
    }


def read_retry_status(root: Path, ticket_id: str = "") -> dict[str, Any]:
    """Read .planfile/sync/github.retry.sqlite3 strictly read-only without creating it."""
    db_path = root / ".planfile" / "sync" / "github.retry.sqlite3"
    empty = {
        "journal_present": False,
        "jobs": [],
        "counts_by_state": {},
        "pending_count": 0,
        "cooldowns": {},
    }
    if not db_path.is_file():
        return empty

    jobs: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    cooldowns: dict[str, float] = {}
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            has_jobs = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retry_jobs'"
            ).fetchone()
            if has_jobs:
                query = (
                    "SELECT repository, ticket_id, payload_digest, revision, state, "
                    "attempts, next_attempt_at, lease_until, last_error FROM retry_jobs"
                )
                params: tuple[Any, ...] = ()
                if ticket_id:
                    query += " WHERE ticket_id = ?"
                    params = (ticket_id,)
                query += " ORDER BY next_attempt_at, repository, ticket_id LIMIT 100"
                for row in conn.execute(query, params):
                    state = str(row["state"] or "unknown")
                    counts[state] = counts.get(state, 0) + 1
                    jobs.append(
                        {
                            "repository": str(row["repository"] or ""),
                            "ticket_id": str(row["ticket_id"] or ""),
                            "payload_digest": str(row["payload_digest"] or ""),
                            "revision": int(row["revision"] or 0),
                            "state": state,
                            "attempts": int(row["attempts"] or 0),
                            "next_attempt_at": float(row["next_attempt_at"] or 0.0),
                            "lease_until": row["lease_until"],
                            "last_error": redact_sensitive_text(row["last_error"]),
                        }
                    )
            has_pauses = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retry_pauses'"
            ).fetchone()
            if has_pauses:
                for row in conn.execute("SELECT repository, next_attempt_at FROM retry_pauses"):
                    cooldowns[str(row[0])] = float(row[1])
        finally:
            conn.close()
    except sqlite3.Error:
        return empty

    return {
        "journal_present": True,
        "jobs": jobs,
        "counts_by_state": counts,
        "pending_count": counts.get("pending", 0) + counts.get("failed", 0),
        "cooldowns": cooldowns,
    }


def check_fleet_inclusion(root: Path, fleet_root: str = "") -> dict[str, Any]:
    """Check fleet directory membership and whether .planfile/sprints files are tracked in Git."""
    raw_fleet = (fleet_root or "").strip() or os.environ.get("PLANFILE_FLEET_ROOT", "").strip()
    if not raw_fleet:
        default_fleet = Path.home() / "github"
        raw_fleet = str(default_fleet) if default_fleet.is_dir() else ""

    planfile_dir_present = (root / ".planfile").is_dir()
    included = False
    resolved_fleet = ""
    if raw_fleet:
        try:
            fleet_path = Path(raw_fleet).expanduser().resolve()
            resolved_fleet = str(fleet_path)
            root_resolved = root.resolve()
            included = planfile_dir_present and (
                root_resolved == fleet_path or fleet_path in root_resolved.parents
            )
        except OSError:
            included = False

    rc, tracked_out = _run_git(root, "ls-files", "--", ".planfile/sprints")
    sprints_tracked = [line for line in tracked_out.splitlines() if line.strip()] if rc == 0 else []
    return {
        "fleet_root": resolved_fleet,
        "included": included,
        "planfile_dir_present": planfile_dir_present,
        "sprints_tracked_in_git": sprints_tracked,
    }


def write_github_overlay(root: Path, github_repo: str, enqueue_on_done: bool) -> str:
    """Atomically update .planfile/integrations.oql.planfile.yaml (mode 0600)."""
    planfile_dir = root / ".planfile"
    planfile_dir.mkdir(parents=True, exist_ok=True)
    overlay_path = planfile_dir / "integrations.oql.planfile.yaml"
    data = _read_yaml_raw(overlay_path)
    integrations = data.get("integrations")
    if not isinstance(integrations, dict):
        integrations = {}
    gh = integrations.get("github")
    if not isinstance(gh, dict):
        gh = {}
    sync_cfg = gh.get("sync")
    if not isinstance(sync_cfg, dict):
        sync_cfg = {}

    sync_cfg["enqueue_on_done"] = bool(enqueue_on_done)
    gh["repo"] = github_repo
    gh["sync"] = sync_cfg
    integrations["github"] = gh
    data["integrations"] = integrations

    rendered = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".integrations.oql.", suffix=".tmp", dir=str(planfile_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, overlay_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return ".planfile/integrations.oql.planfile.yaml"


def run_planfile_cli(args: list[str], *, timeout: int = 30) -> tuple[int, str, bool]:
    """Run bounded planfile CLI subcommands cleanly with redacted output."""
    if os.environ.get("PLANFILE_DISABLE_REMOTE_SYNC") == "1":
        return 0, "skipped_remote_sync=1", True

    planfile_bin = shutil.which("planfile")
    if not planfile_bin:
        candidate = Path(sys.executable).resolve().parent / "planfile"
        if candidate.is_file():
            planfile_bin = str(candidate)
    cmd = [planfile_bin, *args] if planfile_bin else [sys.executable, "-m", "planfile", *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        return proc.returncode, redact_sensitive_text(combined), False
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, redact_sensitive_text(str(exc)), False
