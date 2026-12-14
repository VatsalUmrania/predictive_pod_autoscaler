"""
Lambda Source Reader
====================
Fetches the source code of a deployed Lambda function so the LLM can map a
runtime error to the exact source line and propose an applyable patch.

Source resolution order:

  1. ``AGENT_CODE_SOURCE_DIR`` — a local checkout (useful for local dev and
     tests). Point it at the directory that contains the handler, e.g.
     ``src/aws/sample_app``.
  2. The live Lambda deployment package: ``lambda:GetFunction`` returns a
     presigned S3 URL; the zip is downloaded and its Python files extracted.

Safety limits keep the prompt and memory bounded:

  - download cap            (default 15 MB)
  - per-file cap            (default 120 KB / 60 K chars)
  - number of files           (default 6, configurable)
  - rendered context budget   (configurable, default 24 K chars)

Nothing in this module raises to callers: failures come back as ``error``.
"""

from __future__ import annotations

import io
import logging
import os
import re
import time
import urllib.request
import zipfile
from typing import Any

import boto3

logger = logging.getLogger(__name__)

_MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
_MAX_FILE_BYTES = 120 * 1024
_MAX_FILE_CHARS = 60_000
_DEFAULT_MAX_FILES = 6
# Read a wider candidate set, then narrow to max_files using traceback hints.
_MAX_CANDIDATE_FILES = 30

# Third-party / generated directories that are never useful for debugging the
# application. ``aws`` is deliberately NOT skipped: the agent itself is packaged
# under ``aws/`` on Lambda, and it can monitor its own function.
_SKIP_DIRS = {
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "site-packages",
    "node_modules",
    "tests",
    "test",
    "boto3",
    "botocore",
    "s3transfer",
    "jmespath",
    "dateutil",
    "urllib3",
    "pydantic",
    "pydantic_settings",
    "fastapi",
    "starlette",
    "mangum",
    "langgraph",
    "langchain",
    "langchain_core",
    "openai",
    "anthropic",
    "httpx",
    "h11",
    "anyio",
    "typing_extensions",
    "awscli",
}

_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}

# Tracebacks look like: File "/var/task/handler.py", line 38, in _fail_error
_TRACEBACK_FILE_RE = re.compile(r'File\s+"([^"]+\.py)"')
_BARE_PY_FILE_RE = re.compile(r"\b([\w.-]+\.py)\b")


# ── Public API ────────────────────────────────────────────────────────────────


def is_code_context_enabled() -> bool:
    """Return False when AGENT_CODE_CONTEXT_ENABLED is explicitly disabled."""
    return os.getenv("AGENT_CODE_CONTEXT_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def extract_referenced_files(log_lines: list[str]) -> list[str]:
    """
    Pull Python filenames out of traceback and error lines.

    These are used to prioritise which source files are sent to the LLM
    (for example ``File "/var/task/handler.py", line 38`` → ``handler.py``).
    """
    found: list[str] = []
    for line in log_lines:
        for match in _TRACEBACK_FILE_RE.findall(line):
            base = match.replace("\\", "/").rsplit("/", 1)[-1]
            if base and base not in found:
                found.append(base)
        for match in _BARE_PY_FILE_RE.findall(line):
            if match not in found:
                found.append(match)
    return found[:8]


def get_code_context(
    function_name: str,
    region: str = "us-east-1",
    handler: str = "",
    hint_files: list[str] | None = None,
    max_files: int | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """
    Retrieve source files for ``function_name``.

    Returns:
        {
          "source": "local" | "lambda" | "none",
          "function_name": str,
          "handler": str,
          "files": {relative_path: content},
          "error": str | None
        }
    """
    hint_files = hint_files or []
    max_files = max_files or _max_files()
    cache_key = (function_name, region, handler)
    ttl = _cache_seconds()

    if use_cache and ttl > 0:
        cached = _CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < ttl:
            return _select_files(cached[1], handler, hint_files, max_files)

    local_dir = os.getenv("AGENT_CODE_SOURCE_DIR", "").strip()
    if local_dir and os.path.isdir(local_dir):
        ctx = _read_local_source(local_dir, handler, max_files)
    else:
        ctx = _read_lambda_source(function_name, region, max_files)

    if use_cache and ttl > 0 and ctx.get("files"):
        _CACHE[cache_key] = (time.time(), ctx)
    return _select_files(ctx, handler, hint_files, max_files)


def render_code_context(ctx: dict[str, Any] | None, max_chars: int = 24_000) -> str:
    """
    Render retrieved source files as a Markdown block for an LLM prompt.

    Files are shown with line-number prefixes so the model can point at exact
    lines. The prompt explicitly tells the model not to copy the prefixes into
    a patch.
    """
    if not ctx or not ctx.get("files"):
        return ""

    source = ctx.get("source", "unknown")
    handler = ctx.get("handler", "?")
    files: dict[str, str] = ctx["files"]

    lines: list[str] = [
        f"## LAMBDA SOURCE CODE (source: {source}; handler: `{handler}`)",
        "Line numbers are shown for reference only. They are not part of the file.",
        "Do not include the `NNNN |` prefixes in any patch or diff.",
        "",
    ]

    budget_per_file = max(1500, max_chars // max(1, len(files)))
    for name, content in files.items():
        numbered = "\n".join(
            f"{i:4d} | {line}" for i, line in enumerate(content.splitlines(), start=1)
        )
        if len(numbered) > budget_per_file:
            numbered = numbered[:budget_per_file] + "\n... [file truncated]"
        lines += [
            f"### `{name}` ({len(content.splitlines())} lines)",
            "```python",
            numbered,
            "```",
            "",
        ]

    return _clip("\n".join(lines), max_chars)


# ── Source readers ────────────────────────────────────────────────────────────


def _read_lambda_source(function_name: str, region: str, max_files: int) -> dict[str, Any]:
    """Download and extract the deployed Lambda package."""
    result: dict[str, Any] = {
        "source": "lambda",
        "function_name": function_name,
        "handler": "",
        "files": {},
        "error": None,
    }
    try:
        client = boto3.client("lambda", region_name=region)
        resp = client.get_function(FunctionName=function_name)
        config = resp.get("Configuration", {}) or {}
        result["handler"] = config.get("Handler", "") or ""

        location = (resp.get("Code") or {}).get("Location", "")
        if not location:
            raise RuntimeError("Lambda get_function returned no Code.Location")

        request = urllib.request.Request(
            location, headers={"User-Agent": "nexus-ai-agent/log-monitor"}
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            declared = int(response.headers.get("Content-Length") or 0)
            if declared > _MAX_DOWNLOAD_BYTES:
                raise RuntimeError(f"deployment package too large ({declared} bytes)")
            blob = response.read(_MAX_DOWNLOAD_BYTES + 1)
        if len(blob) > _MAX_DOWNLOAD_BYTES:
            raise RuntimeError("deployment package exceeded download limit")

        if zipfile.is_zipfile(io.BytesIO(blob)):
            result["files"] = _extract_zip(blob, result["handler"], max_files)
        else:
            handler_file = (result["handler"].split(".")[0] or "handler") + ".py"
            result["files"] = {
                handler_file: blob.decode("utf-8", errors="replace")[:_MAX_FILE_CHARS]
            }

        logger.info(
            "[CodeReader] Fetched %d source file(s) from Lambda %s",
            len(result["files"]),
            function_name,
        )
    except Exception as exc:
        message = f"lambda source read failed for {function_name}: {exc}"
        logger.warning("[CodeReader] %s", message)
        result["source"] = "none"
        result["error"] = message
    return result


def _read_local_source(source_dir: str, handler: str, max_files: int) -> dict[str, Any]:
    """Read Python files from a local directory."""
    result: dict[str, Any] = {
        "source": "local",
        "function_name": os.path.basename(os.path.normpath(source_dir)),
        "handler": handler,
        "files": {},
        "error": None,
    }
    try:
        collected: list[str] = []
        for root, dirs, files in os.walk(source_dir):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
            for filename in files:
                if not filename.endswith(".py"):
                    continue
                full_path = os.path.join(root, filename)
                rel_path = os.path.relpath(full_path, source_dir).replace("\\", "/")
                collected.append(rel_path)

        for rel_path in _priority_order(
            collected, handler, []
        )[:_MAX_CANDIDATE_FILES]:
            full_path = os.path.join(source_dir, rel_path)
            try:
                with open(full_path, "r", encoding="utf-8", errors="replace") as handle:
                    result["files"][rel_path] = handle.read(_MAX_FILE_CHARS)
            except OSError as exc:
                logger.debug("[CodeReader] Could not read %s: %s", full_path, exc)

        logger.info(
            "[CodeReader] Read %d source file(s) from %s",
            len(result["files"]),
            source_dir,
        )
    except Exception as exc:
        message = f"local source read failed for {source_dir}: {exc}"
        logger.warning("[CodeReader] %s", message)
        result["source"] = "none"
        result["error"] = message
    return result


def _extract_zip(blob: bytes, handler: str, max_files: int) -> dict[str, str]:
    """Extract Python source files from a Lambda deployment zip."""
    files: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        names: list[str] = []
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if not name.endswith(".py"):
                continue
            parts = name.split("/")
            if any(part in _SKIP_DIRS for part in parts[:-1]):
                continue
            if any(part.startswith(".") for part in parts[:-1]):
                continue
            if info.file_size > _MAX_FILE_BYTES:
                logger.debug("[CodeReader] Skipping large file %s (%d bytes)", name, info.file_size)
                continue
            names.append(name)

        ordered = _priority_order(names, handler, [])
        for name in ordered[:_MAX_CANDIDATE_FILES]:
            try:
                raw = archive.read(name)
                files[name] = raw.decode("utf-8", errors="replace")[:_MAX_FILE_CHARS]
            except (KeyError, OSError, RuntimeError) as exc:
                logger.debug("[CodeReader] Could not extract %s: %s", name, exc)
    return files


# ── Helpers ───────────────────────────────────────────────────────────────────


def _select_files(
    ctx: dict[str, Any],
    handler: str,
    hint_files: list[str],
    max_files: int,
) -> dict[str, Any]:
    """Return a copy of ``ctx`` with only the most relevant files."""
    files = ctx.get("files") or {}
    if not files:
        return ctx

    ordered = _priority_order(list(files), handler or ctx.get("handler", ""), hint_files, max_files)
    selected = {name: files[name] for name in ordered[:max_files]}
    return {**ctx, "files": selected}


def _priority_order(
    names: list[str],
    handler: str,
    hint_files: list[str],
) -> list[str]:
    """Sort candidate files: traceback hints, handler, other handler-like files, rest."""
    hint_basenames = {hint.replace("\\", "/").rsplit("/", 1)[-1] for hint in hint_files}
    handler_file = ""
    if handler:
        handler_file = (handler.split(".")[0] or "handler") + ".py"

    def score(name: str) -> tuple[int, str]:
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        if base in hint_basenames:
            rank = 0
        elif base == handler_file or name == handler_file:
            rank = 1
        elif "handler" in base:
            rank = 2
        elif base in ("main.py", "app.py", "lambda_function.py"):
            rank = 3
        else:
            rank = 4
        return (rank, name)

    return sorted(names, key=score)


def _max_files() -> int:
    raw = os.getenv("AGENT_CODE_CONTEXT_MAX_FILES", str(_DEFAULT_MAX_FILES))
    try:
        return max(1, min(20, int(raw)))
    except ValueError:
        return _DEFAULT_MAX_FILES


def _cache_seconds() -> int:
    raw = os.getenv("AGENT_CODE_CONTEXT_CACHE_SECONDS", "300")
    try:
        return max(0, int(raw))
    except ValueError:
        return 300


def _clip(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[: max_chars - 24] + "\n... [code truncated]"
