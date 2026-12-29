# Author: Tom Sapletta · https://tom.sapletta.com
# Part of the ifURI solution.

"""Planfile task routes for urirun — v2 authoring.

Each route is declared once with a typed ``@conn.handler``: the function
signature becomes the input schema and the body is the implementation — no argv
template, no ``_exec.py``, no ``run_action`` argv dispatcher. ``isolated=True``
runs each route out-of-process through the shared ``python -m urirun.exec``
runner, so the binding stays **registry-portable**: it executes from a
compiled/served registry (``urirun run`` / ``urirun node serve``) with only the
package importable — no console-script install and no per-connector shim.

Routes operate on a project directory:

* ``task://host/tickets/query/list``        -- list tickets in a sprint
* ``task://host/ticket/query/next``         -- next runnable ticket
* ``task://host/ticket/query/show``         -- show one ticket
* ``task://host/ticket/command/create``     -- create a ticket
* ``task://host/ticket/command/start``      -- start a ticket
* ``task://host/ticket/command/complete``   -- complete a ticket
* ``task://host/ticket/command/fail``       -- fail a ticket
* ``task://host/ticket/command/block``      -- block a ticket
* ``task://host/ticket/command/ready``      -- mark a ticket ready
* ``task://host/ticket/command/respond``    -- respond and optionally delegate
* ``planfile://host/dsl/command/run``       -- run planfile DSL
* ``proc://planfile/sync/status``          -- read-only sync/config/retry/parity diagnostic
* ``proc://planfile/config/bind-github``   -- grant-gated GitHub repo binding & enqueue_on_done
* ``proc://planfile/ticket/create-and-verify`` -- grant-gated deduplicated create + verify
* ``proc://planfile/sync/retry``           -- grant-gated bounded sync retry

The manifest stays prose-only; ``routes``/``uriSchemes`` are derived from the
declared routes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import urirun

from . import _urirun_compat
from . import heyasa_ops as _hops
from urirun.host import planfile_adapter as _pa

CONNECTOR_ID = "planfile"
conn = _urirun_compat.connector(CONNECTOR_ID, scheme="task")

# Reuse the urirun host planfile backend (single source of truth).
_imports = _pa._imports
project_root = _pa.project_root
load_planfile = _pa.load_planfile
ticket_to_dict = _pa.ticket_to_dict
build_ticket_payload = _pa.build_ticket_payload
get_ticket_urls = _pa.get_ticket_urls


def _split_csv(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    return [item.strip() for item in str(value).split(",") if item.strip()]


# --- route handlers: schema + implementation all derived ------------------

@conn.handler("tickets/query/list", isolated=True, meta={"label": "List planfile tickets"})
def list_tickets(project: str = ".", sprint: str = "current", status: str = "", label: str = "", queue: str = "") -> dict[str, Any]:
    filters: dict[str, Any] = {}
    if status and status != "all":
        filters["status"] = status
    labels = _split_csv(label)
    if labels:
        filters["labels"] = labels
    tickets = [ticket_to_dict(t) for t in load_planfile(project).list_tickets(sprint=sprint, **filters)]
    if queue:
        tickets = [t for t in tickets if (t.get("execution") or {}).get("queue", "default") == queue]
    # Support archived view: if status=archive or sprint=archive, returns archived ones
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project), "tickets": tickets}


@conn.handler("ticket/query/next", isolated=True, meta={"label": "Get next runnable ticket"})
def next_ticket(project: str = ".", sprint: str = "current", queue: str = "") -> dict[str, Any]:
    ticket = load_planfile(project).next_ticket(sprint=sprint, queue=queue or None)
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project),
            "ticket": ticket_to_dict(ticket) if ticket else None}


@conn.handler("ticket/query/show", isolated=True, meta={"label": "Show one ticket"})
def show_ticket(project: str = ".", ticket_id: str = "") -> dict[str, Any]:
    if not ticket_id:
        return urirun.fail("ticket_id is required", connector=CONNECTOR_ID)
    ticket = load_planfile(project).get_ticket(ticket_id)
    tdict = ticket_to_dict(ticket) if ticket else None
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project),
            "ticket": tdict}

@conn.handler("ticket/query/urls", isolated=True, meta={"label": "Get URLs for ticket history and LLM conversations"})
def ticket_urls(project: str = ".", ticket_id: str = "") -> dict[str, Any]:
    if not ticket_id:
        return urirun.fail("ticket_id is required", connector=CONNECTOR_ID)
    from urirun.host import planfile_adapter as _pa
    urls = _pa.get_ticket_urls(ticket_id)
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project), "ticket_id": ticket_id, "urls": urls}


@conn.handler("ticket/query/history-links", isolated=True, meta={"label": "Get persisted history links (changes + LLM) for a ticket, including full URI registry context"})
def ticket_history_links(project: str = ".", ticket_id: str = "") -> dict[str, Any]:
    if not ticket_id:
        return urirun.fail("ticket_id is required", connector=CONNECTOR_ID)
    from urirun.host import planfile_adapter as _pa
    urls = _pa.get_ticket_urls(ticket_id)
    # Add full registry snapshot for the ticket context (relevant URIs + general)
    try:
        import urirun
        from urirun_connector_router.routing import routes_from_registry
        reg = {}
        try:
            reg = urirun.compile_registry({}) or {}
        except:
            pass
        full_routes = routes_from_registry(reg) if reg else []
        relevant_uris = [r for r in full_routes if any(k in str(r.get("uri","")).lower() for k in ["ticket", "history", "llm", "chat", "planfile", "work", "kvm", "ui"])]
    except Exception:
        relevant_uris = []
    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": project_root(project),
        "ticket_id": ticket_id,
        "urls": urls,
        "full_uri_registry_context": relevant_uris or "see /api/routes or urirun list for full registry"
    }

# Also enrich list and show to guarantee urls (ticket_to_dict does it, but explicit for clarity)
def _ensure_urls(t: dict | None) -> dict | None:
    if t and "urls" not in t and (t.get("id") or t.get("ticket_id")):
        from urirun.host import planfile_adapter as _pa
        t = dict(t)
        t["urls"] = _pa.get_ticket_urls(t.get("id") or t.get("ticket_id"))
    return t


@conn.handler("ticket/command/create", isolated=True, meta={"label": "Create planfile ticket"})
def create_ticket(project: str = ".", name: str = "", description: str = "", priority: str = "normal",
                  labels: str = "", queue: str = "default", prompt: str = "", executor_handler: str = "",
                  max_attempts: int = 1) -> dict[str, Any]:
    if not name:
        return urirun.fail("name is required", connector=CONNECTOR_ID)
    payload: dict[str, Any] = {"name": name, "description": description, "priority": priority,
                               "labels": labels, "queue": queue, "prompt": prompt, "max_attempts": max_attempts}
    if executor_handler:
        payload["executor_handler"] = executor_handler
    ticket = load_planfile(project).create_ticket(**build_ticket_payload(payload))
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project), "ticket": ticket_to_dict(ticket)}


def update_status(project: str, ticket_id: str, status: str, note: str = "", result_json: str = "",
                  artifacts: str = "", error: str = "", reason: str = "", actor: str = "") -> dict[str, Any]:
    if not ticket_id:
        return urirun.fail("ticket_id is required", connector=CONNECTOR_ID)
    pf = load_planfile(project)
    r = reason or note or ""
    a = actor or ""
    if status == "start":
        ticket = pf.start_ticket(ticket_id, reason=r or None, actor=a or None)
    elif status == "complete":
        result = json.loads(result_json) if result_json else None
        ticket = pf.complete_ticket(ticket_id, note=note or None, result=result, artifacts=_split_csv(artifacts), reason=r or None, actor=a or None)
    elif status == "fail":
        ticket = pf.fail_ticket(ticket_id, error or "failed", reason=r or None, actor=a or None)
    elif status == "block":
        if hasattr(pf, "block_ticket"):
            ticket = pf.block_ticket(ticket_id, reason=r or note or "BLOCKED", actor=a or None)
        else:
            ticket = pf.update_ticket(ticket_id, status="blocked", description=note or "BLOCKED", reason=r or None, actor=a or None)
    elif status == "ready":
        ticket = pf.ready_ticket(ticket_id, note=note or None, reason=r or None, actor=a or None)
    else:
        return urirun.fail(f"unsupported status action: {status}", connector=CONNECTOR_ID)
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project), "ticket": ticket_to_dict(ticket)}


@conn.handler("ticket/command/start", isolated=True, meta={"label": "Start ticket"})
def start(project: str = ".", ticket_id: str = "") -> dict[str, Any]:
    return update_status(project, ticket_id, "start")


@conn.handler("ticket/command/complete", isolated=True, meta={"label": "Complete ticket"})
def complete(project: str = ".", ticket_id: str = "", note: str = "", result_json: str = "", artifacts: str = "", reason: str = "", actor: str = "") -> dict[str, Any]:
    return update_status(project, ticket_id, "complete", note=note, result_json=result_json, artifacts=artifacts, reason=reason, actor=actor)


@conn.handler("ticket/command/fail", isolated=True, meta={"label": "Fail ticket"})
def fail(project: str = ".", ticket_id: str = "", error: str = "failed", reason: str = "", actor: str = "") -> dict[str, Any]:
    return update_status(project, ticket_id, "fail", error=error, reason=reason, actor=actor)


@conn.handler("ticket/command/block", isolated=True, meta={"label": "Block ticket"})
def block(project: str = ".", ticket_id: str = "", note: str = "BLOCKED", reason: str = "", actor: str = "") -> dict[str, Any]:
    return update_status(project, ticket_id, "block", note=note, reason=reason, actor=actor)


@conn.handler("ticket/command/ready", isolated=True, meta={"label": "Mark ticket ready"})
def ready(project: str = ".", ticket_id: str = "", note: str = "", reason: str = "", actor: str = "") -> dict[str, Any]:
    return update_status(project, ticket_id, "ready", note=note, reason=reason, actor=actor)


@conn.handler("ticket/command/respond", isolated=True, meta={"label": "Respond to and optionally delegate ticket"})
def respond(project: str = ".", ticket_id: str = "", note: str = "", next_state: str = "ready",
            actor: str = "", delegate_to: str = "", delegate_kind: str = "") -> dict[str, Any]:
    if not ticket_id:
        return urirun.fail("ticket_id is required", connector=CONNECTOR_ID)
    if not note.strip():
        return urirun.fail("note is required", connector=CONNECTOR_ID)
    if next_state not in {"ready", "in_progress"}:
        return urirun.fail("next_state must be ready or in_progress", connector=CONNECTOR_ID)
    if delegate_kind and delegate_kind not in {"human", "bot"}:
        return urirun.fail("delegate_kind must be human or bot", connector=CONNECTOR_ID)
    ticket = load_planfile(project).respond_ticket(
        ticket_id,
        note=note,
        next_state=next_state,
        actor=actor or "uri-process",
        delegate_to=delegate_to or None,
        delegate_kind=delegate_kind or None,
    )
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project), "ticket": ticket_to_dict(ticket)}


@conn.handler("ticket/command/archive", isolated=True, meta={"label": "Archive ticket to 'archive' sprint (hides from main dashboard view)"})
def archive(project: str = ".", ticket_id: str = "", note: str = "", reason: str = "", actor: str = "") -> dict[str, Any]:
    if not ticket_id:
        return urirun.fail("ticket_id is required", connector=CONNECTOR_ID)
    from urirun.host import planfile_adapter as pa
    t = pa.archive_ticket(project, ticket_id, note=note or None, reason=reason or None, actor=actor or None)
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project),
            "ticket": t, "archived": True}


# Declared with the full URI (different scheme) but bound to this connector id so
# urirun_bindings() exports it alongside the task:// routes.
@conn.handler("planfile://host/dsl/command/run", isolated=True, meta={"label": "Run planfile DSL"})
def run_dsl(project: str = ".", command: str = "") -> dict[str, Any]:
    if not command:
        return urirun.fail("command is required", connector=CONNECTOR_ID)
    result = _imports()["DSLExecutor"](project_root(project)).run(command)
    return {"ok": True, "connector": CONNECTOR_ID, "project": project_root(project), "result": result.to_dict()}


_GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _resolve_target_root(project: str, path: str) -> tuple[Path, str]:
    root_str = project_root(path or project)
    return Path(root_str), root_str


@conn.handler(
    "proc://planfile/sync/status",
    isolated=True,
    meta={
        "label": "Inspect Planfile GitHub sync status and drift",
        "effect": "read",
        "risk_tier": "low",
        "phase": "diagnose",
    },
)
def sync_status(
    project: str = ".",
    path: str = "",
    repo: str = "",
    ticket_id: str = "",
    fleet_root: str = "",
) -> dict[str, Any]:
    """Inspect .planfile config, git origin parity, fleet membership, retry state, and mappings."""
    root, root_str = _resolve_target_root(project, path)
    config = _hops.read_github_integration_config(root)
    origin_repo = _hops.resolve_origin_github_repo(root)
    fleet = _hops.check_fleet_inclusion(root, fleet_root=fleet_root)
    sync_state = _hops.read_github_sync_state(root)
    retry_status = _hops.read_retry_status(root, ticket_id=ticket_id)

    configured_repo = config["configured_repo"]
    enqueue_on_done = bool(config["enqueue_on_done"])
    sprints_tracked = fleet["sprints_tracked_in_git"]

    origin_matches = bool(
        configured_repo and origin_repo and configured_repo.lower() == origin_repo.lower()
    )
    local_only = not bool(configured_repo)

    ticket_map: dict[str, str] = sync_state["ticket_map"]
    local_ticket_ids: list[str] = []
    if (root / ".planfile").is_dir():
        try:
            tickets = [ticket_to_dict(t) for t in load_planfile(root_str).list_tickets(sprint="current")]
            local_ticket_ids = [
                str(t.get("id") or "")
                for t in tickets
                if t.get("id") and str(t.get("status") or "").lower() not in {"done", "canceled", "cancelled", "archived"}
            ]
        except Exception:
            local_ticket_ids = []

    unmapped_local = [tid for tid in local_ticket_ids if tid not in ticket_map]
    drift_codes: list[str] = []
    if origin_repo and not configured_repo:
        drift_codes.append("PLANFILE_GITHUB_REPO_UNBOUND")
    if origin_repo and configured_repo and not origin_matches:
        drift_codes.append("PLANFILE_GITHUB_REPO_MISMATCH")
    if configured_repo and not enqueue_on_done:
        drift_codes.append("PLANFILE_ENQUEUE_ON_DONE_DISABLED")
    if sprints_tracked:
        drift_codes.append("PLANFILE_SPRINTS_TRACKED_IN_GIT")
    state_repo = sync_state["repository"]
    if state_repo and (
        (configured_repo and state_repo.lower() != configured_repo.lower())
        or (origin_repo and state_repo.lower() != origin_repo.lower())
    ):
        drift_codes.append("PLANFILE_SYNC_STATE_REPO_MISMATCH")
    if configured_repo and unmapped_local:
        drift_codes.append("PLANFILE_SYNC_UNMAPPED_TICKETS")
    if retry_status["pending_count"] > 0:
        drift_codes.append("PLANFILE_SYNC_RETRY_PENDING")
    clean_repo_arg = (repo or "").strip()
    if clean_repo_arg and (
        (origin_repo and clean_repo_arg.lower() != origin_repo.lower())
        or (configured_repo and clean_repo_arg.lower() != configured_repo.lower())
    ):
        drift_codes.append("PLANFILE_REPO_ARG_MISMATCH")

    mapping_parity: dict[str, Any] = {
        "local_open_count": len(local_ticket_ids),
        "mapped_total_count": len(ticket_map),
        "unmapped_local_tickets": unmapped_local,
    }
    if ticket_id:
        remote_id = ticket_map.get(ticket_id, "")
        mapping_parity["ticket_id"] = ticket_id
        mapping_parity["github_issue_id"] = remote_id
        mapping_parity["mapped"] = bool(remote_id)

    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": root_str,
        "uri": "proc://planfile/sync/status",
        "effect": "read",
        "risk_tier": "low",
        "configured_repo": configured_repo,
        "origin_repo": origin_repo,
        "origin_matches": origin_matches,
        "local_only": local_only,
        "enqueue_on_done": enqueue_on_done,
        "config_source": config["config_source"],
        "fleet": fleet,
        "sprints_tracked_in_git": sprints_tracked,
        "sync_state": {
            "state_present": sync_state["state_present"],
            "schema": sync_state["schema"],
            "repository": state_repo,
            "synced_at": sync_state["synced_at"],
            "inbound_cursor_at": sync_state["inbound_cursor_at"],
            "ticket_map": ticket_map,
        },
        "mapping_parity": mapping_parity,
        "retry_status": retry_status,
        "drift_codes": drift_codes,
        "validator_authority": _hops.VALIDATOR_AUTHORITY,
    }


@conn.handler(
    "proc://planfile/config/bind-github",
    isolated=True,
    meta={
        "label": "Bind Planfile GitHub repository and enable enqueue_on_done",
        "effect": "write",
        "risk_tier": "medium",
        "phase": "repair",
        "requires_grant": True,
    },
)
def bind_github(
    project: str = ".",
    path: str = "",
    repo: str = "",
    github_repo: str = "",
    enqueue_on_done: bool = True,
    principal: str = "",
    grant_receipt: str = "",
) -> dict[str, Any]:
    """Validate grant + origin parity and persist integrations.github config."""
    grant_info, err = _hops.validate_write_grant(principal, grant_receipt)
    if err:
        return urirun.fail(err, connector=CONNECTOR_ID)

    target_repo = (github_repo or repo).strip()
    if not target_repo or not _GITHUB_REPO_PATTERN.match(target_repo):
        return urirun.fail("github_repo must be a valid owner/repo slug", connector=CONNECTOR_ID)

    root, root_str = _resolve_target_root(project, path)
    origin_repo = _hops.resolve_origin_github_repo(root)
    if not origin_repo:
        return urirun.fail("git remote origin must reference a github.com repository", connector=CONNECTOR_ID)
    if origin_repo.lower() != target_repo.lower():
        return urirun.fail(
            f"github_repo {target_repo!r} does not match git origin {origin_repo!r}",
            connector=CONNECTOR_ID,
        )

    config_path = _hops.write_github_overlay(root, target_repo, bool(enqueue_on_done))
    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": root_str,
        "uri": "proc://planfile/config/bind-github",
        "effect": "write",
        "risk_tier": "medium",
        "config_path": config_path,
        "github_repo": target_repo,
        "origin_repo": origin_repo,
        "enqueue_on_done": bool(enqueue_on_done),
        "grant": grant_info,
        "validator_authority": _hops.VALIDATOR_AUTHORITY,
    }


@conn.handler(
    "proc://planfile/ticket/create-and-verify",
    isolated=True,
    meta={
        "label": "Create deduplicated Planfile ticket and verify GitHub sync",
        "effect": "write",
        "risk_tier": "medium",
        "phase": "repair",
        "requires_grant": True,
    },
)
def create_and_verify_ticket(
    project: str = ".",
    path: str = "",
    repo: str = "",
    title: str = "",
    name: str = "",
    description: str = "",
    priority: str = "normal",
    labels: str = "",
    dedupe_key: str = "",
    sync_github: bool = True,
    principal: str = "",
    grant_receipt: str = "",
) -> dict[str, Any]:
    """Create or reuse a deduplicated Planfile ticket and verify its GitHub issue readback."""
    grant_info, err = _hops.validate_write_grant(principal, grant_receipt)
    if err:
        return urirun.fail(err, connector=CONNECTOR_ID)

    ticket_title = (title or name).strip()
    if not ticket_title:
        return urirun.fail("title or name is required", connector=CONNECTOR_ID)

    root, root_str = _resolve_target_root(project, path)
    cfg = _hops.read_github_integration_config(root)
    configured_repo = cfg["configured_repo"]
    clean_repo_arg = (repo or "").strip()
    if clean_repo_arg and configured_repo and clean_repo_arg.lower() != configured_repo.lower():
        return urirun.fail(
            f"repo {clean_repo_arg!r} mismatches configured integrations.github.repo {configured_repo!r}",
            connector=CONNECTOR_ID,
        )

    pf = load_planfile(root_str)
    dedupe_marker = (
        f"<!-- planfile:deduplication-key={dedupe_key.strip()} -->"
        if (dedupe_key or "").strip()
        else ""
    )
    matched_ticket: dict[str, Any] | None = None
    for existing in pf.list_tickets(sprint="current"):
        ed = ticket_to_dict(existing)
        if str(ed.get("status") or "").lower() in {"done", "canceled", "cancelled", "archived"}:
            continue
        edesc = str(ed.get("description") or "")
        ename = str(ed.get("name") or "").strip().lower()
        if (dedupe_marker and dedupe_marker in edesc) or ename == ticket_title.lower():
            matched_ticket = ed
            break

    deduplicated = matched_ticket is not None
    if matched_ticket is None:
        full_description = description or ""
        if dedupe_marker and dedupe_marker not in full_description:
            full_description = f"{dedupe_marker}\n{full_description}".strip()
        created = pf.create_ticket(
            **build_ticket_payload(
                {
                    "name": ticket_title,
                    "description": full_description,
                    "priority": priority,
                    "labels": labels,
                }
            )
        )
        matched_ticket = ticket_to_dict(created)

    ticket_id = str(matched_ticket.get("id") or "")
    sync_state = _hops.read_github_sync_state(root)
    github_issue_id = sync_state["ticket_map"].get(ticket_id, "")
    sync_output = ""
    if not github_issue_id and sync_github and configured_repo:
        _, sync_output, _ = _hops.run_planfile_cli(
            ["sync", "github", "--direction", "to", root_str], timeout=30
        )
        sync_state = _hops.read_github_sync_state(root)
        github_issue_id = sync_state["ticket_map"].get(ticket_id, "")

    verified = bool(github_issue_id)
    target_repo = configured_repo or sync_state["repository"]
    github_issue_url = (
        f"https://github.com/{target_repo}/issues/{github_issue_id}"
        if (verified and target_repo)
        else ""
    )
    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": root_str,
        "uri": "proc://planfile/ticket/create-and-verify",
        "effect": "write",
        "risk_tier": "medium",
        "ticket": matched_ticket,
        "deduplicated": deduplicated,
        "configured_repo": configured_repo,
        "github_issue_id": github_issue_id,
        "github_issue_url": github_issue_url,
        "verified": verified,
        "sync_output": _hops.redact_sensitive_text(sync_output),
        "grant": grant_info,
        "validator_authority": _hops.VALIDATOR_AUTHORITY,
    }


@conn.handler(
    "proc://planfile/sync/retry",
    isolated=True,
    meta={
        "label": "Run bounded Planfile GitHub sync retry",
        "effect": "write",
        "risk_tier": "medium",
        "phase": "repair",
        "requires_grant": True,
    },
)
def sync_retry(
    project: str = ".",
    path: str = "",
    repo: str = "",
    ticket_id: str = "",
    direction: str = "to",
    max_tickets: int = 2,
    dry_run: bool = False,
    principal: str = "",
    grant_receipt: str = "",
) -> dict[str, Any]:
    """Execute bounded retry (--max-tickets clamped 1..2) and return redacted status."""
    grant_info, err = _hops.validate_write_grant(principal, grant_receipt)
    if err:
        return urirun.fail(err, connector=CONNECTOR_ID)

    clean_direction = (direction or "to").strip().lower()
    if clean_direction not in {"to", "both"}:
        return urirun.fail("direction must be 'to' or 'both'", connector=CONNECTOR_ID)

    root, root_str = _resolve_target_root(project, path)
    cfg = _hops.read_github_integration_config(root)
    configured_repo = cfg["configured_repo"]
    clean_repo_arg = (repo or "").strip()
    if clean_repo_arg and configured_repo and clean_repo_arg.lower() != configured_repo.lower():
        return urirun.fail(
            f"repo {clean_repo_arg!r} mismatches configured integrations.github.repo {configured_repo!r}",
            connector=CONNECTOR_ID,
        )

    bounded_max = max(1, min(2, int(max_tickets)))
    cli_args = ["sync", "retry", "--max-tickets", str(bounded_max), "--cycles", "1"]
    if dry_run:
        cli_args.append("--dry-run")
    cli_args.append(root_str)

    exit_code, output, skipped_remote = _hops.run_planfile_cli(cli_args, timeout=60)
    retry_status = _hops.read_retry_status(root, ticket_id=ticket_id)
    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": root_str,
        "uri": "proc://planfile/sync/retry",
        "effect": "write",
        "risk_tier": "medium",
        "configured_repo": configured_repo,
        "direction": clean_direction,
        "max_tickets": bounded_max,
        "dry_run": bool(dry_run),
        "skipped_remote": skipped_remote,
        "exit_code": exit_code,
        "output": output,
        "retry_status": retry_status,
        "grant": grant_info,
        "validator_authority": _hops.VALIDATOR_AUTHORITY,
    }


# --- authoring surface: bindings / manifest / CLI --------------------------


def _read_git_head(project_dir: Path) -> str:
    if not project_dir.exists():
        return "UNKNOWN"
    rc, out = _hops._run_git(project_dir, "rev-parse", "HEAD")
    return out if rc == 0 and len(out) == 40 else "UNKNOWN"


def _parse_json_arg(raw: str, label: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON: {exc}") from exc


@conn.handler(
    "proc://planfile/proposal/read-bindings",
    isolated=True,
    meta={
        "label": "Read cross-sprint Planfile proposal bindings (read-only)",
        "effect": "read",
        "risk_tier": "low",
        "phase": "diagnostic",
        "requires_grant": False,
    },
)
def proposal_bindings(
    project: str = ".",
    scope: str = "",
    incoming_proposals_json: str = "[]",
    revision: str = "",
) -> dict[str, Any]:
    """Read cross-sprint Planfile ticket bindings without mutations or index rebuilds."""
    clean_scope = (scope or "").strip()
    if not clean_scope:
        return urirun.fail("scope is required", connector=CONNECTOR_ID)
    try:
        from planfile.proposal_reconcile import read_local_proposal_bindings

        incoming = _parse_json_arg(incoming_proposals_json, "incoming_proposals_json")
        if not isinstance(incoming, list):
            raise TypeError("incoming_proposals_json must be a JSON list")
        root = Path(project).expanduser().resolve()
        resolved_rev = revision.strip() if (revision or "").strip() else _read_git_head(root)
        res = read_local_proposal_bindings(
            root,
            incoming,
            scope=clean_scope,
            revision=resolved_rev,
        )
    except ImportError as exc:
        return urirun.fail(
            f"planfile.proposal_reconcile is unavailable in installed planfile: {exc}",
            connector=CONNECTOR_ID,
        )
    except (ValueError, TypeError, OSError) as exc:
        return urirun.fail(str(exc), connector=CONNECTOR_ID)

    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": str(root),
        "uri": "proc://planfile/proposal/read-bindings",
        "effect": "read",
        "risk_tier": "low",
        "scope": res["scope"],
        "availability": res["availability"],
        "complete": res["complete"],
        "revision": res["revision"],
        "base": res["base"],
        "local": res["local"],
        "incoming": res["incoming"],
        "bindings": res["bindings"],
        "authority": False,
        "auto_import": False,
        "validator_authority": _hops.VALIDATOR_AUTHORITY,
    }


@conn.handler(
    "proc://planfile/proposal/reconcile",
    isolated=True,
    meta={
        "label": "Compare BASE-LOCAL-INCOMING TicketProposalV1 snapshots (read-only)",
        "effect": "read",
        "risk_tier": "low",
        "phase": "diagnostic",
        "requires_grant": False,
    },
)
def proposal_reconcile(
    project: str = ".",
    scope: str = "",
    incoming_proposals_json: str = "",
    revision: str = "",
    base_snapshot_json: str = "",
    local_snapshot_json: str = "",
    incoming_snapshot_json: str = "",
) -> dict[str, Any]:
    """Compare BASE, LOCAL, and INCOMING TicketProposalV1 snapshots (strictly read-only)."""
    snapshot_mode = any((base_snapshot_json, local_snapshot_json, incoming_snapshot_json))
    project_mode = bool((incoming_proposals_json or "").strip())
    if snapshot_mode and project_mode:
        return urirun.fail(
            "Provide either snapshot JSON arguments or incoming_proposals_json, not both",
            connector=CONNECTOR_ID,
        )
    if not snapshot_mode and not project_mode:
        return urirun.fail(
            "Provide base/local/incoming snapshot JSON arguments or incoming_proposals_json with scope",
            connector=CONNECTOR_ID,
        )

    try:
        from planfile.proposal_reconcile import (
            compare_snapshots,
            incremental_index,
            read_local_proposal_bindings,
        )

        root = Path(project).expanduser().resolve()
        if snapshot_mode:
            if not (base_snapshot_json and local_snapshot_json and incoming_snapshot_json):
                raise ValueError(
                    "Snapshot mode requires base_snapshot_json, local_snapshot_json, and incoming_snapshot_json"
                )
            base_snap = _parse_json_arg(base_snapshot_json, "base_snapshot_json")
            local_snap = _parse_json_arg(local_snapshot_json, "local_snapshot_json")
            incoming_snap = _parse_json_arg(incoming_snapshot_json, "incoming_snapshot_json")
            availability = "SNAPSHOT_INPUT"
        else:
            clean_scope = (scope or "").strip()
            if not clean_scope:
                raise ValueError("scope is required with incoming_proposals_json")
            incoming = _parse_json_arg(incoming_proposals_json, "incoming_proposals_json")
            if not isinstance(incoming, list):
                raise TypeError("incoming_proposals_json must be a JSON list")
            resolved_rev = revision.strip() if (revision or "").strip() else _read_git_head(root)
            readback = read_local_proposal_bindings(
                root,
                incoming,
                scope=clean_scope,
                revision=resolved_rev,
            )
            base_snap = readback["base"]
            local_snap = readback["local"]
            incoming_snap = readback["incoming"]
            availability = readback["availability"]

        report = compare_snapshots(base_snap, local_snap, incoming_snap)
        delta = incremental_index(base_snap, incoming_snap)
    except ImportError as exc:
        return urirun.fail(
            f"planfile.proposal_reconcile is unavailable in installed planfile: {exc}",
            connector=CONNECTOR_ID,
        )
    except (ValueError, TypeError, OSError) as exc:
        return urirun.fail(str(exc), connector=CONNECTOR_ID)

    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "project": str(root),
        "uri": "proc://planfile/proposal/reconcile",
        "effect": "read",
        "risk_tier": "low",
        "availability": availability,
        "report": report,
        "incremental": delta,
        "authority": False,
        "auto_import": False,
        "validator_authority": _hops.VALIDATOR_AUTHORITY,
    }


def urirun_bindings() -> dict[str, Any]:
    """Serializable v2 bindings for this connector (entry point: urirun.bindings)."""
    return conn.bindings()

@conn.handler("task://host/doctor/query/report", isolated=True, meta={"label": "Connector readiness report"})
def doctor() -> dict[str, Any]:
    """Return a safe, read-only connector readiness report for CI smoke tests."""
    return {
        "ok": True,
        "connector": CONNECTOR_ID,
        "version": _connector_version(),
        "status": "ready",
    }


def _connector_version() -> str:
    try:
        from importlib.metadata import version

        return version("urirun-connector-planfile")
    except Exception:
        return "0.1.0"


def connector_manifest() -> dict[str, Any]:
    """Full manifest: prose (connector.manifest.json) + routes/uriSchemes/
    adapterKinds/examples derived from the handlers."""
    return conn.manifest(_urirun_compat.load_manifest(__package__))


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point: subcommands + dispatch derived from the handlers."""
    return conn.cli(argv, manifest_prose=_urirun_compat.load_manifest(__package__))


if __name__ == "__main__":
    import sys

    raise SystemExit(main())
