# Author: Tom Sapletta · https://tom.sapletta.com
# Part of the ifURI solution.
"""Hermetic tests for Heyasa diagnostic (read) and grant-gated repair (write) proc:// routes."""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
from pathlib import Path

import urirun
import yaml
from urirun import v2

from urirun_connector_planfile import (
    bind_github,
    create_and_verify_ticket,
    sync_retry,
    sync_status,
    urirun_bindings,
)


def _init_git_repo(repo_dir: Path, origin_url: str | None = "git@github.com:heyasa/app-heyasa-com.git") -> None:
    subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@heyasa.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    if origin_url is not None:
        subprocess.run(["git", "-C", str(repo_dir), "remote", "add", "origin", origin_url], check=True)


def test_sync_status_detects_unbound_and_tracked_sprints(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    repo_dir = fleet_dir / "heyasa" / "app-heyasa-com"
    repo_dir.mkdir(parents=True)
    _init_git_repo(repo_dir, "https://user:example@github.com/heyasa/app-heyasa-com.git")

    sprints_dir = repo_dir / ".planfile" / "sprints"
    sprints_dir.mkdir(parents=True)
    sprint_file = sprints_dir / "current.yaml"
    sprint_file.write_text("tickets: []\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-f", str(sprint_file.relative_to(repo_dir))], check=True)

    status = sync_status(path=str(repo_dir), fleet_root=str(fleet_dir))
    assert status["ok"] is True
    assert status["effect"] == "read"
    assert status["origin_repo"] == "heyasa/app-heyasa-com"
    assert status["configured_repo"] == ""
    assert status["local_only"] is True
    assert status["fleet"]["included"] is True
    assert ".planfile/sprints/current.yaml" in status["sprints_tracked_in_git"]
    assert "PLANFILE_GITHUB_REPO_UNBOUND" in status["drift_codes"]
    assert "PLANFILE_SPRINTS_TRACKED_IN_GIT" in status["drift_codes"]
    assert status["validator_authority"] == {
        "independent_review_required": True,
        "merge_authority_granted": False,
        "bypass_forbidden": True,
    }
    # Pure read-only: must never create retry sqlite journal or leak remote userinfo.
    assert not (repo_dir / ".planfile" / "sync" / "github.retry.sqlite3").exists()
    assert "example" not in json.dumps(status)


def test_write_routes_fail_closed_without_grant_or_principal(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    bad_auth = [
        ("", "tmrcpt1.valid_receipt_value"),
        ("invalid-principal", "tmrcpt1.valid_receipt_value"),
        ("pa:user@heyasa.com", ""),
        ("pa:user@heyasa.com", "bad-receipt"),
    ]
    for principal, receipt in bad_auth:
        res_bind = bind_github(
            project=str(tmp_path),
            github_repo="heyasa/app-heyasa-com",
            principal=principal,
            grant_receipt=receipt,
        )
        assert res_bind["ok"] is False

        res_create = create_and_verify_ticket(
            project=str(tmp_path),
            title="Blocked create",
            principal=principal,
            grant_receipt=receipt,
        )
        assert res_create["ok"] is False

        res_retry = sync_retry(
            project=str(tmp_path),
            dry_run=True,
            principal=principal,
            grant_receipt=receipt,
        )
        assert res_retry["ok"] is False

    assert not (tmp_path / ".planfile" / "integrations.oql.planfile.yaml").exists()


def test_bind_github_validates_origin_and_writes_overlay(tmp_path: Path) -> None:
    _init_git_repo(tmp_path, "git@github.com:heyasa/app-heyasa-com.git")
    principal = "pa:operator@heyasa.com"
    receipt = "tmrcpt1.unique_raw_receipt_should_not_echo_9988"

    mismatch = bind_github(
        project=str(tmp_path),
        github_repo="heyasa/other-repo",
        principal=principal,
        grant_receipt=receipt,
    )
    assert mismatch["ok"] is False
    assert not (tmp_path / ".planfile" / "integrations.oql.planfile.yaml").exists()

    bound = bind_github(
        project=str(tmp_path),
        github_repo="heyasa/app-heyasa-com",
        enqueue_on_done=True,
        principal=principal,
        grant_receipt=receipt,
    )
    assert bound["ok"] is True
    assert bound["effect"] == "write"
    assert bound["github_repo"] == "heyasa/app-heyasa-com"
    assert bound["enqueue_on_done"] is True
    assert receipt not in json.dumps(bound)
    assert bound["grant"]["grant_verified"] is True
    assert bound["validator_authority"]["independent_review_required"] is True
    assert bound["validator_authority"]["merge_authority_granted"] is False

    overlay = tmp_path / ".planfile" / "integrations.oql.planfile.yaml"
    assert overlay.is_file()
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600
    parsed = yaml.safe_load(overlay.read_text(encoding="utf-8"))
    assert parsed["integrations"]["github"]["repo"] == "heyasa/app-heyasa-com"
    assert parsed["integrations"]["github"]["sync"]["enqueue_on_done"] is True

    after = sync_status(project=str(tmp_path))
    assert after["configured_repo"] == "heyasa/app-heyasa-com"
    assert after["origin_matches"] is True
    assert after["local_only"] is False
    assert after["enqueue_on_done"] is True
    assert "PLANFILE_GITHUB_REPO_UNBOUND" not in after["drift_codes"]


def test_create_and_verify_deduplicates_and_reads_github_mapping(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PLANFILE_DISABLE_REMOTE_SYNC", "1")
    _init_git_repo(tmp_path, "https://github.com/heyasa/app-heyasa-com.git")
    principal = "pa:operator@heyasa.com"
    receipt = "tmrcpt1.create_verify_receipt_12345"
    assert bind_github(
        project=str(tmp_path),
        github_repo="heyasa/app-heyasa-com",
        principal=principal,
        grant_receipt=receipt,
    )["ok"] is True

    first = create_and_verify_ticket(
        project=str(tmp_path),
        title="Verify SSO callback hardening",
        description="Initial issue body",
        dedupe_key="heyasa/app-heyasa-com:sso-hardening",
        principal=principal,
        grant_receipt=receipt,
    )
    assert first["ok"] is True
    assert first["deduplicated"] is False
    assert first["verified"] is False
    tid = first["ticket"]["id"]

    second = create_and_verify_ticket(
        project=str(tmp_path),
        title="Different title same dedupe key",
        dedupe_key="heyasa/app-heyasa-com:sso-hardening",
        principal=principal,
        grant_receipt=receipt,
    )
    assert second["ok"] is True
    assert second["deduplicated"] is True
    assert second["ticket"]["id"] == tid

    sync_dir = tmp_path / ".planfile" / "sync"
    sync_dir.mkdir(parents=True, exist_ok=True)
    (sync_dir / "github.state.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": "planfile.sync-state/v2",
                "repository": "heyasa/app-heyasa-com",
                "ticket_map": {tid: "42"},
            }
        ),
        encoding="utf-8",
    )

    third = create_and_verify_ticket(
        project=str(tmp_path),
        title="Verify SSO callback hardening",
        dedupe_key="heyasa/app-heyasa-com:sso-hardening",
        principal=principal,
        grant_receipt=receipt,
    )
    assert third["ok"] is True
    assert third["deduplicated"] is True
    assert third["verified"] is True
    assert third["github_issue_id"] == "42"
    assert third["github_issue_url"] == "https://github.com/heyasa/app-heyasa-com/issues/42"


def test_sync_retry_clamps_max_tickets_and_redacts_sensitive_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PLANFILE_DISABLE_REMOTE_SYNC", "1")
    _init_git_repo(tmp_path, "https://github.com/heyasa/app-heyasa-com.git")
    principal = "pa:operator@heyasa.com"
    receipt = "tmrcpt1.retry_receipt_secret_987654"
    assert bind_github(
        project=str(tmp_path),
        github_repo="heyasa/app-heyasa-com",
        principal=principal,
        grant_receipt=receipt,
    )["ok"] is True

    sync_dir = tmp_path / ".planfile" / "sync"
    sync_dir.mkdir(parents=True, exist_ok=True)
    db_path = sync_dir / "github.retry.sqlite3"
    sample_gh_marker = "ghp_" + "SampleRedaction12345"
    sample_bearer = "Bearer " + "SampleBearerValue123"
    sample_worker = "internal-fencing-value"
    with sqlite3.connect(db_path) as db:
        db.execute(
            """CREATE TABLE retry_jobs (
                repository TEXT NOT NULL, ticket_id TEXT NOT NULL,
                payload_digest TEXT NOT NULL, revision INTEGER NOT NULL,
                state TEXT NOT NULL, attempts INTEGER NOT NULL,
                next_attempt_at REAL NOT NULL, lease_until REAL,
                worker_token TEXT, last_error TEXT,
                PRIMARY KEY(repository, ticket_id))"""
        )
        db.execute(
            "INSERT INTO retry_jobs VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "heyasa/app-heyasa-com",
                "PLF-007",
                "abc123",
                1,
                "pending",
                1,
                100.0,
                None,
                sample_worker,
                f"upstream rejected {sample_gh_marker} and {sample_bearer}",
            ),
        )
        db.commit()

    res = sync_retry(
        project=str(tmp_path),
        max_tickets=99,
        dry_run=True,
        principal=principal,
        grant_receipt=receipt,
    )
    assert res["ok"] is True
    assert res["max_tickets"] == 2
    assert res["retry_status"]["pending_count"] == 1
    dumped = json.dumps(res)
    assert sample_gh_marker not in dumped
    assert sample_bearer not in dumped
    assert sample_worker not in dumped
    assert receipt not in dumped
    assert "[REDACTED]" in res["retry_status"]["jobs"][0]["last_error"]
    assert "worker_token" not in res["retry_status"]["jobs"][0]

    diag = sync_status(project=str(tmp_path))
    assert "PLANFILE_SYNC_RETRY_PENDING" in diag["drift_codes"]
    assert sample_gh_marker not in json.dumps(diag)


def test_proc_routes_execute_via_compiled_registry(tmp_path: Path) -> None:
    _init_git_repo(tmp_path, "https://github.com/heyasa/app-heyasa-com.git")
    registry = urirun.compile_registry(json.loads(json.dumps(urirun_bindings())))
    policy = urirun.policy(allow=["proc://*"])

    bound = v2.run(
        "proc://planfile/config/bind-github",
        registry,
        payload={
            "project": str(tmp_path),
            "github_repo": "heyasa/app-heyasa-com",
            "enqueue_on_done": True,
            "principal": "pa:operator@heyasa.com",
            "grant_receipt": "tmrcpt1.registry_exec_receipt_123",
        },
        mode="execute",
        policy=policy,
    )
    assert bound["ok"] is True
    assert urirun.result_data(bound)["github_repo"] == "heyasa/app-heyasa-com"

    diag = v2.run(
        "proc://planfile/sync/status",
        registry,
        payload={"project": str(tmp_path)},
        mode="execute",
        policy=policy,
    )
    assert diag["ok"] is True
    diag_data = urirun.result_data(diag)
    assert diag_data["origin_matches"] is True
    assert diag_data["local_only"] is False
