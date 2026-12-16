# Kiro observability on Amazon CloudWatch, as a Terraform module.
# It creates the same resources as template/kiro-observability.yaml and runs the same Lambda code
# (terraform/generated/, written by `python3 src/build_template.py terraform`).

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "aws_region" "current" {}

locals {
  region    = data.aws_region.current.region
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition
  gen       = "${path.module}/generated"
  settings  = jsondecode(file("${local.gen}/settings.json"))
  queries   = { for q in jsondecode(file("${local.gen}/queries.json")) : q.name => q.query }
  dashboard = var.dashboard_name != "" ? var.dashboard_name : "Kiro-Usage-${local.region}"
  # IAM names are global: the Region in the name lets one account run a copy per Kiro profile Region.
  base        = "${var.name_prefix}-${local.region}"
  log_group   = var.create_log_group ? aws_cloudwatch_log_group.events[0].name : var.log_group_name
  group_arn   = "arn:${local.partition}:logs:${local.region}:${local.account}:log-group:${var.log_group_name}"
  profile_arn = "arn:${local.partition}:codewhisperer:${local.region}:${local.account}:profile/${var.kiro_profile_id}"
  kgl_settings = {
    "user_activity_report.enabled"          = "true"
    "user_activity_report.otel_export"      = "true"
    "user_activity_report.otel_secret_arn"  = "\"${aws_secretsmanager_secret.metrics.arn}\""
    "user_activity_report.otel_protocol"    = "http/protobuf"
    "user_activity_report.otel_temporality" = "delta"
    "realtime_event_export.enabled"         = "true"
    "realtime_event_export.secret_arn"      = "\"${aws_secretsmanager_secret.events.arn}\""
  }
}

# ------------------------------------------------------------------ encryption
resource "aws_kms_key" "export" {
  description             = "Kiro OpenTelemetry export secrets"
  enable_key_rotation     = true
  deletion_window_in_days = 7
  tags                    = var.tags
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "EnableRoot"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        Sid       = "AllowKiroDecryptViaSecretsManager"
        Effect    = "Allow"
        Principal = { Service = "q.amazonaws.com" }
        Action    = ["kms:Decrypt", "kms:DescribeKey"]
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = "secretsmanager.${local.region}.amazonaws.com" } }
      },
    ]
  })
  lifecycle {
    precondition {
      condition     = contains(["us-east-1", "eu-central-1"], local.region)
      error_message = "Deploy in the Region of your Kiro profile, us-east-1 or eu-central-1."
    }
  }
}

resource "aws_kms_alias" "export" {
  name          = "alias/${var.name_prefix}-export"
  target_key_id = aws_kms_key.export.key_id
}

# ------------------------------------------------------------------ real-time events
resource "aws_cloudwatch_log_group" "events" {
  count             = var.create_log_group ? 1 : 0
  name              = var.log_group_name
  retention_in_days = var.retention_in_days
  skip_destroy      = true # keep the data, as the CloudFormation stack does
  tags              = var.tags
}

# ------------------------------------------------------------------ ingest identities (one API key each)
resource "aws_iam_user" "logs" {
  name = "${local.base}-logs-ingest"
  tags = var.tags
}

resource "aws_iam_user_policy" "logs" {
  name = "ingest"
  user = aws_iam_user.logs.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "logs:CallWithBearerToken", Resource = "*" },
      { Effect = "Allow", Action = "logs:PutLogEvents", Resource = "${local.group_arn}:log-stream:*" },
    ]
  })
}

resource "aws_iam_user" "metrics" {
  name = "${local.base}-metrics-ingest"
  tags = var.tags
}

resource "aws_iam_user_policy" "metrics" {
  name = "ingest"
  user = aws_iam_user.metrics.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["cloudwatch:CallWithBearerToken", "cloudwatch:PutMetricData"], Resource = "*" },
    ]
  })
}

# ------------------------------------------------------------------ secrets Kiro reads
resource "aws_secretsmanager_secret" "events" {
  name                    = "${var.name_prefix}/events"
  description             = "Kiro real-time events to CloudWatch Logs. Value is written and rotated by the KeyFunction."
  kms_key_id              = aws_kms_key.export.arn
  recovery_window_in_days = 0 # so the same name can be used again right after a destroy
  tags                    = var.tags
  # The key function tags the secret with the API key IDs it rotates; those tags are not drift.
  lifecycle { ignore_changes = [tags, tags_all] }
}

resource "aws_secretsmanager_secret" "metrics" {
  name                    = "${var.name_prefix}/metrics"
  description             = "Kiro daily metrics to CloudWatch OTLP metrics. Value is written and rotated by the KeyFunction."
  kms_key_id              = aws_kms_key.export.arn
  recovery_window_in_days = 0
  tags                    = var.tags
  # The key function tags the secret with the API key IDs it rotates; those tags are not drift.
  lifecycle { ignore_changes = [tags, tags_all] }
}

resource "aws_secretsmanager_secret_version" "events" {
  secret_id     = aws_secretsmanager_secret.events.id
  secret_string = jsonencode({ pending = "the first rotation writes the real value" })
  lifecycle { ignore_changes = [secret_string, version_stages] }
}

resource "aws_secretsmanager_secret_version" "metrics" {
  secret_id     = aws_secretsmanager_secret.metrics.id
  secret_string = jsonencode({ pending = "the first rotation writes the real value" })
  lifecycle { ignore_changes = [secret_string, version_stages] }
}

resource "aws_secretsmanager_secret_policy" "events" {
  secret_arn          = aws_secretsmanager_secret.events.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "AllowKiroGetSecretValue", Effect = "Allow", Principal = { Service = "q.amazonaws.com" },
      Action = "secretsmanager:GetSecretValue", Resource = "*"
    }]
  })
}

resource "aws_secretsmanager_secret_policy" "metrics" {
  secret_arn          = aws_secretsmanager_secret.metrics.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "AllowKiroGetSecretValue", Effect = "Allow", Principal = { Service = "q.amazonaws.com" },
      Action = "secretsmanager:GetSecretValue", Resource = "*"
    }]
  })
}

# ------------------------------------------------------------------ API keys: created and rotated by Secrets Manager
data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "key_function" {
  name               = "${local.base}-key-function"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "key_function_logs" {
  role       = aws_iam_role.key_function.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "key_function" {
  name = "keys"
  role = aws_iam_role.key_function.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["iam:ListServiceSpecificCredentials", "iam:CreateServiceSpecificCredential", "iam:DeleteServiceSpecificCredential"]
        Resource = [aws_iam_user.logs.arn, aws_iam_user.metrics.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:PutBearerTokenAuthentication", "logs:CreateLogStream"]
        Resource = [local.group_arn, "${local.group_arn}:*"]
      },
      {
        Effect = "Allow"
        Action = ["secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue",
        "secretsmanager:UpdateSecretVersionStage", "secretsmanager:TagResource"]
        Resource = [aws_secretsmanager_secret.events.arn, aws_secretsmanager_secret.metrics.arn]
      },
      { Effect = "Allow", Action = ["kms:GenerateDataKey", "kms:Decrypt"], Resource = aws_kms_key.export.arn },
    ]
  })
}

data "archive_file" "key_function" {
  type        = "zip"
  output_path = "${path.module}/.build/key_function.zip"
  source {
    content  = file("${local.gen}/key_function.py")
    filename = "index.py"
  }
}

resource "aws_lambda_function" "key_function" {
  function_name    = "${local.base}-key-function"
  description      = "Creates and rotates the CloudWatch API keys in the Kiro secrets. Never logs a key."
  runtime          = "python3.13"
  handler          = "index.handler"
  timeout          = 300
  role             = aws_iam_role.key_function.arn
  filename         = data.archive_file.key_function.output_path
  source_code_hash = data.archive_file.key_function.output_base64sha256
  tags             = var.tags
  environment {
    variables = {
      KEY_LIFETIME_DAYS = tostring(local.settings.key_lifetime_days)
      CFG = jsonencode({
        (aws_secretsmanager_secret.events.arn) = {
          user     = aws_iam_user.logs.name
          service  = "logs.amazonaws.com"
          endpoint = "https://logs.${local.region}.amazonaws.com"
          path     = "/v1/logs"
          headers  = "Authorization=Bearer __TOKEN__,x-aws-log-group=${var.log_group_name},x-aws-log-stream=${var.log_stream_name}"
        }
        (aws_secretsmanager_secret.metrics.arn) = {
          user     = aws_iam_user.metrics.name
          service  = "cloudwatch.amazonaws.com"
          endpoint = "https://monitoring.${local.region}.amazonaws.com/v1/metrics"
          path     = "/v1/metrics"
          headers  = "Authorization=Bearer __TOKEN__"
        }
      })
    }
  }
  depends_on = [aws_iam_role_policy.key_function, aws_iam_role_policy_attachment.key_function_logs]
}

resource "aws_lambda_permission" "secrets_manager" {
  function_name  = aws_lambda_function.key_function.function_name
  action         = "lambda:InvokeFunction"
  principal      = "secretsmanager.amazonaws.com"
  source_account = local.account
}

# On destroy, deletes every API key of the two users first, so Terraform can delete the users.
resource "aws_lambda_invocation" "key_cleanup" {
  function_name   = aws_lambda_function.key_function.function_name
  lifecycle_scope = "CRUD"
  input           = jsonencode({ op = "cleanup", users = [aws_iam_user.logs.name, aws_iam_user.metrics.name] })
  depends_on      = [aws_iam_user_policy.logs, aws_iam_user_policy.metrics, aws_iam_role_policy.key_function]
}

# Bearer token authentication and the stream (the AWS provider has no argument for bearer token authentication).
resource "aws_lambda_invocation" "log_setup" {
  function_name   = aws_lambda_function.key_function.function_name
  lifecycle_scope = "CRUD"
  input           = jsonencode({ op = "setup", LogGroupName = local.log_group, LogStreamName = var.log_stream_name })
  depends_on      = [aws_iam_role_policy.key_function]
}

resource "aws_secretsmanager_secret_rotation" "events" {
  secret_id           = aws_secretsmanager_secret.events.id
  rotation_lambda_arn = aws_lambda_function.key_function.arn
  rotate_immediately  = true
  rotation_rules { automatically_after_days = local.settings.rotate_every_days }
  depends_on = [aws_lambda_permission.secrets_manager, aws_lambda_invocation.key_cleanup,
  aws_lambda_invocation.log_setup, aws_secretsmanager_secret_policy.events, aws_secretsmanager_secret_version.events]
}

resource "aws_secretsmanager_secret_rotation" "metrics" {
  secret_id           = aws_secretsmanager_secret.metrics.id
  rotation_lambda_arn = aws_lambda_function.key_function.arn
  rotate_immediately  = true
  rotation_rules { automatically_after_days = local.settings.rotate_every_days }
  depends_on = [aws_lambda_permission.secrets_manager, aws_lambda_invocation.key_cleanup,
  aws_lambda_invocation.log_setup, aws_secretsmanager_secret_policy.metrics, aws_secretsmanager_secret_version.metrics]
}

# ------------------------------------------------------------------ Kiro Controls policy
resource "aws_iam_role" "kiro_policy" {
  count              = var.configure_kiro_policy ? 1 : 0
  name               = "${local.base}-kiro-policy"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "kiro_policy_logs" {
  count      = var.configure_kiro_policy ? 1 : 0
  role       = aws_iam_role.kiro_policy[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "kiro_policy" {
  count = var.configure_kiro_policy ? 1 : 0
  name  = "kiro-controls"
  role  = aws_iam_role.kiro_policy[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # IAM rejects resource ARNs for these actions ("failed legacy parsing"), so access is limited by action.
        Effect = "Allow"
        Action = ["q:ListEnterpriseManagementResources", "q:GetEnterpriseManagementResource",
          "q:ListEnterpriseManagementResourceFiles", "q:GetEnterpriseManagementResourceFile",
          "q:PutEnterpriseManagementResourceFiles", "q:ValidateEnterpriseManagementResource",
          "q:DeleteEnterpriseManagementResourceDraft", "q:PublishEnterpriseManagementResource",
          # Kiro fills billing-enforced settings (overages, credit pool limits) into the policy file it
          # returns, so reading the file of a credit-pooling profile also needs this read action.
          "user-subscriptions:ListUsageLimits",
          # Publish checks the profile's IAM Identity Center instance.
        "sso:DescribeInstance"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = "secretsmanager:DescribeSecret"
        Resource = [aws_secretsmanager_secret.events.arn, aws_secretsmanager_secret.metrics.arn]
      },
    ]
  })
}

data "archive_file" "kiro_policy" {
  type        = "zip"
  output_path = "${path.module}/.build/kiro_policy_function.zip"
  source {
    content  = file("${local.gen}/kiro_policy_function.py")
    filename = "index.py"
  }
}

resource "aws_lambda_function" "kiro_policy" {
  count            = var.configure_kiro_policy ? 1 : 0
  function_name    = "${local.base}-kiro-policy"
  description      = "Merges only the Kiro OpenTelemetry export settings into the Controls policy, validates and publishes it."
  runtime          = "python3.13"
  handler          = "index.handler"
  timeout          = 600
  role             = aws_iam_role.kiro_policy[0].arn
  filename         = data.archive_file.kiro_policy.output_path
  source_code_hash = data.archive_file.kiro_policy.output_base64sha256
  tags             = var.tags
  depends_on       = [aws_iam_role_policy.kiro_policy, aws_iam_role_policy_attachment.kiro_policy_logs]
}

resource "aws_lambda_invocation" "kiro_policy" {
  count           = var.configure_kiro_policy ? 1 : 0
  function_name   = aws_lambda_function.kiro_policy[0].function_name
  lifecycle_scope = "CRUD"
  input = jsonencode({
    EventsSecretArn    = aws_secretsmanager_secret.events.arn
    MetricsSecretArn   = aws_secretsmanager_secret.metrics.arn
    PolicyId           = var.kiro_policy_id
    ProfileId          = var.kiro_profile_id
    ProfileArn         = local.profile_arn
    IdentityStoreId    = var.kiro_identity_store_id
    OnDelete           = var.kiro_on_delete
    AllowExistingDraft = tostring(var.allow_existing_draft)
  })
  depends_on = [aws_secretsmanager_secret_rotation.events, aws_secretsmanager_secret_rotation.metrics]
}

# ------------------------------------------------------------------ viewing
resource "aws_cloudwatch_dashboard" "usage" {
  dashboard_name = local.dashboard
  dashboard_body = templatefile("${local.gen}/dashboard.json.tftpl", { region = local.region, log_group = local.log_group })
}

resource "aws_cloudwatch_query_definition" "saved" {
  for_each        = local.queries
  name            = "${local.dashboard}/${each.key}"
  log_group_names = [local.log_group]
  query_string    = each.value
}
