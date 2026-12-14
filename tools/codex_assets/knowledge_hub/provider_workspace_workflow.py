"""Compose the existing exact grants and writes for a project workspace."""

from argparse import Namespace
from pathlib import Path

from .common import KnowledgeHubError, project_rows, read_utf8_bounded, repository_rows, route_rows
from .context_support import find_git_config, remote_urls_from_config
from .provider_grants import attested_request, issue_grant, require_declared_binding
from .provider_onboarding import bind_workspace, binding_rows, register_project, resolve_workspace, workspace_rows
from .provider_repositories import _registration_remote, registration
from .provider_subjects import ProviderDiagnostic, digest, policy, principal, read_guard, subject
from .store import WriteConflict


def require_project_workspace(cwd, target, origin):
    if target["type"] != "project":
        raise ProviderDiagnostic("ARCHIVE_SUBJECT_REQUIRED", "--subject", "project-subject-required")
    actual = origin["subject_ref"]
    if origin["state"] == "resolved" and actual == target:
        return
    details = {"expected_project": target["id"], "cwd_sha256": digest(str(Path(cwd).expanduser().resolve()))}
    if actual and actual["type"] == "project":
        details["resolved_project"] = subject(actual)["id"]
    if origin["state"] == "conflict" or actual:
        raise ProviderDiagnostic("ROUTE_CONFLICT", "--cwd", "workspace-project-mismatch", **details)
    raise ProviderDiagnostic(origin["reason_codes"][0], "--cwd", "workspace-unresolved", **details)


def _preflight(root, args, target, workspace):
    directory = Path(args.cwd).expanduser().resolve()
    if not directory.is_dir():
        raise KnowledgeHubError("WORKSPACE_MISSING")
    origin = resolve_workspace(root, args.cwd)
    if origin["state"] == "conflict" or origin["subject_ref"] not in (None, target):
        require_project_workspace(args.cwd, target, origin)
    workspaces = [row for row in workspace_rows(root) if row["workspace_ref"] == workspace]
    if workspaces and workspaces[0]["subject_ref"] != target:
        raise KnowledgeHubError("ROUTE_CONFLICT")
    binding = next((row for row in binding_rows(root) if row["path"] == str(directory)), None)
    if binding and (binding["subject_ref"] != target or binding["workspace_ref"] != workspace):
        raise KnowledgeHubError("ROUTE_CONFLICT")
    routes = route_rows(root)
    repository_ready = False
    if args.repository_id:
        remote = _registration_remote(args.repository_id, args.remote_url)
        config, git_root = find_git_config(args.cwd)
        if git_root != directory or not any(row["remote_key"] == remote for row in remote_urls_from_config(config)):
            raise KnowledgeHubError("ROUTE_CONFLICT")
        matches = [row for row in repository_rows(root) if row["repo_id"] == args.repository_id or row.get("remote_key") == remote]
        if matches and (len(matches) != 1 or any(matches[0].get(key) != value for key, value in {
                "repo_id": args.repository_id, "remote_key": remote, "project_id": args.project, "status": "registered"}.items())):
            raise KnowledgeHubError("ROUTE_CONFLICT")
        refs = [row["project_id"] for row in routes if args.repository_id in row.get("repo_refs", [])]
        if any(project != args.project for project in refs):
            raise KnowledgeHubError("ROUTE_CONFLICT")
        repository_ready = bool(matches and refs == [args.project])
    projects = [row for row in project_rows(root) if row["id"] == args.project]
    declared = bool(len(projects) == 1 and (not args.name or projects[0]["name"] == args.name) and workspaces
                    and any(row["project_id"] == args.project for row in routes))
    if (projects or workspaces) and not declared:
        raise KnowledgeHubError("ROUTE_CONFLICT")
    return declared, binding, origin.get("binding") == binding and binding is not None, repository_ready


def connect_workspace(root, args):
    if (args.authorization_id or not Path(args.cwd).expanduser().is_absolute()
            or bool(args.repository_id) != bool(args.remote_url)):
        raise KnowledgeHubError("SCHEMA_INVALID")
    target = subject("project:" + args.project)
    workspace = "workspace://" + args.project
    raw = read_utf8_bounded(Path(args.declaration_file), 131072, "actual user request")
    require_declared_binding(raw, args.project, args.cwd)
    attested_request(raw, args.declaration_file)
    principal(root)
    if not {"register", "bind"} <= set(policy(root)["actions"]):
        raise KnowledgeHubError("POLICY_DENIED")
    with read_guard(root):
        registered, binding, bound, repository_ready = _preflight(root, args, target, workspace)
    if not registered:
        register_project(root, args.project, args.name, args.declaration_file)
    result = {"schema_version": "knowledge-provider.workspace-connection/v1", "status": "PLANNED",
              "persisted": False, "write_performed": False, "read_only": True,
              "subject_ref": target, "workspace_ref": workspace, "steps": []}
    generation = binding["generation"] if binding else 0
    workflows = [
        ("project", registered, "register", {}, lambda auth: register_project(
            root, args.project, args.name, args.declaration_file, auth, True)),
        ("workspace", bound, "bind", {"workspace": workspace, "path": args.cwd, "expected_generation": generation},
         lambda auth: bind_workspace(root, workspace, args.cwd, expected_generation=generation,
                                     authorization_id=auth, apply=True)),
    ]
    if args.repository_id:
        workflows.append(("repository", repository_ready, "register", {"repository_id": args.repository_id,
                          "remote_url": args.remote_url, "name": ""}, lambda auth: registration(
                              root, args.project, args.repository_id, args.remote_url, auth, True)))
    for step, ready, action, options, apply in workflows:
        if ready or not args.apply:
            result["steps"].append({"step": step, "status": "VERIFIED" if ready else "PLANNED", "persisted": ready})
            continue
        try:
            grant_args = Namespace(**{**vars(args), "grant_action": action, "repository_id": "", "remote_url": "", **options})
            grant = issue_grant(root, grant_args)
            result["write_performed"] |= grant["status"] == "GRANTED"
            receipt = apply(grant["authorization_id"])
            if receipt.get("persisted") is not True:
                raise KnowledgeHubError("PERSISTENCE_UNCERTAIN")
            result["write_performed"] |= not receipt["status"].startswith("ALREADY_")
            result["steps"].append({"step": step, "status": receipt["status"], "persisted": True})
        except (KnowledgeHubError, OSError) as exc:
            return _connection_failure(result, step, exc)
    if args.apply:
        try:
            with read_guard(root):
                require_project_workspace(args.cwd, target, resolve_workspace(root, args.cwd))
                registered, _, bound, repository_ready = _preflight(root, args, target, workspace)
                if not (registered and bound and (repository_ready or not args.repository_id)):
                    raise KnowledgeHubError("ROUTE_CONFLICT")
        except (KnowledgeHubError, OSError) as exc:
            return _connection_failure(result, "verify-route", exc)
        result.update(status="CONNECTED", persisted=True)
    result["read_only"] = not result["write_performed"]
    return result


def _connection_failure(result, step, exc):
    import re
    unknown = isinstance(exc, OSError)
    reason = "PERSISTENCE_UNCERTAIN" if unknown else "WRITE_CONFLICT" if isinstance(exc, WriteConflict) else str(exc)
    if re.fullmatch(r"[A-Z][A-Z_]{1,80}", reason) is None:
        reason = "SCHEMA_INVALID"
    result.update(status="UNKNOWN" if unknown else "BLOCKED", failed_step=step, reason_codes=[reason],
                  read_only=not result["write_performed"] and not unknown)
    if unknown:
        result.update(persisted=None, write_performed=None)
    if isinstance(exc, ProviderDiagnostic):
        result["diagnostics"] = [exc.diagnostic]
    return result
