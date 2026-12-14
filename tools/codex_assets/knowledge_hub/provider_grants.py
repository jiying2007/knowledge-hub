"""Host-issued exact grants, backed by the current thread's real request intake."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import pathlib
import re

from .common import KnowledgeHubError, read_utf8_bounded, load_jsonl, encode_jsonl
from .provider_subjects import policy, principal, subject, digest, GRANTS_PATH, read_guard, ProviderDiagnostic
from .store import RepositoryTransaction, snapshot_inputs


def attested_request(raw, request_file, renewal_request_file=''):
    thread = os.environ.get("CODEX_THREAD_ID", "")
    if re.fullmatch(r"[a-f0-9-]{36}", thread) is None:
        raise ProviderDiagnostic("DECLARATION_UNATTESTED", "--declaration-file", "thread-identity-required")
    sha = hashlib.sha256(raw.encode()).hexdigest()
    import subprocess
    import json
    runtime_env = dict(os.environ)
    runtime_env.pop("PYTHONPATH", None)
    command = ["rtk", "python3", "-m", "tools.codex_assets", "execution-policy", "--thread-id", thread,
               "verify-request", "--request-file", str(pathlib.Path(request_file).absolute())]
    if renewal_request_file:
        command.extend(["--renewal-request-file", str(pathlib.Path(renewal_request_file).absolute())])
    try:
        call = subprocess.run(command,
                              cwd=str(pathlib.Path.home() / "codex"), text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=10, env=runtime_env)
        receipt = json.loads(call.stdout)
    except (OSError, subprocess.TimeoutExpired):
        raise ProviderDiagnostic("DECLARATION_UNATTESTED", "--declaration-file", "request-verifier-unavailable") from None
    except ValueError:
        receipt = None
    if not isinstance(receipt, dict):
        raise ProviderDiagnostic("DECLARATION_UNATTESTED", "--declaration-file", "request-verification-invalid")
    if (call.returncode == 0 and receipt.get("schema_version") == "codex-request-verification/v1"
            and receipt.get("status") == "VERIFIED" and receipt.get("read_only") is True
            and receipt.get("user_message_verified") is True
            and receipt.get("thread_id") == thread and receipt.get("request_sha256") == sha
            and re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("attestation_sha256", "")))):
        return sha, receipt["attestation_sha256"]
    issue = "request-not-attested" if receipt.get("status") == "UNVERIFIED" else "request-verification-invalid"
    raise ProviderDiagnostic("DECLARATION_UNATTESTED", "--declaration-file", issue)


def require_declared_binding(raw, project_id, path):
    tokens = [path, str(pathlib.Path(path).expanduser())]
    exact_path = any(re.search(r"(?<![A-Za-z0-9/_~.-])" + re.escape(value) + r"(?![A-Za-z0-9/_~.-])", raw)
                     for value in tokens)
    if project_id.lower() not in raw.lower() or not exact_path:
        raise KnowledgeHubError("DECLARATION_MISMATCH")


def _require_exact_scope(root, authorization_id, exact_scope):
    import json
    from .authorization import require_authorization
    approval = require_authorization(root, authorization_id, ["automation-apply-with-review"], dt.date.today(), [])
    try:
        approved_scope = json.loads(approval["scope"])
    except ValueError:
        raise KnowledgeHubError("AUTHORIZATION_REQUIRED") from None
    if approved_scope != exact_scope:
        raise KnowledgeHubError("POLICY_DENIED")


def _grant_repository_scope(root, args, raw):
    from .provider_repositories import registration
    from .provider_onboarding import resolve_workspace
    # This appends to an existing, explicitly resolved project boundary.
    # The user's current request is attested above; its exact operation
    # hash binds the reviewed repository inputs, not literal prose.
    boundary = resolve_workspace(root, args.cwd)
    planned = registration(root, args.project, args.repository_id, args.remote_url)
    if boundary.get("state") != "resolved" or boundary.get("subject_ref") != planned["subject_ref"]:
        raise KnowledgeHubError("ROUTE_CONFLICT")
    if args.name:
        raise KnowledgeHubError("SCHEMA_INVALID")
    return planned["subject_ref"], planned["expected_hash"], False, {"declaration_sha256": hashlib.sha256(raw.encode()).hexdigest()}


def _grant_action_scope(root, args, host, actor, raw):
    action = args.grant_action
    if action not in host["actions"]:
        raise KnowledgeHubError("POLICY_DENIED")
    if action == "register":
        if args.repository_id or args.remote_url:
            return _grant_repository_scope(root, args, raw)
        from .provider_onboarding import register_project
        planned = register_project(root, args.project, args.name, args.declaration_file)
        target, expected = planned["subject_ref"], planned["expected_hash"]
        extra = {"declaration_sha256": planned["declaration_sha256"]}
        widening = False
    elif action == "bind":
        from .provider_onboarding import bind_workspace
        planned = bind_workspace(root, args.workspace, args.path, args.coverage, args.expected_generation)
        target, expected = planned["subject_ref"], planned["expected_hash"]
        # A mention of another path is never a binding authorization.
        require_declared_binding(raw, target["id"], args.path)
        extra = {"binding_path_sha256": planned["binding_path_sha256"]}
        widening = False
    elif action == "archive":
        import argparse
        from .provider_operations import archive
        planned_args = argparse.Namespace(**vars(args))
        planned_args.apply = False
        planned_args.authorization_id = ""
        planned = archive(root, planned_args)
        target = subject(args.subject)
        expected = planned.get("expected_hash") or planned.get("operation_id")
        if not expected or target["id"] not in raw:
            raise KnowledgeHubError("DECLARATION_MISMATCH")
        widening = False
        exact_scope = {"actor": actor, "action": "archive", "subject_ref": target,
                       "expected_hash": expected, "visibility_change": False}
        _require_exact_scope(root, args.authorization_id, exact_scope)
        extra = {}
    else:
        if re.fullmatch(r"[a-f0-9]{64}", args.expected_content_sha256) is None:
            raise KnowledgeHubError("CONTENT_HASH_REQUIRED")
        from .provider_subjects import route_subject, verify_item
        from .common import registry_items
        target = subject(args.subject)
        with read_guard(root):
            item = next((r for r in registry_items(root) if r["id"] == args.item_id), None)
            if not item or args.item_id not in raw or target["id"] not in raw:
                raise KnowledgeHubError("DECLARATION_MISMATCH")
            from .provider_operations import operations, safe_text
            from .common import resolve_inside
            recorded = [row for row in operations(root) if row["item_id"] == args.item_id]
            if not recorded:
                raise KnowledgeHubError("CONTENT_PROOF_REQUIRED")
            verify_item(root, item, recorded[-1]["content_sha256"])
            verify_item(root, item, args.expected_content_sha256)
            safe_text(read_utf8_bounded(resolve_inside(root, item["path"]), 131072, "assignment content"))
            route = route_subject(root, target, item["kind"])
            widening = route["visibility"] != item["visibility"]
        from .provider_operations import assignment_request
        expected, source_subject, planned_widening = assignment_request(root, args, item["kind"])
        if source_subject != item.get("subject_ref") or planned_widening != widening:
            raise KnowledgeHubError("ROUTE_CONFLICT")
        # Intake proves request provenance, not approval of an arbitrary transfer.
        # Assignment also requires an exact reviewed host authorization scope.
        exact_scope = {"actor": actor, "action": "assign", "from_subject": source_subject,
                       "subject_ref": target, "item_id": args.item_id,
                       "expected_hash": expected, "visibility_change": widening}
        _require_exact_scope(root, args.authorization_id, exact_scope)
        extra = {}
    return target, expected, widening, extra


def _repository_caller(root, cwd):
    from .context_support import find_git_config
    from .common import file_sha256
    from .provider_onboarding import resolve_workspace
    from .provider_subjects import signatures
    config, git_root = find_git_config(cwd)
    directory = pathlib.Path(cwd).resolve()
    try:
        info = directory.stat()
    except OSError:
        raise KnowledgeHubError("ROUTE_CONFLICT") from None
    return {"boundary": resolve_workspace(root, cwd), "directory": [info.st_dev, info.st_ino],
            "config": str(config) if config else None,
            "config_sha256": file_sha256(config) if config and config.is_file() else None,
            "local_inputs": signatures(root)}


def issue_grant(root, args):
    host, actor = policy(root), principal(root)
    raw = read_utf8_bounded(pathlib.Path(args.declaration_file), 131072, "actual user request")
    request_sha, attestation = attested_request(raw, args.declaration_file)
    action = args.grant_action
    repository_action = action == "register" and bool(args.repository_id or args.remote_url)
    caller = None
    if repository_action:
        with read_guard(root):
            # Snapshot first; retain the same read lock for all Hub dependencies.
            inputs = snapshot_inputs(root)
            host, actor = policy(root), principal(root)
            caller = _repository_caller(root, args.cwd)
            target, expected, widening, extra = _grant_action_scope(root, args, host, actor, raw)
            ident = "grant-" + digest([actor, action, expected, request_sha, dt.date.today().isoformat()])
            rows = load_jsonl(root / GRANTS_PATH)
            existing = next((r for r in rows if r["id"] == ident), None)
    else:
        target, expected, widening, extra = _grant_action_scope(root, args, host, actor, raw)
        ident = "grant-" + digest([actor, action, expected, request_sha, dt.date.today().isoformat()])
        with read_guard(root):
            inputs = snapshot_inputs(root)
            rows = load_jsonl(root / GRANTS_PATH)
            existing = next((r for r in rows if r["id"] == ident), None)
    if repository_action and _repository_caller(root, args.cwd) != caller:
        raise KnowledgeHubError("ROUTE_CONFLICT")
    if existing:
        if existing.get("status") != "active":
            raise KnowledgeHubError("AUTHORIZATION_REQUIRED")
        return {"status": "ALREADY_GRANTED", "persisted": True, "authorization_id": ident, "expected_hash": expected}
    row = {"id": ident, "actor": actor, "action": action, "subject_ref": target, "expected_hash": expected,
           "status": "active", "expires_at": dt.date.today().isoformat(),
           "visibility_change": widening, "request_sha256": request_sha, "intake_attestation_sha256": attestation, **extra}
    transaction = RepositoryTransaction(root, expected_inputs=inputs)
    transaction.add_text(GRANTS_PATH, encode_jsonl(rows + [row]))
    if repository_action and _repository_caller(root, args.cwd) != caller:
        raise KnowledgeHubError("ROUTE_CONFLICT")
    result = transaction.apply().to_dict() if args.apply else transaction.plan()
    return {"status": "GRANTED" if args.apply else "PLANNED", "persisted": args.apply,
            "authorization_id": ident, "expected_hash": expected, "transaction": result}
