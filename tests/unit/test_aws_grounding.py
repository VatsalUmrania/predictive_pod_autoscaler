"""Grounding tests for the AWS log-monitor context pipeline.

These tests cover the deterministic pieces that stop the LLM from inventing
resource names: placeholder rejection, environment cross-checks, environment
rendering, and code-context rendering.
"""

from __future__ import annotations

import base64
import gzip
import json
import types

import pytest

pytest.importorskip("boto3")

from aws.tools.aws_executor import validate_commands
from aws.tools.code_reader import extract_referenced_files, render_code_context
from aws.tools.environment_context import render_environment_context

TABLE = "nexus-ai-agent-sample-table"
FUNCTION = "nexus-ai-agent-sample-app"
ROLE = "nexus-ai-agent-sample-app-role"


def _environment(table_exists: bool = False) -> dict:
    tables = []
    if table_exists:
        tables.append(
            {
                "name": TABLE,
                "billing_mode": "PROVISIONED",
                "keys": ["pk (HASH)"],
            }
        )
    return {
        "function_name": FUNCTION,
        "region": "ap-south-1",
        "account_id": "123456789012",
        "captured_at": "2026-01-01T00:00:00+00:00",
        "lambda": {
            "function_name": FUNCTION,
            "runtime": "python3.12",
            "handler": "handler.handler",
            "timeout_seconds": 5,
            "memory_mb": 128,
            "role_name": ROLE,
            "role_arn": f"arn:aws:iam::123456789012:role/{ROLE}",
            "last_modified": "2026-01-01T00:00:00.000+0000",
            "env_vars": {
                "DEFAULT_REGION": "ap-south-1",
                "DYNAMODB_TABLE_NAME": TABLE,
                "SQS_QUEUE_URL": (
                    "https://sqs.ap-south-1.amazonaws.com/123456789012/"
                    "nexus-ai-agent-sample-queue"
                ),
                "SLACK_WEBHOOK_URL": "<redacted>",
            },
        },
        "dynamodb_tables": tables,
        "sqs_queues": [
            {
                "url": (
                    "https://sqs.ap-south-1.amazonaws.com/123456789012/"
                    "nexus-ai-agent-sample-queue"
                ),
                "name": "nexus-ai-agent-sample-queue",
            }
        ],
        "iam_role": {
            "role_name": ROLE,
            "role_arn": f"arn:aws:iam::123456789012:role/{ROLE}",
            "inline_policies": {
                "nexus-ai-agent-sample-app-policy": [
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                ]
            },
            "attached_policies": [],
        },
        "expected_resources": {
            "dynamodb_tables": [{"env_var": "DYNAMODB_TABLE_NAME", "name": TABLE}],
            "sqs_queues": [
                {
                    "env_var": "SQS_QUEUE_URL",
                    "value": (
                        "https://sqs.ap-south-1.amazonaws.com/123456789012/"
                        "nexus-ai-agent-sample-queue"
                    ),
                }
            ],
            "s3_buckets": [],
            "sns_topics": [],
        },
        "errors": [],
    }


def _create_table(table_name: str) -> dict:
    return {
        "service": "dynamodb",
        "method": "create_table",
        "description": f"Create table {table_name}",
        "risk": "low",
        "params": {
            "TableName": table_name,
            "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
            "AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"}],
        },
    }


def test_placeholder_table_name_is_rejected():
    valid, reason = validate_commands([_create_table("your_table_name")], _environment())

    assert valid is False
    assert "placeholder" in reason.lower()
    assert "your_table_name" in reason


def test_enter_your_table_name_is_rejected():
    valid, reason = validate_commands(
        [_create_table("enter_your_table_name")], _environment()
    )

    assert valid is False
    assert "placeholder" in reason.lower()


def test_invented_table_name_is_rejected_against_configured_env_var():
    valid, reason = validate_commands([_create_table("invented_table")], _environment())

    assert valid is False
    assert TABLE in reason
    assert "configured table" in reason.lower()


def test_configured_missing_table_is_allowed():
    valid, reason = validate_commands([_create_table(TABLE)], _environment(table_exists=False))

    assert valid is True, reason


def test_recreating_an_existing_table_is_rejected():
    valid, reason = validate_commands([_create_table(TABLE)], _environment(table_exists=True))

    assert valid is False
    assert "already exists" in reason.lower()


def test_create_table_key_schema_must_match_attribute_definitions():
    command = _create_table(TABLE)
    command["params"]["KeySchema"].append({"AttributeName": "sk", "KeyType": "RANGE"})

    valid, reason = validate_commands([command], _environment())

    assert valid is False
    assert "sk" in reason


def test_wrong_function_name_is_rejected():
    command = {
        "service": "lambda",
        "method": "update_function_configuration",
        "description": "Raise timeout",
        "params": {"FunctionName": "some-other-function", "Timeout": 30},
    }

    valid, reason = validate_commands([command], _environment())

    assert valid is False
    assert FUNCTION in reason


def test_wrong_role_name_is_rejected():
    command = {
        "service": "iam",
        "method": "put_role_policy",
        "description": "Grant DynamoDB access",
        "params": {
            "RoleName": "some-other-role",
            "PolicyName": "auto-fix",
            "PolicyDocument": '{"Version":"2012-10-17","Statement":[]}',
        },
    }

    valid, reason = validate_commands([command], _environment())

    assert valid is False
    assert ROLE in reason


def test_placeholder_in_lambda_env_var_is_rejected():
    command = {
        "service": "lambda",
        "method": "update_function_configuration",
        "description": "Point the app at a table",
        "params": {
            "FunctionName": FUNCTION,
            "Environment": {
                "Variables": {
                    "DYNAMODB_TABLE_NAME": "your_table_name",
                    "SQS_QUEUE_URL": "__PRESERVE__",
                }
            },
        },
    }

    valid, reason = validate_commands([command], _environment())

    assert valid is False
    assert "DYNAMODB_TABLE_NAME" in reason


def test_environment_render_contains_live_values_and_grounding_rules():
    text = render_environment_context(_environment())

    assert TABLE in text
    assert "DYNAMODB_TABLE_NAME" in text
    assert "<redacted>" in text
    assert "GROUNDING RULES" in text
    assert "your_table_name" in text


def test_code_context_renders_line_numbers_and_truncates():
    ctx = {
        "source": "local",
        "handler": "handler.handler",
        "files": {"handler.py": "def handler(event, context):\n    return 1\n"},
    }

    text = render_code_context(ctx, max_chars=500)

    assert "handler.py" in text
    assert "1 | def handler" in text
    assert "source: local" in text


def test_extract_referenced_files_from_traceback():
    lines = [
        'Traceback (most recent call last):\n  File "/var/task/handler.py", line 38, in _fail_error',
        "ValueError: SAMPLE_APP: Intentional error",
    ]

    assert extract_referenced_files(lines) == ["handler.py"]


def _run_monitor(
    monkeypatch,
    analysis: dict,
    code_analysis: dict | None,
) -> tuple[dict, dict]:
    """Invoke aws.log_monitor.handler with stubbed AWS/Bedrock/Slack."""
    import aws.log_monitor as monitor

    cfg = types.SimpleNamespace(
        environment_context_enabled=True,
        environment_context_max_chars=8000,
        code_context_enabled=code_analysis is not None,
        code_context_max_files=6,
        code_context_max_chars=24000,
        bedrock_model="test-model",
        aws_region="ap-south-1",
    )

    class FakeConfig:
        @classmethod
        def load(cls):
            return cfg

    captured: dict = {}

    monkeypatch.setattr(monitor, "AgentConfig", FakeConfig)
    monkeypatch.setattr(monitor, "build_environment_context", lambda *a, **k: _environment())
    monkeypatch.setattr(monitor, "analyze_logs", lambda *a, **k: dict(analysis))
    monkeypatch.setattr(
        monitor,
        "get_code_context",
        lambda *a, **k: {
            "source": "local",
            "handler": "handler.handler",
            "files": {"handler.py": "def handler(event, context):\n    return 1\n"},
            "error": None,
        },
    )
    monkeypatch.setattr(
        monitor, "analyze_code", lambda *a, **k: dict(code_analysis or {})
    )

    def fake_create_approval(**kwargs):
        captured["approval"] = kwargs
        return "approval-123"

    def fake_send(**kwargs):
        captured["slack"] = kwargs
        return True

    monkeypatch.setattr(monitor, "create_approval", fake_create_approval)
    monkeypatch.setattr(monitor, "send_log_error_alert", fake_send)

    payload = {
        "logGroup": f"/aws/lambda/{FUNCTION}",
        "logStream": "stream",
        "logEvents": [{"message": "ResourceNotFoundException: table not found"}],
    }
    event = {
        "awslogs": {
            "data": base64.b64encode(
                gzip.compress(json.dumps(payload).encode())
            ).decode()
        }
    }

    return monitor.handler(event, None), captured


def _missing_table_analysis(**overrides) -> dict:
    analysis = {
        "action": "alert_only",
        "confidence": 0.4,
        "suggested_commands": [],
        "error_types": ["ResourceNotFoundException"],
        "root_cause": "DynamoDB table not found",
        "params": {},
    }
    analysis.update(overrides)
    return analysis


def _missing_table_code_analysis(**overrides) -> dict:
    code_analysis = {
        "diagnosis": "handler.py reads DYNAMODB_TABLE_NAME and that table is missing.",
        "confidence": 0.9,
        "needs_code_change": False,
        "faulty_file": "handler.py",
        "faulty_function": "_fail_throttle",
        "faulty_lines": "78-95",
        "code_fix": None,
        "infra_fix_commands": [_create_table(TABLE)],
        "how_to_fix": "Create the configured table.",
    }
    code_analysis.update(overrides)
    return code_analysis


def test_log_monitor_adopts_grounded_code_agent_commands(monkeypatch):
    """End-to-end routing: env + code agent → exact create_table approval."""
    result, captured = _run_monitor(
        monkeypatch, _missing_table_analysis(), _missing_table_code_analysis()
    )

    assert result["status"] == "ok"
    assert result["approval_id"] == "approval-123"
    assert result["needs_code_change"] is False

    approved_commands = captured["approval"]["commands"]
    assert approved_commands[0]["params"]["TableName"] == TABLE
    assert captured["slack"]["analysis"]["code_analysis"]["faulty_file"] == "handler.py"


def test_placeholder_command_never_reaches_approval(monkeypatch):
    """A placeholder primary command is dropped; no approval is stored."""
    analysis = _missing_table_analysis(
        suggested_commands=[_create_table("enter_your_table_name")]
    )

    result, captured = _run_monitor(monkeypatch, analysis, None)

    assert result["status"] == "ok"
    assert result["approval_id"] is None
    assert "approval" not in captured
    # The alert still goes out, without the unusable command.
    assert captured["slack"]["suggested_commands"] == []


def test_slack_alert_clips_oversized_blocks(monkeypatch):
    """Slack rejects sections >3000 chars / fields >2000 with HTTP 400."""
    from aws.tools import slack

    captured: dict = {}

    def fake_post(url, payload):
        captured.update(payload)
        return True

    monkeypatch.setattr(slack, "_post_to_slack", fake_post)

    huge = "x" * 12000
    analysis = {
        "severity": "High",
        "root_cause": huge,
        "what_it_means": huge,
        "how_to_fix": huge,
        "error_types": ["ResourceNotFoundException"],
        "confidence": 0.9,
        "action": "alert_only",
        "code_analysis": {
            "diagnosis": huge,
            "needs_code_change": True,
            "faulty_file": "handler.py",
            "code_fix": {"file": "handler.py", "diff": huge, "explanation": huge},
        },
    }

    ok = slack.send_log_error_alert(
        function_name=FUNCTION,
        log_group=f"/aws/lambda/{FUNCTION}",
        error_lines=["e" * 5000] * 10,
        analysis=analysis,
        approval_id="approval-1",
        suggested_commands=[_create_table(TABLE)],
        api_base_url="https://example.test",
        webhook_url="https://hooks.example.test/services/T/B/X",
    )

    assert ok is True
    assert captured["text"]
    for attachment in captured["attachments"]:
        # Slack returns 400 "invalid_attachments" when legacy attachment
        # fields are mixed with `blocks` in the same attachment.
        assert set(attachment) <= {"color", "fallback", "blocks"}
        for block in attachment.get("blocks", []):
            if "text" in block:
                assert len(block["text"]["text"]) <= 3000
            for field in block.get("fields", []):
                assert len(field["text"]) <= 2000


def test_slack_alert_includes_approve_reject_buttons(monkeypatch):
    """Approval alerts must carry interactive buttons, not curl instructions."""
    from aws.tools import slack

    monkeypatch.setattr(slack, "_SLACK_INTERACTIVE_URL", "https://agent.example.test")
    monkeypatch.setattr(slack, "_SLACK_SIGNING_SECRET", "test-signing-secret")
    captured: dict = {}

    def fake_post(url, payload):
        captured.update(payload)
        return True

    monkeypatch.setattr(slack, "_post_to_slack", fake_post)

    ok = slack.send_log_error_alert(
        function_name=FUNCTION,
        log_group=f"/aws/lambda/{FUNCTION}",
        error_lines=["ResourceNotFoundException"],
        analysis={"severity": "High", "root_cause": "table missing"},
        approval_id="approval-1",
        suggested_commands=[_create_table(TABLE)],
        api_base_url="https://agent.example.test",
        webhook_url="https://hooks.example.test/services/T/B/X",
    )

    assert ok is True
    blocks = captured["attachments"][0]["blocks"]
    actions = [block for block in blocks if block.get("type") == "actions"]
    assert len(actions) == 1

    elements = actions[0]["elements"]
    assert [element["action_id"] for element in elements] == [
        "nexus_approve",
        "nexus_reject",
    ]
    assert all(element["value"] == "approval-1" for element in elements)
    assert "curl -X POST" not in __import__("json").dumps(blocks)


def test_slack_alert_falls_back_to_curl_without_interactive_url(monkeypatch):
    """Without SLACK_INTERACTIVE_URL, send valid curl instructions."""
    from aws.tools import slack

    monkeypatch.setattr(slack, "_SLACK_INTERACTIVE_URL", "")
    monkeypatch.setattr(slack, "_SLACK_SIGNING_SECRET", "")
    captured: dict = {}

    def fake_post(url, payload):
        captured.update(payload)
        return True

    monkeypatch.setattr(slack, "_post_to_slack", fake_post)

    slack.send_log_error_alert(
        function_name=FUNCTION,
        log_group=f"/aws/lambda/{FUNCTION}",
        error_lines=["ResourceNotFoundException"],
        analysis={"severity": "High", "root_cause": "table missing"},
        approval_id="approval-1",
        suggested_commands=[_create_table(TABLE)],
        api_base_url="https://agent.example.test",
        webhook_url="https://hooks.example.test/services/T/B/X",
    )

    blocks = captured["attachments"][0]["blocks"]
    context = [block for block in blocks if block.get("type") == "context"]
    assert any("curl -X POST" in element["text"] for block in context for element in block["elements"])
    assert not any(block.get("type") == "actions" for block in blocks)


def test_post_to_slack_logs_slack_error_body(monkeypatch, caplog):
    """CloudWatch must show Slack's concrete error (e.g. invalid_blocks)."""
    import io
    import urllib.error

    from aws.tools import slack

    def boom(*args, **kwargs):
        raise urllib.error.HTTPError(
            "https://hooks.example.test",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"ok":false,"error":"invalid_blocks"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", boom)

    with caplog.at_level("ERROR"):
        assert slack._post_to_slack("https://hooks.example.test", {"text": "hi"}) is False

    assert "invalid_blocks" in caplog.text


def test_slack_code_analysis_section_includes_location_and_diff():
    from aws.tools import slack

    code_analysis = _missing_table_code_analysis(
        needs_code_change=True,
        code_fix={
            "file": "handler.py",
            "explanation": "Read the key the table is actually created with.",
            "diff": "--- a/handler.py\n+++ b/handler.py\n@@ -1 +1 @@\n-Key={'pk': 'x'}\n+Key={'pk': 'test'}",
        },
        infra_fix_commands=[],
    )

    section = slack._code_analysis_section(code_analysis)
    text = section["text"]["text"]

    assert "Code Analysis" in text
    assert "`handler.py`" in text
    assert "lines 78-95" in text
    assert "Code change required:* yes" in text
    assert "```diff" in text
    assert "developer review required" in text
