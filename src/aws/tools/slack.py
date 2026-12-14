"""
Slack Notification Tools
=========================
Sends messages to Slack via Incoming Webhooks.
Uses httpx for async-compatible HTTP (sync calls are fine in Lambda).

Set SLACK_WEBHOOK_URL in environment variables.
Get your webhook URL from: https://api.slack.com/messaging/webhooks
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

_SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")
# Public base URL of the agent API (Lambda Function URL from Terraform output
# `agent_api_url`). When set, Slack interactive-component buttons POST back to
# <SLACK_INTERACTIVE_URL>/slack/interactive.  Mirrors SLACK_INTERACTIVE_URL in
# nexus/integration/notifier.py — one env var, two notification paths.
_SLACK_INTERACTIVE_URL = os.getenv("SLACK_INTERACTIVE_URL", "")
# The agent API verifies clicks with this secret. Buttons are only shown when
# both are configured; otherwise clicks would fail with 401 invalid_signature.
_SLACK_SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET", "")


def send_alert(
    message: str,
    title: str = "NEXUS AI DevOps Agent",
    color: str = "#FF0000",    # Red for alerts
    fields: list[dict] | None = None,
    webhook_url: str = "",
) -> bool:
    """
    Send a formatted Slack alert.

    Args:
        message:     Main message text
        title:       Block title
        color:       Attachment sidebar color (hex)
        fields:      Optional list of {"title": ..., "value": ..., "short": bool}
        webhook_url: Override SLACK_WEBHOOK_URL env var

    Returns True if sent successfully, False on error.
    """
    url = webhook_url or _SLACK_WEBHOOK_URL
    if not url:
        logger.warning("[Slack] SLACK_WEBHOOK_URL not set — alert not sent")
        return False

    payload = {
        "attachments": [
            {
                "color": color,
                "title": _clip_slack(title, 100),
                "text": _clip_slack(message, 2900),
                "fields": _clip_fields(fields),
                "footer": "NEXUS AI DevOps Agent",
                "ts": _now_ts(),
            }
        ]
    }

    return _post_to_slack(url, payload)


def send_incident_alert(
    resource_name: str,
    signal_type: str,
    root_cause: str,
    action_taken: str,
    confidence: float,
    resolved: bool,
    webhook_url: str = "",
) -> bool:
    """
    Send a structured incident notification to Slack.
    Used after remediation to report the outcome.
    """
    color = "#36a64f" if resolved else "#FF0000"
    status = "RESOLVED" if resolved else "UNRESOLVED — Manual action required"

    fields = [
        {"title": "Resource", "value": f"`{resource_name}`", "short": True},
        {"title": "Signal", "value": signal_type, "short": True},
        {"title": "Root Cause", "value": root_cause, "short": False},
        {"title": "Action Taken", "value": action_taken, "short": True},
        {"title": "Confidence", "value": f"{confidence:.0%}", "short": True},
        {"title": "Status", "value": status, "short": False},
    ]

    return send_alert(
        message=f"*{status}*",
        title="NEXUS Incident Report",
        color=color,
        fields=fields,
        webhook_url=webhook_url,
    )


def send_approval_request(
    resource_name: str,
    action: str,
    params: dict[str, Any],
    root_cause: str,
    confidence: float,
    webhook_url: str = "",
) -> bool:
    """
    Send a Slack message requesting human approval for a low-confidence action.

    NOTE: Full approval/reject buttons require Slack App with interactive components.
    For now, this sends a clear alert asking for manual review.
    A future version can use Slack Block Kit actions with a callback URL.
    """
    url = webhook_url or _SLACK_WEBHOOK_URL
    if not url:
        logger.warning("[Slack] SLACK_WEBHOOK_URL not set — approval request not sent")
        return False

    fields = [
        {"title": "Resource", "value": f"`{resource_name}`", "short": True},
        {"title": "Proposed Action", "value": action, "short": True},
        {"title": "Parameters", "value": f"```{json.dumps(params, indent=2)}```", "short": False},
        {"title": "Root Cause", "value": root_cause, "short": False},
        {"title": "Confidence", "value": f"{confidence:.0%} (below auto-execute threshold)", "short": False},
    ]

    payload = {
        "attachments": [
            {
                "color": "#FFA500",     # Orange for approval requests
                "title": "NEXUS: Human Approval Required",
                "text": (
                    "NEXUS has diagnosed an incident but confidence is below the auto-execute threshold.\n"
                    "*Please review and take manual action if appropriate.*"
                ),
                "fields": _clip_fields(fields),
                "footer": "NEXUS AI DevOps Agent | Auto-execute threshold: 85%",
                "ts": _now_ts(),
            }
        ]
    }

    return _post_to_slack(url, payload)


def _approval_buttons_block(
    approval_id: str,
    fallback_base_url: str = "",
) -> dict:
    """Return a Slack Block Kit ``actions`` block with Approve ✅ / Reject ❌ buttons.

    Slack delivers button clicks to the app's configured Interactivity
    Request URL (set it to ``<agent_api_url>/slack/interactive``). That
    endpoint is implemented in ``src/aws/api/server.py`` and verifies the
    request with ``SLACK_SIGNING_SECRET`` before executing the commands.

    When ``SLACK_INTERACTIVE_URL`` / ``SLACK_SIGNING_SECRET`` are not set
    (local/dev without the button endpoint), fall back to curl instructions
    instead of sending an invalid empty context block.
    """
    if not (_SLACK_INTERACTIVE_URL and _SLACK_SIGNING_SECRET):
        base = fallback_base_url or "<your-agent-api-url>"
        return {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": _clip_slack(
                        f"*Approve:* `curl -X POST {base}/approve/{approval_id}`\n"
                        f"*Reject:* `curl -X POST {base}/reject/{approval_id}`",
                        2900,
                    ),
                }
            ],
        }
    return {
        "type": "actions",
        "block_id": f"nexus_approval_{approval_id}",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Approve ✅", "emoji": True},
                "style": "primary",
                "action_id": "nexus_approve",
                "value": approval_id,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Reject ❌", "emoji": True},
                "style": "danger",
                "action_id": "nexus_reject",
                "value": approval_id,
            },
        ],
    }


def send_log_error_alert(
    function_name: str,
    log_group: str,
    error_lines: list[str],
    analysis: dict[str, Any],
    remediation_result: dict | None = None,
    approval_id: str | None = None,
    suggested_commands: list[dict] | None = None,
    api_base_url: str = "",
    webhook_url: str = "",
) -> bool:
    """
    Send a Slack alert with raw error log lines + LLM analysis + remediation outcome.
    This is the primary notification function for the log monitor pipeline.

    Format (same skeleton as nexus.integration.notifier):
      ERROR DETECTED in <function_name>
      <fact grid: Function / Log Group / Severity / Error Count>
      Root Cause Analysis — Class + Root Cause
      Impact — user/system effect
      Recommended Fix — steps
      Raw log lines (last 5)
    """
    url = webhook_url or _SLACK_WEBHOOK_URL
    if not url:
        logger.warning("[Slack] SLACK_WEBHOOK_URL not set — log error alert not sent")
        return False

    severity       = analysis.get("severity", "Unknown")
    root_cause     = analysis.get("root_cause", "Unable to determine")
    failure_class  = analysis.get("failure_class", "unknown")
    what_it_means  = analysis.get("what_it_means", "")
    how_to_fix     = analysis.get("how_to_fix", "Review the logs manually.")
    is_infra_issue = analysis.get("is_infra_issue", False)
    error_types    = analysis.get("error_types", [])
    action         = analysis.get("action", "alert_only")
    confidence     = float(analysis.get("confidence", 0.0))

    # Color by severity
    color_map = {
        "Critical": "#8B0000",
        "High": "#FF0000",
        "Medium": "#FFA500",
        "Low":  "#FFFF00",
        "Unknown": "#808080",
    }
    color = color_map.get(severity, "#808080")

    infra_tag = " · Infrastructure Issue" if is_infra_issue else ""

    # Trim log lines for the Slack message
    shown_lines = error_lines[-5:]
    log_block = "\n".join(f"  {line[:200]}" for line in shown_lines)

    rca_text = f"*Class:* {failure_class}\n*Root Cause:* {root_cause}"
    if error_types:
        rca_text += "\n*Error Types:* " + ", ".join(f"`{e}`" for e in error_types)

    # Use Block Kit everywhere and keep each attachment to `color` +
    # `fallback` + `blocks` only. Mixing legacy attachment fields (title,
    # fields, pretext, footer, ts) with `blocks` in the same attachment makes
    # Slack reject the payload with HTTP 400 "invalid_attachments".
    # Section text is clipped to 2900 chars (Slack limit is 3000) and section
    # field text to 1900 (Slack limit is 2000).
    blocks: list[dict] = [
        {
            "type": "section",
            "fields": [
                {
                    "type": "mrkdwn",
                    "text": _clip_slack(f"*Function*\n`{function_name}`", 1900),
                },
                {
                    "type": "mrkdwn",
                    "text": _clip_slack(f"*Log Group*\n`{log_group}`", 1900),
                },
                {
                    "type": "mrkdwn",
                    "text": _clip_slack(f"*Severity*\n{severity}{infra_tag}", 1900),
                },
                {
                    "type": "mrkdwn",
                    "text": f"*Error Count*\n{len(error_lines)}",
                },
            ],
        },
        _mrkdwn_section(f"*Root Cause Analysis*\n{rca_text}"),
    ]
    if what_it_means:
        blocks.append(_mrkdwn_section(f"*Impact*\n{what_it_means}"))
    blocks.append(_mrkdwn_section(f"*Recommended Fix*\n{how_to_fix}"))

    # Code-analysis block — shown when the code-reading agent ran.
    code_analysis = analysis.get("code_analysis")
    if isinstance(code_analysis, dict) and code_analysis:
        blocks.append(_code_analysis_section(code_analysis))

    blocks.append(
        _mrkdwn_section(
            f"*Raw Log Lines (last {len(shown_lines)} of {len(error_lines)})*\n"
            f"```{_clip_slack(log_block, 2500)}```"
        )
    )

    # Remediation block — appended when an action was attempted
    if remediation_result is not None:
        approved = remediation_result.get("approved", False)
        result   = remediation_result.get("result") or {}
        success  = result.get("success", False)
        dry_run  = result.get("dry_run", False)

        if not approved:
            rem_title  = "Remediation BLOCKED"
            rem_text   = f"*Action:* `{action}` | *Reason:* {remediation_result.get('reason', '')}"
        elif dry_run:
            rem_title  = "Remediation DRY-RUN (no changes made)"
            rem_text   = f"*Action:* `{action}` | *Confidence:* {confidence:.0%}"
        elif success:
            rem_title  = "Remediation EXECUTED"
            pre  = result.get("pre", {})
            post = result.get("post", {})
            rem_text   = (
                f"*Action:* `{action}` | *Confidence:* {confidence:.0%}\n"
                f"*Before:* `{pre}` → *After:* `{post}`"
            )
        else:
            rem_title  = "Remediation FAILED"
            rem_text   = (
                f"*Action:* `{action}` | *Error:* {result.get('error', 'unknown')}"
            )

        blocks.append(_mrkdwn_section(f"*{rem_title}*\n{rem_text}"))

    # Approval block — shown when LLM suggested commands pending human review
    if approval_id and suggested_commands:
        cmd_lines = []
        for i, cmd in enumerate(suggested_commands, 1):
            desc = _clip_slack(cmd.get("description", f"Command {i}"), 200)
            svc = cmd.get("service", "")
            method = cmd.get("method", "")
            risk = cmd.get("risk", "medium")
            cmd_lines.append(f"{i}. *{desc}* — `{svc}.{method}` _(risk: {risk})_")

        blocks.append(
            _mrkdwn_section(
                f"*Approval Required — {len(suggested_commands)} command(s) "
                f"to fix `{function_name}`*\n"
                "*LLM-suggested fixes (not yet executed):*\n"
                + "\n".join(cmd_lines)
                + "\n\nClick *Approve* to run these commands or *Reject* to discard them."
            )
        )
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": _clip_slack(
                            f"Approval ID: `{approval_id}` · Expires in 24h",
                            2900,
                        ),
                    }
                ],
            }
        )
        blocks.append(_approval_buttons_block(approval_id, api_base_url))

    # Top-level text gives Slack a plain fallback and keeps the webhook payload
    # valid even if a client ignores blocks/attachments.
    return _post_to_slack(
        url,
        {
            "text": f"ERROR DETECTED in {function_name} — {severity}",
            "attachments": [
                {
                    "color": color,
                    "fallback": f"ERROR DETECTED in {function_name} — {severity}",
                    "blocks": blocks,
                }
            ],
        },
    )


def send_approval_result(
    function_name: str,
    approval_id: str,
    root_cause: str,
    results: list[dict[str, Any]],
    all_ok: bool,
    dry_run: bool = False,
    webhook_url: str = "",
) -> bool:
    """
    Post the outcome of an approved command execution to Slack.
    Called by the /approve/{id} API endpoint after running the commands.
    """
    url = webhook_url or _SLACK_WEBHOOK_URL
    if not url:
        return False

    color = "#36a64f" if all_ok else "#FF0000"
    title = (
        f"Commands {'DRY-RUN' if dry_run else 'Executed'} for `{function_name}`"
    )

    lines = [f"*Approval ID:* `{approval_id}`", f"*Root Cause:* {root_cause}", ""]
    for i, r in enumerate(results, 1):
        status = "OK" if r.get("success") else "FAILED"
        desc = r.get("description", f"Command {i}")
        svc = r.get("service", "")
        method = r.get("method", "")
        err = r.get("error", "")
        lines.append(f"[{status}] *{i}. {desc}*")
        lines.append(f"   `{svc}.{method}`")
        if err:
            lines.append(f"   Error: {err}")

    payload = {
        "attachments": [
            {
                "color": color,
                "title": _clip_slack(title, 100),
                "text": _clip_slack("\n".join(lines), 2900),
                "mrkdwn_in": ["text"],
                "footer": "NEXUS AI DevOps Agent | Approval Execution",
                "ts": _now_ts(),
            }
        ]
    }
    return _post_to_slack(url, payload)


# ── Internal helpers ──────────────────────────────────────────────────────────

def _code_analysis_section(code_analysis: dict[str, Any]) -> dict:
    """Render the code-reading agent's findings as a Slack section block."""
    diagnosis = str(code_analysis.get("diagnosis") or "").strip()
    faulty_file = code_analysis.get("faulty_file") or ""
    faulty_function = code_analysis.get("faulty_function") or ""
    faulty_lines = code_analysis.get("faulty_lines") or ""
    needs_code_change = bool(code_analysis.get("needs_code_change"))

    lines = ["*Code Analysis* (deployed source reviewed)"]
    if diagnosis:
        lines.append(diagnosis)

    location_parts = []
    if faulty_file:
        location_parts.append(f"`{faulty_file}`")
    if faulty_function:
        location_parts.append(f"`{faulty_function}()`")
    if faulty_lines:
        location_parts.append(f"lines {faulty_lines}")
    if location_parts:
        lines.append("*Location:* " + " → ".join(location_parts))

    lines.append("*Code change required:* " + ("yes" if needs_code_change else "no"))

    code_fix = code_analysis.get("code_fix") or {}
    diff = str(code_fix.get("diff") or "").strip() if isinstance(code_fix, dict) else ""
    if diff:
        patch_file = code_fix.get("file") or faulty_file or "source"
        explanation = str(code_fix.get("explanation") or "").strip()
        if explanation:
            lines.append(f"*Why:* {explanation}")
        lines.append(
            f"*Proposed patch* (`{patch_file}`) — developer review required before deploy:\n"
            f"```diff\n{diff}\n```"
        )
    elif code_analysis.get("how_to_fix"):
        lines.append(f"*Fix:* {code_analysis['how_to_fix']}")

    return _mrkdwn_section("\n".join(lines))


def _mrkdwn_section(text: str) -> dict:
    """Build a Slack section block, clipped to Slack's 3000-char text limit."""
    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": _clip_slack(text, 2900)},
    }


_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clip_slack(text: str, limit: int) -> str:
    """Sanitize control chars and clip to a Slack field/section size limit."""
    text = _CONTROL_CHARS.sub(" ", str(text))
    if limit <= 0 or len(text) <= limit:
        return text
    if limit <= 20:
        return text[:limit]
    return text[: limit - 20] + "\n… (truncated)"


def _clip_fields(fields: list[dict] | None) -> list[dict]:
    """Clip legacy attachment fields to Slack's 2000-char value limit."""
    clipped: list[dict] = []
    for field in fields or []:
        clipped.append(
            {
                "title": _clip_slack(field.get("title", ""), 100),
                "value": _clip_slack(field.get("value", ""), 1900),
                "short": bool(field.get("short", False)),
            }
        )
    return clipped


def _post_to_slack(url: str, payload: dict) -> bool:
    """POST payload to Slack webhook URL. Returns True on 200."""
    import urllib.error
    import urllib.request

    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            ok = resp.status == 200
            if not ok:
                logger.warning(f"[Slack] Unexpected status {resp.status}")
            return ok
    except urllib.error.HTTPError as exc:
        # Slack puts the concrete reason in the body (e.g. invalid_blocks,
        # invalid_payload, no_text). Log it so CloudWatch shows what to fix.
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
        except Exception:
            detail = ""
        logger.error(
            "[Slack] Failed to send message: HTTP %s %s (payload_bytes=%d) body=%s",
            exc.code,
            exc.reason,
            len(data) if "data" in locals() else 0,
            detail or "<empty>",
        )
        return False
    except Exception as exc:
        logger.error(f"[Slack] Failed to send message: {exc}")
        return False


def _now_ts() -> int:
    from datetime import datetime, timezone
    return int(datetime.now(timezone.utc).timestamp())
