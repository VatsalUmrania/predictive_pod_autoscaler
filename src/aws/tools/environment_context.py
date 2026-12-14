"""
Live Environment Context
========================
Builds an authoritative snapshot of the AWS environment around a Lambda
function so the LLM reasons over real resource names instead of inventing
placeholders such as ``your_table_name``.

Collected (all best-effort — collection failures never raise):

  - Lambda configuration: execution role, runtime, handler, timeout, memory
    and environment variables (secret-looking values are redacted).
  - DynamoDB tables in the region (schema details for tables the function
    is configured to use).
  - SQS queues in the region.
  - IAM role: inline/attached policy names and the actions they grant.
  - "Expected resources" derived from environment variable names/values,
    e.g. ``DYNAMODB_TABLE_NAME`` → the exact table the app reads at runtime.

The snapshot is rendered as compact Markdown and injected into the log
analyst prompt. It is the single source of truth for resource identifiers:

    if a name is not in this snapshot, the LLM must not invent one.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

# ── Cache ─────────────────────────────────────────────────────────────────────
# A single Lambda instance can receive several subscription invocations in a
# burst. Re-collecting the inventory every time is wasteful, so cache briefly.

_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

# ── Limits ────────────────────────────────────────────────────────────────────

_MAX_DDB_TABLES = 80
_MAX_SQS_QUEUES = 60
_MAX_INLINE_POLICIES = 6
_MAX_POLICY_ACTIONS = 40

# Env var key fragments whose values must never reach the LLM prompt.
_SECRET_MARKERS = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE",
    "WEBHOOK",
    "SIGNING",
    "API_KEY",
    "ACCESS_KEY",
)


# ── Public API ────────────────────────────────────────────────────────────────


def is_environment_context_enabled() -> bool:
    """Return False when AGENT_ENVIRONMENT_CONTEXT_ENABLED is explicitly disabled."""
    return os.getenv("AGENT_ENVIRONMENT_CONTEXT_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def build_environment_context(
    function_name: str,
    region: str = "us-east-1",
    use_cache: bool = True,
) -> dict[str, Any]:
    """
    Build a live inventory of the environment around ``function_name``.

    Returns a dict with keys:
        function_name, region, account_id, captured_at,
        lambda, dynamodb_tables, sqs_queues, iam_role,
        expected_resources, errors

    Never raises. Individual collection failures are recorded in ``errors``.
    """
    cache_key = (function_name, region)
    ttl = _cache_seconds()
    if use_cache and ttl > 0:
        cached = _CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < ttl:
            return cached[1]

    errors: list[str] = []
    ctx: dict[str, Any] = {
        "function_name": function_name,
        "region": region,
        "account_id": "unknown",
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lambda": None,
        "dynamodb_tables": [],
        "sqs_queues": [],
        "iam_role": None,
        "expected_resources": {},
        "errors": errors,
    }

    lambda_info, raw_env = _collect_lambda(function_name, region, errors)
    ctx["lambda"] = lambda_info
    if lambda_info:
        ctx["account_id"] = lambda_info.get("account_id", "unknown")

    expected = _derive_expected_resources(raw_env)
    ctx["expected_resources"] = expected

    expected_tables = {item["name"] for item in expected["dynamodb_tables"] if item.get("name")}
    ctx["dynamodb_tables"] = _collect_dynamodb_tables(region, expected_tables, errors)

    expected_queue_urls = {
        item["value"] for item in expected["sqs_queues"] if item.get("value", "").startswith("http")
    }
    ctx["sqs_queues"] = _collect_sqs_queues(region, expected_queue_urls, errors)

    if lambda_info and lambda_info.get("role_name"):
        ctx["iam_role"] = _collect_iam_role(lambda_info["role_name"], region, errors)

    logger.info(
        "[EnvContext] Collected for %s: tables=%d queues=%d env_vars=%d errors=%d",
        function_name,
        len(ctx["dynamodb_tables"]),
        len(ctx["sqs_queues"]),
        len((lambda_info or {}).get("env_vars", {})),
        len(errors),
    )

    if use_cache and ttl > 0:
        _CACHE[cache_key] = (time.time(), ctx)
    return ctx


def render_environment_context(ctx: dict[str, Any] | None, max_chars: int = 8000) -> str:
    """
    Render an environment snapshot as Markdown for an LLM prompt.

    Returns an empty string when ``ctx`` is empty. The output is clipped to
    ``max_chars`` so the prompt budget stays predictable.
    """
    if not ctx:
        return ""

    region = ctx.get("region", "unknown")
    account_id = ctx.get("account_id", "unknown")
    captured_at = ctx.get("captured_at", "unknown")

    lines: list[str] = [
        "## LIVE ENVIRONMENT CONTEXT (authoritative snapshot from AWS)",
        f"Captured: {captured_at} | Region: `{region}` | Account: `{account_id}`",
        "",
        "These are the real resources in the target account. Use these exact",
        "names in suggested_commands. Never invent or guess a resource name.",
        "",
    ]

    # ── Lambda configuration ──────────────────────────────────────────────
    lam = ctx.get("lambda") or {}
    lines.append("### Lambda configuration")
    if lam:
        lines.append(
            f"- Function: `{lam.get('function_name', ctx.get('function_name', 'unknown'))}`"
            f" | Runtime: `{lam.get('runtime', '?')}`"
            f" | Handler: `{lam.get('handler', '?')}`"
        )
        lines.append(
            f"- Timeout: {lam.get('timeout_seconds', '?')}s"
            f" | Memory: {lam.get('memory_mb', '?')} MB"
            f" | Last modified: {lam.get('last_modified', '?')}"
        )
        lines.append(
            f"- Execution role: `{lam.get('role_name', 'unknown')}`"
            f" | Role ARN: `{lam.get('role_arn', 'unknown')}`"
        )

        env_vars: dict[str, str] = lam.get("env_vars") or {}
        lines.append("")
        lines.append("### Environment variables (live values; secrets redacted)")
        if env_vars:
            for key in sorted(env_vars):
                lines.append(f"- `{key}` = `{env_vars[key]}`")
        else:
            lines.append("- (none configured)")
    else:
        lines.append("- (Lambda configuration could not be read)")

    # ── Expected resources from env vars ──────────────────────────────────
    expected = ctx.get("expected_resources") or {}
    lines += ["", "### Resources the function is configured to use (derived from env vars)"]
    derived: list[str] = []
    for item in expected.get("dynamodb_tables", []):
        derived.append(f"- DynamoDB table: `{item.get('env_var')}` = `{item.get('name')}`")
    for item in expected.get("sqs_queues", []):
        derived.append(f"- SQS queue: `{item.get('env_var')}` = `{item.get('value')}`")
    for item in expected.get("s3_buckets", []):
        derived.append(f"- S3 bucket: `{item.get('env_var')}` = `{item.get('name')}`")
    for item in expected.get("sns_topics", []):
        derived.append(f"- SNS topic: `{item.get('env_var')}` = `{item.get('value')}`")
    lines.extend(derived or ["- (none detected)"])

    # ── DynamoDB inventory ────────────────────────────────────────────────
    lines += ["", "### DynamoDB tables in this account/region"]
    tables = ctx.get("dynamodb_tables") or []
    if tables:
        for table in tables[:_MAX_DDB_TABLES]:
            detail = f"- `{table.get('name')}`"
            if table.get("billing_mode"):
                detail += f" — {table['billing_mode']}"
            keys = table.get("keys") or []
            if keys:
                detail += ", keys: " + ", ".join(keys)
            if table.get("gsi_names"):
                detail += f", GSIs: {', '.join(table['gsi_names'])}"
            lines.append(detail)
    else:
        lines.append("- (none found in this region)")

    # ── SQS inventory ─────────────────────────────────────────────────────
    lines += ["", "### SQS queues in this account/region"]
    queues = ctx.get("sqs_queues") or []
    if queues:
        for queue in queues[:_MAX_SQS_QUEUES]:
            lines.append(f"- `{queue.get('url')}`")
    else:
        lines.append("- (none found in this region)")

    # ── IAM role ──────────────────────────────────────────────────────────
    role = ctx.get("iam_role") or {}
    if role:
        lines += ["", f"### IAM role permissions (`{role.get('role_name')}`)"]
        inline = role.get("inline_policies") or {}
        if inline:
            for policy_name, actions in inline.items():
                action_text = ", ".join(actions[:_MAX_POLICY_ACTIONS]) or "(no actions parsed)"
                lines.append(f"- Inline policy `{policy_name}`: {action_text}")
        else:
            lines.append("- No inline policies")
        attached = role.get("attached_policies") or []
        if attached:
            lines.append("- Attached managed policies: " + ", ".join(f"`{p}`" for p in attached))
        else:
            lines.append("- No attached managed policies")

    # ── Grounding rules ───────────────────────────────────────────────────
    lines += [
        "",
        "### GROUNDING RULES (must follow)",
        "- The table, queue, role, function, and region names above are the only valid values.",
        "- When fixing a missing DynamoDB table, use the exact value of the relevant",
        "  environment variable (for example `DYNAMODB_TABLE_NAME`) as `TableName`.",
        "- If a value is not present above, omit the command and explain what is missing",
        "  in how_to_fix. Never output your_table_name, enter_your_table_name, my_table,",
        "  example_table, <placeholder>, or ${placeholder}.",
        "- If an inventory section is marked incomplete or a collection warning is shown,",
        "  do not infer that a resource is missing. Omit the command and explain the gap.",
    ]

    errors = ctx.get("errors") or []
    if errors:
        lines += ["", "### Collection warnings (inventory may be incomplete)"]
        lines.extend(f"- {error}" for error in errors[:8])

    return _clip("\n".join(lines), max_chars)


# ── Collectors ────────────────────────────────────────────────────────────────


def _collect_lambda(
    function_name: str,
    region: str,
    errors: list[str],
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """Read Lambda configuration. Returns (info, raw_env_vars)."""
    try:
        client = boto3.client("lambda", region_name=region)
        config = client.get_function_configuration(FunctionName=function_name)
        role_arn = config.get("Role", "") or ""
        account_id = role_arn.split(":")[4] if role_arn.count(":") >= 4 else "unknown"
        raw_env = config.get("Environment", {}).get("Variables", {}) or {}

        info = {
            "function_name": config.get("FunctionName", function_name),
            "runtime": config.get("Runtime", "?"),
            "handler": config.get("Handler", "?"),
            "timeout_seconds": config.get("Timeout", "?"),
            "memory_mb": config.get("MemorySize", "?"),
            "role_name": role_arn.rsplit("/", 1)[-1] if role_arn else "",
            "role_arn": role_arn,
            "account_id": account_id,
            "last_modified": config.get("LastModified", "?"),
            "code_sha256": (config.get("CodeSha256") or "")[:12],
            "env_vars": {k: _redact_env(k, v) for k, v in raw_env.items()},
        }
        return info, raw_env
    except Exception as exc:
        msg = f"lambda.get_function_configuration({function_name}): {exc}"
        logger.warning("[EnvContext] %s", msg)
        errors.append(msg)
        return None, {}


def _collect_dynamodb_tables(
    region: str,
    expected_names: set[str],
    errors: list[str],
) -> list[dict[str, Any]]:
    """List DynamoDB tables; describe the ones the function is configured to use."""
    try:
        client = boto3.client("dynamodb", region_name=region)
    except Exception as exc:
        msg = f"dynamodb client: {exc}"
        logger.warning("[EnvContext] %s", msg)
        errors.append(msg)
        return []

    names: list[str] = []
    try:
        start: str | None = None
        while len(names) < _MAX_DDB_TABLES:
            kwargs: dict[str, Any] = {"Limit": min(100, _MAX_DDB_TABLES - len(names))}
            if start:
                kwargs["ExclusiveStartTableName"] = start
            resp = client.list_tables(**kwargs)
            names.extend(str(n) for n in resp.get("TableNames", []))
            start = resp.get("LastEvaluatedTableName")
            if not start:
                break
    except Exception as exc:
        msg = f"dynamodb.list_tables: {exc}"
        logger.warning("[EnvContext] %s", msg)
        errors.append(msg)

    # The table the function is configured to use must always be resolved,
    # even when the account has more tables than we list or listing failed.
    details: dict[str, dict[str, Any]] = {}
    for name in sorted(expected_names - set(names)):
        try:
            table = client.describe_table(TableName=name).get("Table", {})
            names.append(name)
            details[name] = _table_details(table)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                logger.debug("[EnvContext] describe_table(%s) failed: %s", name, exc)
        except Exception as exc:
            logger.debug("[EnvContext] describe_table(%s) failed: %s", name, exc)

    # Expected tables first so they are never clipped by the prompt budget.
    ordered = sorted(set(names), key=lambda n: (n not in expected_names, n))
    tables: list[dict[str, Any]] = []
    for name in ordered[:_MAX_DDB_TABLES]:
        item: dict[str, Any] = {"name": name}
        if name in expected_names:
            if name not in details:
                try:
                    table = client.describe_table(TableName=name).get("Table", {})
                    details[name] = _table_details(table)
                except ClientError as exc:
                    logger.debug("[EnvContext] describe_table(%s) failed: %s", name, exc)
                except Exception as exc:
                    logger.debug("[EnvContext] describe_table(%s) failed: %s", name, exc)
            item.update(details.get(name, {}))
        tables.append(item)
    return tables


def _table_details(table: dict[str, Any]) -> dict[str, Any]:
    return {
        "billing_mode": table.get("BillingModeSummary", {}).get("BillingMode", "PROVISIONED"),
        "keys": _format_key_schema(table.get("KeySchema", [])),
        "gsi_names": [
            gsi.get("IndexName", "") for gsi in table.get("GlobalSecondaryIndexes", [])
        ],
        "item_count": table.get("ItemCount", 0),
    }


def _collect_sqs_queues(
    region: str,
    expected_urls: set[str],
    errors: list[str],
) -> list[dict[str, Any]]:
    """List SQS queue URLs, expected queues first."""
    try:
        client = boto3.client("sqs", region_name=region)
        urls: list[str] = []
        next_token: str | None = None
        while len(urls) < _MAX_SQS_QUEUES:
            kwargs: dict[str, Any] = {"MaxResults": min(100, _MAX_SQS_QUEUES - len(urls))}
            if next_token:
                kwargs["NextToken"] = next_token
            resp = client.list_queues(**kwargs)
            urls.extend(str(u) for u in resp.get("QueueUrls", []))
            next_token = resp.get("NextToken")
            if not next_token:
                break

        # Configured queues must be present even if listing was capped.
        all_urls = set(urls) | expected_urls
        ordered = sorted(all_urls, key=lambda u: (u not in expected_urls, u))
        return [
            {"url": url, "name": url.rsplit("/", 1)[-1]}
            for url in ordered[:_MAX_SQS_QUEUES]
        ]
    except Exception as exc:
        msg = f"sqs.list_queues: {exc}"
        logger.warning("[EnvContext] %s", msg)
        errors.append(msg)
        return [
            {"url": url, "name": url.rsplit("/", 1)[-1]}
            for url in sorted(expected_urls)[:_MAX_SQS_QUEUES]
        ]


def _collect_iam_role(
    role_name: str,
    region: str,
    errors: list[str],
) -> dict[str, Any] | None:
    """Read the execution role's inline policy names, actions, and attached policies."""
    try:
        client = boto3.client("iam", region_name=region)
        role = client.get_role(RoleName=role_name).get("Role", {})

        inline: dict[str, list[str]] = {}
        inline_names = client.list_role_policies(RoleName=role_name).get("PolicyNames", [])
        for policy_name in inline_names[:_MAX_INLINE_POLICIES]:
            try:
                doc = client.get_role_policy(
                    RoleName=role_name, PolicyName=policy_name
                ).get("PolicyDocument", {})
                inline[policy_name] = _extract_actions(doc)
            except Exception as exc:
                logger.debug(
                    "[EnvContext] get_role_policy(%s/%s) failed: %s",
                    role_name,
                    policy_name,
                    exc,
                )

        attached = client.list_attached_role_policies(RoleName=role_name).get(
            "AttachedPolicies", []
        )
        return {
            "role_name": role_name,
            "role_arn": role.get("Arn", ""),
            "inline_policies": inline,
            "attached_policies": [
                policy.get("PolicyName", "") for policy in attached if policy.get("PolicyName")
            ],
        }
    except Exception as exc:
        msg = f"iam.get_role({role_name}): {exc}"
        logger.warning("[EnvContext] %s", msg)
        errors.append(msg)
        return None


# ── Helpers ───────────────────────────────────────────────────────────────────


def _derive_expected_resources(raw_env: dict[str, str]) -> dict[str, list[dict[str, str]]]:
    """
    Map environment variable keys to the resource each one configures.

    Only non-secret, non-ARN values are treated as resource names. The result
    is what lets the prompt say "the app reads table X" with certainty.
    """
    expected: dict[str, list[dict[str, str]]] = {
        "dynamodb_tables": [],
        "sqs_queues": [],
        "s3_buckets": [],
        "sns_topics": [],
    }
    seen: set[tuple[str, str]] = set()

    for key, value in raw_env.items():
        if not value or _is_secret_key(key) or _value_looks_secret(value):
            continue
        upper = key.upper()
        target: str | None = None

        if "TABLE" in upper or "DYNAMODB" in upper:
            if not value.startswith(("http://", "https://", "arn:")):
                target = "dynamodb_tables"
        elif "QUEUE" in upper or "DLQ" in upper:
            target = "sqs_queues"
        elif "BUCKET" in upper:
            target = "s3_buckets"
        elif "TOPIC" in upper:
            target = "sns_topics"

        if not target:
            continue
        marker = (key, value)
        if marker in seen:
            continue
        seen.add(marker)

        if target == "dynamodb_tables":
            expected[target].append({"env_var": key, "name": value})
        elif target == "s3_buckets":
            expected[target].append({"env_var": key, "name": value})
        else:
            expected[target].append({"env_var": key, "value": value})

    return expected


def _format_key_schema(key_schema: list[dict[str, Any]]) -> list[str]:
    rendered: list[str] = []
    for key in key_schema:
        name = key.get("AttributeName", "")
        key_type = key.get("KeyType", "")
        rendered.append(f"{name} ({key_type})")
    return rendered


def _extract_actions(policy_document: Any) -> list[str]:
    """Extract explicit Action entries from an IAM policy document."""
    doc = policy_document
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except json.JSONDecodeError:
            return []
    if not isinstance(doc, dict):
        return []

    statements = doc.get("Statement", [])
    if isinstance(statements, dict):
        statements = [statements]

    actions: set[str] = set()
    for statement in statements:
        if not isinstance(statement, dict):
            continue
        action = statement.get("Action")
        if isinstance(action, str):
            actions.add(action)
        elif isinstance(action, list):
            actions.update(str(a) for a in action)
    return sorted(actions)[:_MAX_POLICY_ACTIONS]


def _redact_env(key: str, value: str) -> str:
    if _is_secret_key(key) or _value_looks_secret(value):
        return "<redacted>"
    return value


def _is_secret_key(key: str) -> bool:
    upper = key.upper()
    return any(marker in upper for marker in _SECRET_MARKERS)


def _value_looks_secret(value: str) -> bool:
    low = value.lower()
    return (
        "hooks.slack.com/services" in low
        or low.startswith("bedrock-api-key")
        or low.startswith("akia")
        or low.startswith("asia")
    )


def _cache_seconds() -> int:
    raw = os.getenv("AGENT_ENVIRONMENT_CONTEXT_CACHE_SECONDS", "60")
    try:
        return max(0, int(raw))
    except ValueError:
        return 60


def _clip(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[: max_chars - 24] + "\n... [context truncated]"
