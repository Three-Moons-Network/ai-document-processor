###############################################################################
# AI Document Processor — Infrastructure
#
# Deploys:
#   - S3 bucket for document uploads with event notifications
#   - Lambda function for document processing (Claude extraction)
#   - DynamoDB table for extraction results
#   - SES verified email identity for notifications
#   - IAM roles with least-privilege policies
#   - CloudWatch log groups, alarms, and metrics
###############################################################################

terraform {
  required_version = ">= 1.5"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region  = var.aws_region
  profile = var.aws_profile

  default_tags {
    tags = {
      Project     = var.project_name
      Environment = var.environment
      ManagedBy   = "terraform"
      Owner       = "Three-Moons-Network"
    }
  }
}

# ---------------------------------------------------------------------------
# Variables
# ---------------------------------------------------------------------------

variable "aws_region" {
  description = "AWS region for deployment"
  type        = string
  default     = "us-east-1"
}

variable "aws_profile" {
  description = "AWS CLI profile name"
  type        = string
  default     = "default"
}

variable "project_name" {
  description = "Project identifier used in resource naming"
  type        = string
  default     = "ai-document-processor"
}

variable "environment" {
  description = "Deployment environment"
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "uat", "prod"], var.environment)
    error_message = "Environment must be dev, uat, or prod."
  }
}

variable "anthropic_api_key" {
  description = "Anthropic API key for Claude inference"
  type        = string
  sensitive   = true
}

variable "anthropic_model" {
  description = "Claude model to use for extraction"
  type        = string
  default     = "claude-sonnet-4-20250514"
}

variable "max_tokens" {
  description = "Maximum output tokens per extraction"
  type        = number
  default     = 2048
}

variable "lambda_memory" {
  description = "Lambda memory in MB"
  type        = number
  default     = 512
}

variable "lambda_timeout" {
  description = "Lambda timeout in seconds"
  type        = number
  default     = 60
}

variable "log_retention_days" {
  description = "CloudWatch log retention in days"
  type        = number
  default     = 14
}

variable "ses_sender_email" {
  description = "SES verified sender email for notifications"
  type        = string
  default     = "noreply@example.com"
}

locals {
  prefix      = "${var.project_name}-${var.environment}"
  table_name  = "${local.prefix}-documents"
  bucket_name = "${local.prefix}-uploads-${data.aws_caller_identity.current.account_id}"
}

data "aws_caller_identity" "current" {}

# ---------------------------------------------------------------------------
# S3 — Document Upload Bucket
# ---------------------------------------------------------------------------

resource "aws_s3_bucket" "documents" {
  bucket = local.bucket_name
}

resource "aws_s3_bucket_versioning" "documents" {
  bucket = aws_s3_bucket.documents.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket                  = aws_s3_bucket.documents.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_notification" "document_upload" {
  bucket = aws_s3_bucket.documents.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.processor.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "uploads/"
  }

  depends_on = [aws_lambda_permission.s3_invoke]
}

# ---------------------------------------------------------------------------
# DynamoDB — Document Extraction Results
# ---------------------------------------------------------------------------

resource "aws_dynamodb_table" "documents" {
  name             = local.table_name
  billing_mode     = "PAY_PER_REQUEST"
  hash_key         = "document_id"
  stream_enabled   = true
  stream_view_type = "NEW_AND_OLD_IMAGES"

  attribute {
    name = "document_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }

  ttl {
    attribute_name = "expiration_time"
    enabled        = true
  }

  tags = {
    Name = local.table_name
  }
}

# ---------------------------------------------------------------------------
# SES — Email Notifications
# ---------------------------------------------------------------------------

resource "aws_ses_email_identity" "sender" {
  email = var.ses_sender_email
}

# ---------------------------------------------------------------------------
# IAM — Lambda Processor
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "processor" {
  name               = "${local.prefix}-processor-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "processor_permissions" {
  # CloudWatch Logs
  statement {
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.processor.arn}:*"]
  }

  # S3 — read documents
  statement {
    actions = ["s3:GetObject"]
    resources = [
      "${aws_s3_bucket.documents.arn}/uploads/*",
    ]
  }

  # DynamoDB — write extraction results
  statement {
    actions = [
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
    ]
    resources = [aws_dynamodb_table.documents.arn]
  }

  # SES — send notifications
  statement {
    actions = [
      "ses:SendEmail",
      "ses:SendRawEmail",
    ]
    resources = ["*"]
  }

  # SSM Parameter Store — read API key
  statement {
    actions = [
      "ssm:GetParameter",
    ]
    resources = [aws_ssm_parameter.anthropic_api_key.arn]
  }
}

resource "aws_iam_role_policy" "processor" {
  name   = "${local.prefix}-processor-policy"
  role   = aws_iam_role.processor.id
  policy = data.aws_iam_policy_document.processor_permissions.json
}

# ---------------------------------------------------------------------------
# SSM Parameter Store — Anthropic API Key
# ---------------------------------------------------------------------------

resource "aws_ssm_parameter" "anthropic_api_key" {
  name        = "/${var.project_name}/${var.environment}/anthropic-api-key"
  description = "Anthropic API key for Claude extraction"
  type        = "SecureString"
  value       = var.anthropic_api_key

  tags = {
    Name = "${local.prefix}-anthropic-api-key"
  }
}

# ---------------------------------------------------------------------------
# CloudWatch Log Group
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "processor" {
  name              = "/aws/lambda/${local.prefix}"
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------------------
# Lambda Function
# ---------------------------------------------------------------------------

resource "aws_lambda_function" "processor" {
  function_name = local.prefix
  description   = "AI document processor — extracts structured data via Claude"
  runtime       = "python3.11"
  handler       = "handler.lambda_handler"
  memory_size   = var.lambda_memory
  timeout       = var.lambda_timeout
  role          = aws_iam_role.processor.arn

  filename         = "${path.module}/../dist/lambda.zip"
  source_code_hash = fileexists("${path.module}/../dist/lambda.zip") ? filebase64sha256("${path.module}/../dist/lambda.zip") : null

  environment {
    variables = {
      ENVIRONMENT       = var.environment
      DYNAMODB_TABLE    = aws_dynamodb_table.documents.name
      AWS_REGION        = var.aws_region
      ANTHROPIC_MODEL   = var.anthropic_model
      MAX_TOKENS        = tostring(var.max_tokens)
      ANTHROPIC_API_KEY = var.anthropic_api_key
      SES_SENDER_EMAIL  = var.ses_sender_email
      LOG_LEVEL         = var.environment == "prod" ? "WARNING" : "INFO"
    }
  }

  depends_on = [
    aws_iam_role_policy.processor,
    aws_cloudwatch_log_group.processor,
  ]
}

# ---------------------------------------------------------------------------
# Lambda Permissions
# ---------------------------------------------------------------------------

resource "aws_lambda_permission" "s3_invoke" {
  statement_id  = "AllowS3Invoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.processor.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.documents.arn
}

# ---------------------------------------------------------------------------
# CloudWatch Alarms
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "${local.prefix}-processor-errors"
  alarm_description   = "Document processor Lambda errors exceeded threshold"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.processor.function_name
  }
}

resource "aws_cloudwatch_metric_alarm" "lambda_duration" {
  alarm_name          = "${local.prefix}-processor-duration"
  alarm_description   = "Document processor Lambda p99 duration exceeded threshold"
  namespace           = "AWS/Lambda"
  metric_name         = "Duration"
  extended_statistic  = "p99"
  period              = 300
  evaluation_periods  = 2
  threshold           = var.lambda_timeout * 1000 * 0.8 # 80% of timeout
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.processor.function_name
  }
}

resource "aws_cloudwatch_metric_alarm" "dynamodb_throttles" {
  alarm_name          = "${local.prefix}-dynamodb-throttles"
  alarm_description   = "DynamoDB write throttling detected"
  namespace           = "AWS/DynamoDB"
  metric_name         = "WriteThrottleEvents"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    TableName = aws_dynamodb_table.documents.name
  }
}

