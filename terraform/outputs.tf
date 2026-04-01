output "s3_bucket_name" {
  description = "S3 bucket for document uploads"
  value       = aws_s3_bucket.documents.id
}

output "s3_upload_prefix" {
  description = "S3 prefix where documents should be uploaded"
  value       = "${aws_s3_bucket.documents.id}/uploads/"
}

output "dynamodb_table_name" {
  description = "DynamoDB table for extraction results"
  value       = aws_dynamodb_table.documents.name
}

output "lambda_function_name" {
  description = "Lambda function name"
  value       = aws_lambda_function.processor.function_name
}

output "lambda_function_arn" {
  description = "Lambda function ARN"
  value       = aws_lambda_function.processor.arn
}

output "lambda_role_arn" {
  description = "Lambda execution role ARN"
  value       = aws_iam_role.processor.arn
}

output "cloudwatch_log_group" {
  description = "CloudWatch log group name"
  value       = aws_cloudwatch_log_group.processor.name
}

output "ses_sender_email" {
  description = "SES verified sender email for notifications"
  value       = var.ses_sender_email
}
