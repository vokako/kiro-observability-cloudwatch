output "dashboard_url" {
  description = "Open this to see Kiro usage"
  value       = "https://${local.region}.console.aws.amazon.com/cloudwatch/home?region=${local.region}#dashboards/dashboard/${aws_cloudwatch_dashboard.usage.dashboard_name}"
}

output "events_secret_arn" {
  description = "Kiro Controls > OpenTelemetry real-time events > Event export credentials"
  value       = aws_secretsmanager_secret.events.arn
}

output "metrics_secret_arn" {
  description = "Kiro Controls > OpenTelemetry metrics > OpenTelemetry credentials (HTTP/protobuf, delta)"
  value       = aws_secretsmanager_secret.metrics.arn
}

output "kiro_policy_id" {
  description = "Kiro Controls policy that was configured (empty with configure_kiro_policy = false)"
  value       = var.configure_kiro_policy ? jsondecode(aws_lambda_invocation.kiro_policy[0].result).PolicyId : ""
}

output "kiro_policy_result" {
  description = "Published revision number, or \"unchanged\" if the policy already had these settings"
  value       = var.configure_kiro_policy ? jsondecode(aws_lambda_invocation.kiro_policy[0].result).Result : ""
}

output "kgl_settings" {
  description = "The keys put under settings (to do it by hand, set configure_kiro_policy = false)"
  value       = join("\n", [for k, v in local.kgl_settings : "${k}: ${v}"])
}
