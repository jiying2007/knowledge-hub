import hashlib
import json
import subprocess
from argparse import Namespace

from test_provider_subjects import subject_root
from tools.codex_assets.knowledge_hub import provider_workspace_workflow
from tools.codex_assets.knowledge_hub.common import KnowledgeHubError
from tools.codex_assets.knowledge_hub.provider_cli import main
from tools.codex_assets.knowledge_hub.provider_subjects import GRANTS_PATH, OPERATIONS_PATH
from tools.codex_assets.knowledge_hub.schemas import validate_instance


def checkout_request(tmp_path):
    root, source, _ = subject_root(tmp_path)
    checkout = tmp_path / "checkout"
    git = checkout / ".git"
    git.mkdir(parents=True)
    remote = "https://github.com/example/pipeline.git"
    (git / "config").write_text(f'[remote "origin"]\n url = {remote}\n')
    declaration = tmp_path / "request.md"
    declaration.write_text(f"登记 pipeline 工作区 {checkout}\n")
    args = ["register", "--connect", "--root", str(root), "--project", "pipeline", "--name", "pipeline",
            "--cwd", str(checkout), "--declaration-file", str(declaration),
            "--repository-id", "pipeline", "--remote-url", remote]
    return root, source, checkout, args


def mock_verifier(monkeypatch, verified):
    monkeypatch.setenv("CODEX_THREAD_ID", "00000000-0000-0000-0000-000000000001")
    original = subprocess.run

    def verify(command, **kwargs):
        if "verify-request" not in command:
            return original(command, **kwargs)
        from pathlib import Path
        request = Path(command[-1]).read_bytes()
        response = {"schema_version": "codex-request-verification/v1",
                    "thread_id": command[command.index("--thread-id") + 1],
                    "status": "VERIFIED" if verified else "UNVERIFIED", "read_only": True,
                    "user_message_verified": verified, "request_sha256": hashlib.sha256(request).hexdigest(),
                    "attestation_sha256": "a" * 64}
        return Namespace(returncode=0 if verified else 2, stdout=json.dumps(response))

    monkeypatch.setattr(subprocess, "run", verify)


def test_unattested_declaration_stops_connection_before_any_grant(tmp_path, monkeypatch, capsys):
    root, _, checkout, args = checkout_request(tmp_path)
    mock_verifier(monkeypatch, False)
    assert main(args + ["--apply"]) == 2
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert result["reason_codes"] == ["DECLARATION_UNATTESTED"]
    assert result["diagnostics"][0]["issue"] == "request-not-attested"
    assert result["write_performed"] is False and not (root / GRANTS_PATH).exists()
    assert str(checkout) not in raw
    assert validate_instance(root, "provider-operation-receipt-v4", result)["status"] == "pass"


def test_connect_can_resume_and_strict_archive_rejects_wrong_checkout(tmp_path, monkeypatch, capsys):
    root, source, checkout, args = checkout_request(tmp_path)
    mock_verifier(monkeypatch, True)
    assert main(args + ["--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["status"] == "PLANNED" and plan["persisted"] is False
    assert not (root / GRANTS_PATH).exists()

    original = provider_workspace_workflow.bind_workspace

    def fail_bind(*args, **kwargs):
        raise KnowledgeHubError("STALE_GENERATION")

    monkeypatch.setattr(provider_workspace_workflow, "bind_workspace", fail_bind)
    assert main(args + ["--apply"]) == 2
    partial = json.loads(capsys.readouterr().out)
    assert partial["status"] == "BLOCKED" and partial["failed_step"] == "workspace"
    assert partial["write_performed"] and not partial["persisted"]
    assert partial["steps"] == [{"step": "project", "status": "REGISTERED", "persisted": True}]

    monkeypatch.setattr(provider_workspace_workflow, "bind_workspace", original)
    name_at = args.index("--name")
    resumed_args = args[:name_at] + args[name_at + 2:]
    assert main(resumed_args + ["--apply"]) == 0
    connected = json.loads(capsys.readouterr().out)
    assert connected["status"] == "CONNECTED" and connected["persisted"] is True
    assert [row["status"] for row in connected["steps"]] == ["VERIFIED", "BOUND", "REGISTERED"]
    assert main(args + ["--apply"]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["persisted"] and not replay["write_performed"]

    archive = ["archive", "--root", str(root), "--require-workspace", "--subject", "project:pipeline",
               "--source", str(source), "--kind", "validation", "--sanitized"]
    assert main(archive + ["--cwd", str(tmp_path), "--apply"]) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["reason_codes"] == ["WORKSPACE_UNBOUND"]
    assert blocked["diagnostics"][0]["expected_project"] == "pipeline"
    assert not (root / OPERATIONS_PATH).exists()

    match = [*archive, "--cwd", str(checkout)]
    assert main(match + ["--dry-run"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["status"] == "PLANNED" and not planned["persisted"]
    assert main(match + ["--apply", "--expected-content-sha256", planned["content_sha256"]]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["status"] == "ARCHIVED" and saved["persisted"]


def test_connected_project_mismatch_reports_both_projects(tmp_path, monkeypatch, capsys):
    root, source, checkout, _ = checkout_request(tmp_path)
    from tools.codex_assets.knowledge_hub import provider_onboarding
    monkeypatch.setattr(provider_onboarding, "resolve_workspace", lambda *args: {
        "state": "resolved", "subject_ref": {"type": "project", "id": "other"}, "reason_codes": []})
    assert main(["archive", "--root", str(root), "--require-workspace", "--cwd", str(checkout),
                 "--subject", "project:pipeline", "--source", str(source), "--sanitized"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["reason_codes"] == ["ROUTE_CONFLICT"]
    diagnostic = result["diagnostics"][0]
    assert diagnostic["expected_project"] == "pipeline" and diagnostic["resolved_project"] == "other"
    assert validate_instance(root, "provider-operation-receipt-v4", result)["status"] == "pass"
