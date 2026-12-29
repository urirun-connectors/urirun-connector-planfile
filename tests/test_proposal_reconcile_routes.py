# SPDX-License-Identifier: Apache-2.0
"""Tests for read-only proc://planfile/proposal/* connector routes."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from planfile.contracts import TicketProposalV1
from planfile.core.store import PlanfileStore

from urirun_connector_planfile import core

SNAPSHOT_SCHEMA_V1 = "planfile.reconciliation-snapshot/v1"


def _has_proposal_reconcile() -> bool:
    if "planfile.proposal_reconcile" in sys.modules:
        return sys.modules["planfile.proposal_reconcile"] is not None
    try:
        return importlib.util.find_spec("planfile.proposal_reconcile") is not None
    except ValueError:
        return False


def _proposal_dict(
    *,
    proposal_id: str = "semcod/demo/t-1",
    dedupe_key: str = "scope:semcod/demo/t-1",
    priority: str = "high",
    description: str = "Baseline description",
) -> dict[str, Any]:
    return {
        "schema": "planfile.ticket-proposal.v1",
        "proposal_id": proposal_id,
        "dedupe_key": dedupe_key,
        "name": "Demo proposal",
        "description": description,
        "priority": priority,
        "source": {
            "tool": "atlas",
            "tool_version": "6.47",
            "finding_id": proposal_id,
        },
        "labels": ["scope-reconcile"],
        "files": ["demo.py"],
        "acceptance_criteria": ["Tests pass"],
    }


def _snapshot(scope: str, row: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "schema": SNAPSHOT_SCHEMA_V1,
        "scope": scope,
        "revision": "a" * 40,
        "complete": True,
        "tickets": [row] if row else [],
    }


def _tree_digests(root: Path) -> dict[str, str]:
    """Digest all authoritative files (ignoring disposable *.fast.json read caches)."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.name.endswith(".fast.json")
    }


def test_proposal_routes_fail_closed_when_module_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "planfile.proposal_reconcile", None)
    res_bindings = core.proposal_bindings(
        scope="scope://github.com/semcod/demo",
        incoming_proposals_json="[]",
        revision="UNKNOWN",
    )
    assert res_bindings["ok"] is False
    assert "planfile.proposal_reconcile" in res_bindings.get("error", "")

    res_reconcile = core.proposal_reconcile(
        scope="scope://github.com/semcod/demo",
        incoming_proposals_json="[]",
        revision="UNKNOWN",
    )
    assert res_reconcile["ok"] is False
    assert "planfile.proposal_reconcile" in res_reconcile.get("error", "")


def test_proposal_bindings_present_and_missing_read_only(tmp_path: Path) -> None:
    if not _has_proposal_reconcile():
        pytest.skip("planfile.proposal_reconcile not present in installed planfile")

    scope = "scope://github.com/semcod/demo"
    repo_dir = tmp_path / "demo"
    repo_dir.mkdir()
    store = PlanfileStore(repo_dir)
    store.init()

    base_prop = _proposal_dict()
    tp = TicketProposalV1.model_validate(base_prop)
    sp = store.load_sprint("history-2026-12-24") or {
        "id": "history-2026-12-24",
        "name": "History",
        "status": "archived",
        "tickets": {},
    }
    sp["tickets"]["PLF-001"] = {
        "id": "PLF-001",
        "name": base_prop["name"],
        "status": "open",
        "priority": base_prop["priority"],
        "sprint": "history-2026-12-24",
        "description": base_prop["description"],
        "labels": ["scope-reconcile", f"dedupe:{tp.dedupe_key}"],
        "files": ["demo.py"],
        "acceptance_criteria": ["Tests pass"],
        "source": {
            "tool": "atlas",
            "version": "6.47",
            "context": {
                "proposal_id": tp.proposal_id,
                "finding_id": tp.proposal_id,
                "proposal_hash": tp.proposal_hash,
                "evidence_refs": [],
            },
        },
        "outputs": {"notes": [], "artifacts": []},
    }
    store.save_sprint("history-2026-12-24", sp)
    before = _tree_digests(repo_dir / ".planfile")

    incoming = _proposal_dict(priority="critical")
    res = core.proposal_bindings(
        project=str(repo_dir),
        scope=scope,
        incoming_proposals_json=json.dumps([incoming]),
        revision="b" * 40,
    )
    assert res["ok"] is True
    assert res["effect"] == "read"
    assert res["availability"] == "PRESENT"
    assert res["complete"] is True
    assert res["authority"] is False
    assert res["auto_import"] is False
    assert res["bindings"][tp.dedupe_key]["local_sprint"] == "history-2026-12-24"
    assert res["bindings"][tp.dedupe_key]["local_base_delta_kind"] == "EXACT_MATCH"
    assert _tree_digests(repo_dir / ".planfile") == before

    rec = core.proposal_reconcile(
        project=str(repo_dir),
        scope=scope,
        incoming_proposals_json=json.dumps([incoming]),
        revision="b" * 40,
    )
    assert rec["ok"] is True
    assert rec["authority"] is False
    assert rec["auto_import"] is False
    assert rec["report"]["decisions"][0]["outcome"] == "REVIEW_UPDATE"
    assert rec["incremental"][0]["status"] == "CHANGED"
    assert _tree_digests(repo_dir / ".planfile") == before

    missing = core.proposal_reconcile(
        project=str(tmp_path / "does-not-exist"),
        scope=scope,
        incoming_proposals_json=json.dumps([incoming]),
        revision="UNKNOWN",
    )
    assert missing["ok"] is True
    assert missing["availability"] == "UNKNOWN"
    assert missing["report"]["decisions"][0]["outcome"] == "HOLD"
    assert missing["report"]["decisions"][0]["reason"] == "SNAPSHOT_INCOMPLETE"


def test_proposal_reconcile_snapshot_mode_and_error_guards() -> None:
    if not _has_proposal_reconcile():
        pytest.skip("planfile.proposal_reconcile not present in installed planfile")

    scope = "scope://github.com/semcod/demo"
    row_a = {
        "proposal_id": "semcod/demo/1",
        "dedupe_key": "scope:semcod/demo/1",
        "proposal_hash": "a" * 64,
        "raw_sha256": "a" * 64,
        "state": "OPEN",
        "evidence_hashes": [],
        "gap_codes": [],
    }
    row_b = {**row_a, "proposal_hash": "b" * 64, "raw_sha256": "b" * 64}
    res = core.proposal_reconcile(
        base_snapshot_json=json.dumps(_snapshot(scope, row_a)),
        local_snapshot_json=json.dumps(_snapshot(scope, row_a)),
        incoming_snapshot_json=json.dumps(_snapshot(scope, row_b)),
    )
    assert res["ok"] is True
    assert res["availability"] == "SNAPSHOT_INPUT"
    assert res["report"]["decisions"][0]["outcome"] == "REVIEW_UPDATE"

    bad_mix = core.proposal_reconcile(
        incoming_proposals_json="[]",
        base_snapshot_json=json.dumps(_snapshot(scope, row_a)),
    )
    assert bad_mix["ok"] is False

    bad_json = core.proposal_bindings(
        scope=scope,
        incoming_proposals_json="{not-json",
    )
    assert bad_json["ok"] is False

    missing_scope = core.proposal_bindings(incoming_proposals_json="[]")
    assert missing_scope["ok"] is False
