# Author: Tom Sapletta · https://tom.sapletta.com
# Part of the ifURI solution.
"""Conformance gate for the planfile connector's route contracts.

Pure file-backed I/O → the gate runs the REAL ticket lifecycle against a temp project and asserts
each live envelope conforms to its contract (code↔contract by execution, the strongest gate).
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys

import urirun_connector_planfile.core as core
from urirun_connector_planfile.contracts import CONTRACTS
from urirun_connectors_toolkit.contract_gate import conform, envelope_violation
from urirun_connectors_toolkit.contract_lint import lint_handler_signatures


def test_contracts_conform():
    conform(CONTRACTS)


def test_signatures_bound_to_contract():
    """Every contract.inp field must exist in the live handler signature with a compatible type."""
    problems = lint_handler_signatures(CONTRACTS, core.urirun_bindings())
    assert not problems, "contract<->signature drift:\n" + "\n".join(problems)


def test_every_route_has_a_contract():
    live = set(core.urirun_bindings()["bindings"])
    contracted = set(CONTRACTS)
    assert not (contracted - live), f"contracts point at missing routes: {sorted(contracted - live)}"
    assert not (live - contracted), f"routes without a contract: {sorted(live - contracted)}"


def test_live_lifecycle_conforms_to_contract(tmp_path):
    """Run the real ticket lifecycle and assert every envelope conforms to its contract."""
    proj = str(tmp_path)

    def conforms(uri, env):
        bad = envelope_violation(CONTRACTS[uri], env)
        assert bad is None, f"{uri}: live output violates contract: {bad}\nenvelope={env}"

    cr = core.create_ticket(project=proj, name="Test ticket", description="d")
    conforms("task://host/ticket/command/create", cr)
    tid = cr["ticket"]["id"]

    conforms("task://host/tickets/query/list", core.list_tickets(project=proj))
    conforms("task://host/ticket/query/next", core.next_ticket(project=proj))
    conforms("task://host/ticket/query/show", core.show_ticket(project=proj, ticket_id=tid))
    conforms("task://host/ticket/command/start", core.start(project=proj, ticket_id=tid))
    conforms("task://host/ticket/command/complete", core.complete(project=proj, ticket_id=tid, note="done"))
    conforms("planfile://host/dsl/command/run", core.run_dsl(project=proj, command="list"))

    # a fresh ticket for the fail/block/ready transitions
    t2 = core.create_ticket(project=proj, name="Second")["ticket"]["id"]
    conforms("task://host/ticket/command/block", core.block(project=proj, ticket_id=t2, note="waiting"))
    conforms("task://host/ticket/command/ready", core.ready(project=proj, ticket_id=t2))
    conforms("task://host/ticket/command/fail", core.fail(project=proj, ticket_id=t2, error="boom"))


def test_live_proc_routes_conform_to_contract(tmp_path, monkeypatch):
    """Run all 4 proc://planfile/* routes hermetically and verify contract conformance."""
    monkeypatch.setenv("PLANFILE_DISABLE_REMOTE_SYNC", "1")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "https://github.com/heyasa/demo-repo.git"],
        check=True,
    )
    proj = str(tmp_path)
    auth_principal = "pa:operator@heyasa.com"
    receipt = "tmrcpt1.contract_test_receipt_01"

    def conforms(uri, env):
        bad = envelope_violation(CONTRACTS[uri], env)
        assert bad is None, f"{uri}: live output violates contract: {bad}\nenvelope={env}"

    conforms("proc://planfile/sync/status", core.sync_status(project=proj))
    conforms(
        "proc://planfile/config/bind-github",
        core.bind_github(
            project=proj,
            github_repo="heyasa/demo-repo",
            enqueue_on_done=True,
            principal=auth_principal,
            grant_receipt=receipt,
        ),
    )
    conforms(
        "proc://planfile/ticket/create-and-verify",
        core.create_and_verify_ticket(
            project=proj,
            title="Contract verify ticket",
            dedupe_key="contract-key-1",
            principal=auth_principal,
            grant_receipt=receipt,
        ),
    )
    conforms(
        "proc://planfile/sync/retry",
        core.sync_retry(
            project=proj,
            dry_run=True,
            principal=auth_principal,
            grant_receipt=receipt,
        ),
    )
    try:
        has_proposal_reconcile = (
            sys.modules.get("planfile.proposal_reconcile") is not None
            or importlib.util.find_spec("planfile.proposal_reconcile") is not None
        )
    except ValueError:
        has_proposal_reconcile = False

    if has_proposal_reconcile:
        conforms(
            "proc://planfile/proposal/read-bindings",
            core.proposal_bindings(
                project=proj,
                scope="scope://github.com/heyasa/demo-repo",
                incoming_proposals_json="[]",
                revision="UNKNOWN",
            ),
        )
        conforms(
            "proc://planfile/proposal/reconcile",
            core.proposal_reconcile(
                project=proj,
                scope="scope://github.com/heyasa/demo-repo",
                incoming_proposals_json="[]",
                revision="UNKNOWN",
            ),
        )
    else:
        assert core.proposal_bindings(
            project=proj,
            scope="scope://github.com/heyasa/demo-repo",
            incoming_proposals_json="[]",
            revision="UNKNOWN",
        )["ok"] is False
        assert core.proposal_reconcile(
            project=proj,
            scope="scope://github.com/heyasa/demo-repo",
            incoming_proposals_json="[]",
            revision="UNKNOWN",
        )["ok"] is False
