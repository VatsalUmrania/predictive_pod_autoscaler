########################################################################
# Log Monitor — Phase 2 Enhancement
#
# Creates a dedicated Lambda + CloudWatch Logs Subscription Filters.
# Every error line in any monitored log group triggers this Lambda,
# which calls LLM to reason about it and posts to Slack.
#
# This catches errors that bypass CloudWatch Alarms:
#   - try/except'd errors logged via print()
#   - AccessDeniedException printed but not raised
#   - QueueDoesNotExist caught and printed
#   - Any structured log line containing ERROR/Exception
########################################################################

# ── IAM Role for Log Monitor Lambda ──────────────────────────────────────────

resource "aws_iam_role" "log_monitor_role" {
  name = "${var.project_name}-log-monitor-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ 
        Action = "sts:AssumeRole" 
        Effect = "Allow" 
        Principal = { Service = "lambda.amazonaws.com" } 
      }]
  })
}

resource "aws_iam_role_policy" "log_monitor_policy" {
  name = "${var.project_name}-log-monitor-policy"
  role = aws_iam_role.log_monitor_role.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # Write its own logs
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:*:*:*"
      },
      # Invoke Bedrock models for log analysis
      {
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
        Resource = "*"
      },
      # Execute remediation actions on Lambda functions + read deployed code
      {
        Effect = "Allow"
        Action = [
          "lambda:UpdateFunctionConfiguration",  # increase_memory, increase_timeout
          "lambda:PutFunctionConcurrency",        # set_concurrency
          "lambda:UpdateAlias",                   # rollback_alias
          "lambda:GetFunction",                   # source code download (Code.Location)
          "lambda:GetFunctionConfiguration",
          "lambda:ListAliases",
        ]
        Resource = "arn:aws:lambda:*:*:function:*"
      },
      # Read the live environment inventory so the LLM uses real resource names
      {
        Effect = "Allow"
        Action = [
          "dynamodb:ListTables",
          "dynamodb:DescribeTable",
          "sqs:ListQueues",
          "sqs:GetQueueAttributes",
          "iam:GetRole",
          "iam:GetRolePolicy",
          "iam:ListRolePolicies",
          "iam:ListAttachedRolePolicies",
          "logs:DescribeLogGroups",
        ]
        Resource = "*"
      },
      # Lambda stores deployment packages in an AWS-managed S3 bucket.
      # The agent downloads the presigned URL to read the failing source.
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "arn:aws:s3:::awslambda-*/*"
      },
      # Execute remediation actions on SQS (replay_dlq)
      {
        Effect = "Allow"
        Action = [
          "sqs:ReceiveMessage",
          "sqs:DeleteMessage",
          "sqs:SendMessage",
          "sqs:GetQueueAttributes",
        ]
        Resource = "arn:aws:sqs:*:*:*"
      },
      # Read/write the approvals DynamoDB table
      {
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem",
          "dynamodb:GetItem",
          "dynamodb:UpdateItem",
        ]
        Resource = aws_dynamodb_table.approvals.arn
      },
    ]
  })
}

# ── Log Monitor Lambda ────────────────────────────────────────────────────────

resource "aws_lambda_function" "log_monitor" {
  filename         = data.archive_file.agent_zip.output_path
  source_code_hash = data.archive_file.agent_zip.output_base64sha256
  function_name    = "${var.project_name}-log-monitor"
  role             = aws_iam_role.log_monitor_role.arn
  handler          = "aws.log_monitor.handler"   # Different entry point
  runtime          = "python3.12"
  timeout          = 120    # env inventory + up to two Bedrock calls + code download
  memory_size      = 512

  environment {
    variables = {
      AWS_BEARER_TOKEN_BEDROCK = var.aws_bearer_token_bedrock
      AGENT_BEDROCK_MODEL      = var.agent_bedrock_model
      SLACK_WEBHOOK_URL        = var.slack_webhook_url
      SLACK_SIGNING_SECRET     = var.slack_signing_secret
      # agent_api_url Lambda Function URL — used both as the approval API base
      # (API_BASE_URL → curl fallback text) and as the Slack interactive callback
      # URL (SLACK_INTERACTIVE_URL → Block Kit button target).
      API_BASE_URL             = aws_lambda_function_url.agent_api.function_url
      SLACK_INTERACTIVE_URL    = aws_lambda_function_url.agent_api.function_url
      DEFAULT_REGION           = var.aws_region
      APPROVALS_TABLE_NAME     = aws_dynamodb_table.approvals.name

      # Ground the LLM in real resource names instead of invented placeholders.
      AGENT_ENVIRONMENT_CONTEXT_ENABLED   = "true"
      AGENT_ENVIRONMENT_CONTEXT_MAX_CHARS = "8000"

      # Second LLM pass that reads the deployed Lambda source and proposes
      # either an exact infra fix or a code patch.
      AGENT_CODE_CONTEXT_ENABLED    = "true"
      AGENT_CODE_CONTEXT_MAX_FILES  = "6"
      AGENT_CODE_CONTEXT_MAX_CHARS  = "24000"
    }
  }
}

resource "aws_cloudwatch_log_group" "log_monitor_logs" {
  name              = "/aws/lambda/${aws_lambda_function.log_monitor.function_name}"
  retention_in_days = 7
}

# ── Grant CloudWatch Logs permission to invoke the monitor Lambda ─────────────

resource "aws_lambda_permission" "allow_cloudwatch_logs_sample_app" {
  statement_id  = "AllowCWLogsInvokeSampleApp"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.log_monitor.function_name
  principal     = "logs.${var.aws_region}.amazonaws.com"
  source_arn    = "${aws_cloudwatch_log_group.sample_app_logs.arn}:*"
}

# ── Subscription Filter: Sample App log group ─────────────────────────────────
# Triggers the log monitor Lambda whenever a line matches the error pattern.
# Pattern: any line containing ERROR, Exception, error, CRITICAL, AccessDenied,
#          Task timed out, OOM, or QueueDoesNotExist

resource "aws_cloudwatch_log_subscription_filter" "sample_app_errors" {
  name            = "${var.project_name}-sample-app-error-monitor"
  log_group_name  = aws_cloudwatch_log_group.sample_app_logs.name
  filter_pattern  = "?ERROR ?Exception ?error ?CRITICAL ?AccessDenied ?QueueDoesNotExist ?OOM ?WARN"
  destination_arn = aws_lambda_function.log_monitor.arn

  depends_on = [aws_lambda_permission.allow_cloudwatch_logs_sample_app]
}

# ── Optional: Also monitor the AI Agent's own log group ──────────────────────
# (useful to catch agent errors too)

resource "aws_lambda_permission" "allow_cloudwatch_logs_agent" {
  statement_id  = "AllowCWLogsInvokeAgent"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.log_monitor.function_name
  principal     = "logs.${var.aws_region}.amazonaws.com"
  source_arn    = "${aws_cloudwatch_log_group.agent_logs.arn}:*"
}

resource "aws_cloudwatch_log_subscription_filter" "agent_errors" {
  name            = "${var.project_name}-agent-error-monitor"
  log_group_name  = aws_cloudwatch_log_group.agent_logs.name
  filter_pattern  = "?ERROR ?Exception ?CRITICAL"
  destination_arn = aws_lambda_function.log_monitor.arn

  depends_on = [aws_lambda_permission.allow_cloudwatch_logs_agent]
}
