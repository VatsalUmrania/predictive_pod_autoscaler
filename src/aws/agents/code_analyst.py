"""
Code Analyst Agent
==================
A second Bedrock reasoning pass that reads the failing Lambda's source code
(and the live environment snapshot) to answer the questions a log-only pass
cannot:

  - which file/function/line actually raised this error?
  - is this a configuration/infra issue or a real code bug?
  - if it is a code bug, what is the minimal patch?
  - if it is infra, what exact boto3 call fixes it (using real resource names)?

The agent never executes anything. Its output is attached to the primary log
analysis and rendered in Slack. Code patches are proposals for a developer to
review and deploy — they are deliberately not auto-applied.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import boto3

from aws.config import AgentConfig
from aws.tools.code_reader import get_code_context, render_code_context
from aws.tools.environment_context import render_environment_context

logger = logging.getLogger(__name__)

_SAFE_DEFAULT: dict[str, Any] = {
    "diagnosis": "Code analysis unavailable — no source code could be reviewed.",
    "confidence": 0.0,
    "needs_code_change": False,
    "faulty_file": None,
    "faulty_function": None,
    "faulty_lines": None,
    "code_fix": None,
    "infra_fix_commands": [],
    "how_to_fix": "Review the source code and raw logs manually.",
}

_SYSTEM_PROMPT = """\
You are a Senior AWS DevOps Engineer doing a code-level root cause analysis.
You receive:
  1. LIVE ENVIRONMENT CONTEXT — the real resources (table names, queues,
     IAM role, env var values) of the target account.
  2. LAMBDA SOURCE CODE — the deployed source files of the failing function.
  3. Raw CloudWatch error lines, including the traceback when present.

Your job is to connect the runtime error to the source code and decide how to
fix it.

## Rules

1. Read the traceback first. Use the exact file/function/line it names.
2. Only reference files that were provided. Never invent a path.
3. Ground every resource name in LIVE ENVIRONMENT CONTEXT. If the code reads a
   table name from `DYNAMODB_TABLE_NAME`, use the live value of that variable.
4. Never output placeholder identifiers such as your_table_name,
   enter_your_table_name, my_table, example_table, <placeholder>, or
   ${placeholder}. If a required value is missing, omit the command and say
   what must be supplied.
5. Decide the fix type:
   - Configuration/infra problem (missing table, queue, IAM permission, env var,
     timeout, memory) → set needs_code_change=false and put exact boto3 calls in
     infra_fix_commands.
   - Application bug (bad logic, wrong key, unhandled exception, wrong SDK call)
     → set needs_code_change=true and provide a minimal unified diff.
   - Both may be true; in that case provide both.
6. A unified diff must apply cleanly to the code as shown. The source is
   printed with `NNNN |` line-number prefixes for reference — those prefixes
   are NOT part of the file. Do not copy them into the diff. Include 3 lines of
   context around each hunk and use standard `---` / `+++` / `@@` headers.
7. If the logs are from an intentional test failure (for example the sample app
   deliberately raising ValueError), say so plainly and do not propose a fix
   that disables the test endpoint unless the user asked for that.
8. Plain technical prose. No emojis, no filler.

## Output format — respond ONLY with valid JSON

{
  "diagnosis": "one short paragraph connecting the traceback to the code and environment",
  "confidence": 0.0,
  "needs_code_change": true,
  "faulty_file": "handler.py",
  "faulty_function": "_fail_throttle",
  "faulty_lines": "86-97",
  "code_fix": {
    "file": "handler.py",
    "explanation": "why this change fixes the error",
    "diff": "--- a/handler.py\\n+++ b/handler.py\\n@@ -86,7 +86,7 @@\\n ..."
  },
  "infra_fix_commands": [
    {
      "service": "dynamodb",
      "method": "create_table",
      "params": {
        "TableName": "replace-with-live-env-var-value",
        "BillingMode": "PAY_PER_REQUEST",
        "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
        "AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"}]
      },
      "description": "Create the missing table using the exact name the app reads",
      "risk": "low"
    }
  ],
  "how_to_fix": "numbered steps"
}

Allowed boto3 services/methods for infra_fix_commands:
  iam: put_role_policy, attach_role_policy
  lambda: update_function_configuration, put_function_concurrency, update_alias,
          update_function_event_invoke_config
  sqs: create_queue, set_queue_attributes, get_queue_url
  dynamodb: create_table, update_table
  ssm: put_parameter
  cloudwatch: put_metric_alarm
Never suggest delete_*, terminate_*, remove_*, stop_* operations.

`code_fix` must be null when needs_code_change is false.
`infra_fix_commands` must be [] when no infrastructure change is needed.

Confidence guide:
  0.9+  traceback and source line unambiguously show the fault
  0.7-0.9  strong evidence with minor uncertainty
  <0.7  limited evidence — state what is missing
"""


def analyze_code(
    function_name: str,
    log_group: str,
    log_lines: list[str],
    region: str = "us-east-1",
    environment: dict[str, Any] | None = None,
    code_context: dict[str, Any] | None = None,
    cfg: AgentConfig | None = None,
) -> dict[str, Any]:
    """
    Run the code-reading analysis pass.

    Args:
        function_name: Lambda function name.
        log_group:     CloudWatch log group the errors came from.
        log_lines:     Raw error lines (tracebacks included when available).
        region:        AWS region.
        environment:   Snapshot from build_environment_context().
        code_context:  Result from get_code_context(); fetched when omitted.
        cfg:           AgentConfig (loaded from env if None).

    Returns:
        Structured dict matching _SAFE_DEFAULT plus the fields above.
        Returns _SAFE_DEFAULT when the model or source code is unavailable.
    """
    cfg = cfg or AgentConfig.load()

    if code_context is None:
        ctx = get_code_context(function_name, region=region)
    else:
        ctx = code_context

    code_block = render_code_context(ctx, max_chars=cfg.code_context_max_chars)
    if not code_block:
        reason = (ctx or {}).get("error") or "no source files were returned"
        logger.warning("[CodeAnalyst] No source code available for %s: %s", function_name, reason)
        return {
            **_SAFE_DEFAULT,
            "diagnosis": f"Source code could not be read for {function_name} ({reason}).",
        }

    env_block = render_environment_context(environment, max_chars=cfg.environment_context_max_chars)
    user_message = _build_prompt(
        function_name=function_name,
        log_group=log_group,
        log_lines=log_lines,
        region=region,
        environment_block=env_block,
        code_block=code_block,
    )

    logger.info(
        "[CodeAnalyst] Analyzing %s with %d log line(s), %d source file(s)",
        function_name,
        len(log_lines),
        len((ctx or {}).get("files", {})),
    )

    try:
        bedrock = boto3.client("bedrock-runtime", region_name=cfg.aws_region)
        response = bedrock.converse(
            modelId=cfg.bedrock_model,
            system=[{"text": _SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": [{"text": user_message}]}],
            inferenceConfig={"maxTokens": 3000},
        )
        raw = response["output"]["message"]["content"][0]["text"].strip()
        return _parse(raw)
    except Exception as exc:
        logger.error("[CodeAnalyst] Bedrock call failed: %s", exc)
        return {**_SAFE_DEFAULT, "diagnosis": f"Code analysis failed: {exc}"}


# ── Prompt builder ────────────────────────────────────────────────────────────


def _build_prompt(
    function_name: str,
    log_group: str,
    log_lines: list[str],
    region: str,
    environment_block: str,
    code_block: str,
) -> str:
    lines = [
        f"## Lambda Function: `{function_name}`",
        f"## Log Group: `{log_group}`",
        f"## Region: `{region}`",
        f"## Error Count: {len(log_lines)}",
        "",
    ]
    if environment_block:
        lines += [environment_block, ""]
    lines += [code_block, ""]

    lines.append("## Raw Error Log Lines:")
    lines.append("```")
    for line in log_lines[:50]:
        lines.append(line[:800])
    lines.append("```")
    lines.append("")
    lines.append(
        "Connect the error to the source code above. Identify the exact fault, "
        "decide whether the fix is a code change or an infrastructure change, "
        "and produce the grounded JSON response."
    )
    return "\n".join(lines)


# ── JSON parser ───────────────────────────────────────────────────────────────


def _parse(raw: str) -> dict[str, Any]:
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.MULTILINE)
    text = re.sub(r"\s*```$", "", text.strip(), flags=re.MULTILINE)
    try:
        data = json.loads(text.strip())
    except json.JSONDecodeError as exc:
        logger.warning("[CodeAnalyst] JSON parse failed: %s — raw: %s", exc, raw[:300])
        return _SAFE_DEFAULT.copy()

    if not isinstance(data, dict):
        return _SAFE_DEFAULT.copy()

    data.setdefault("diagnosis", "")
    data.setdefault("needs_code_change", False)
    data.setdefault("faulty_file", None)
    data.setdefault("faulty_function", None)
    data.setdefault("faulty_lines", None)
    data.setdefault("code_fix", None)
    data.setdefault("infra_fix_commands", [])
    data.setdefault("how_to_fix", "")

    try:
        data["confidence"] = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
    except (TypeError, ValueError):
        data["confidence"] = 0.0

    if not isinstance(data.get("infra_fix_commands"), list):
        data["infra_fix_commands"] = []

    code_fix = data.get("code_fix")
    if not isinstance(code_fix, dict):
        data["code_fix"] = None
    else:
        code_fix.setdefault("file", data.get("faulty_file") or "")
        code_fix.setdefault("explanation", "")
        code_fix.setdefault("diff", "")

    data["needs_code_change"] = bool(data.get("needs_code_change"))
    return data
