# Log Monitor — Grounded Analysis & Code Reading

The log monitor used to see only the Lambda's environment variable **names**
(`DYNAMODB_TABLE_NAME`), not their values or the resources that existed. The
LLM therefore guessed identifiers and produced commands like
`TableName: "your_table_name"`, which always failed.

The monitor now has two additional context layers before any command is
suggested.

## 1. Live environment context

`src/aws/tools/environment_context.py` collects, at analysis time:

| Source | Data |
| --- | --- |
| `lambda:GetFunctionConfiguration` | runtime, handler, timeout, memory, execution role, account ID, and **environment variable values** (secrets redacted) |
| `dynamodb:ListTables` / `DescribeTable` | every table in the region; key schema for tables the function is configured to use |
| `sqs:ListQueues` | every queue URL in the region |
| `iam:GetRole`, `GetRolePolicy`, `ListRolePolicies`, `ListAttachedRolePolicies` | inline/attached policy names and the actions they grant |
| env var names | "expected resources": e.g. `DYNAMODB_TABLE_NAME` → `nexus-ai-agent-sample-table` |

The snapshot is rendered as an authoritative Markdown block and injected into
the log analyst prompt. The prompt states that these are the **only** valid
resource names.

For a missing-table error, a deterministic rule also fires before the LLM:

- if the configured table exists → "not a missing table; check region/name"
- if it does not exist → "create this exact table name, with the key schema
  used by the code"

## 2. Code-reading agent

`src/aws/tools/code_reader.py` downloads the failing Lambda's deployment
package (`lambda:GetFunction` → presigned S3 URL) and extracts its Python
files. Traceback filenames are used to prioritise the most relevant files.

`src/aws/agents/code_analyst.py` runs a second Bedrock pass over:

- raw logs (traceback included),
- live environment context,
- source code (with line numbers for reference).

It returns:

```json
{
  "diagnosis": "...",
  "confidence": 0.9,
  "needs_code_change": false,
  "faulty_file": "handler.py",
  "faulty_function": "_fail_throttle",
  "faulty_lines": "78-95",
  "code_fix": null,
  "infra_fix_commands": [ ...grounded boto3 calls... ],
  "how_to_fix": "..."
}
```

When the fix is a code change, `code_fix.diff` contains a unified diff that is
posted to Slack for developer review. Code patches are never auto-applied.

The pass only runs when it can add value (`_should_analyze_code` in
`log_monitor.py`):

- code-shaped exceptions (`ValueError`, `KeyError`, `AttributeError`, ...)
- low-confidence or "no idea" analyses
- `alert_only` with no grounded commands

High-confidence OOM/timeout remediations skip it to avoid extra cost.

## 3. Command grounding

`validate_commands()` in `src/aws/tools/aws_executor.py` accepts an optional
environment snapshot and now rejects:

- identifier placeholders: `your_table_name`, `enter_your_table_name`,
  `my_table`, `example_table`, `table_name_here`, `replace_me`, `TODO`,
  `<placeholder>`, `${placeholder}`
- `dynamodb:create_table` names that do not match the function's configured
  table env var
- re-creating a table that already exists in the region
- `create_table` key schemas missing attribute definitions
- Lambda updates targeting a function other than the failing one
- IAM policy updates targeting a role other than the function's execution role

Commands that fail grounding are dropped before an approval is created, so a
placeholder can no longer reach Slack.

## Configuration

```hcl
AGENT_ENVIRONMENT_CONTEXT_ENABLED   = "true"
AGENT_ENVIRONMENT_CONTEXT_MAX_CHARS = "8000"

AGENT_CODE_CONTEXT_ENABLED   = "true"
AGENT_CODE_CONTEXT_MAX_FILES = "6"
AGENT_CODE_CONTEXT_MAX_CHARS = "24000"
```

Optional tuning:

```env
AGENT_ENVIRONMENT_CONTEXT_CACHE_SECONDS=60
AGENT_CODE_CONTEXT_CACHE_SECONDS=300
```

Local development can read source from a checkout instead of Lambda:

```env
AGENT_CODE_SOURCE_DIR=src/aws/sample_app
```

## IAM additions

The log monitor role now needs:

- `lambda:GetFunction`
- `dynamodb:ListTables`, `dynamodb:DescribeTable`
- `sqs:ListQueues`, `sqs:GetQueueAttributes`
- `iam:GetRole`, `iam:GetRolePolicy`, `iam:ListRolePolicies`,
  `iam:ListAttachedRolePolicies`
- `s3:GetObject` on `arn:aws:s3:::awslambda-*/*` (presigned code download)

All of these are added in `infra/terraform/log_monitor.tf`.

## Tests

`tests/unit/test_aws_grounding.py` covers placeholder rejection, environment
cross-checks, prompt rendering, traceback file extraction, and the end-to-end
routing that adopts grounded code-agent commands into an approval.

## Reproducing the missing-table scenario

1. Deploy the sample app (`infra/terraform/sample_app.tf`).
2. Delete the DynamoDB table named by its `DYNAMODB_TABLE_NAME` environment
   variable (default: `nexus-ai-agent-sample-table`).
3. Invoke the new endpoint:

   ```bash
   curl -X POST https://<sample-api-url>/fail/missing-table
   ```

4. CloudWatch logs the unhandled `ResourceNotFoundException`. The log monitor
   collects the live environment, sees that `DYNAMODB_TABLE_NAME` points at the
   deleted table, and proposes `dynamodb.create_table` with **that exact name**.

Because the table is absent, the grounded command passes validation and a Slack
approval is created. If the LLM ever emits `your_table_name` instead, the
command is rejected before the approval is stored.
