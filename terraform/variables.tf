# The same settings as the CloudFormation parameters, with Terraform names.

variable "name_prefix" {
  description = "Prefix for the KMS alias, the secret names and the IAM, Lambda and role names."
  type        = string
  default     = "kiro-otel"
  validation {
    condition     = can(regex("^[a-z0-9-]{1,40}$", var.name_prefix))
    error_message = "Use 1 to 40 lowercase letters, digits and hyphens."
  }
}

variable "dashboard_name" {
  description = "Empty = Kiro-Usage-<Region>. Dashboards are global, so each Region needs its own name."
  type        = string
  default     = ""
}

variable "create_log_group" {
  description = "false = use an existing log group. Bearer token authentication and the stream are set up either way."
  type        = bool
  default     = true
}

variable "log_group_name" {
  type    = string
  default = "/kiro/otel-events"
}

variable "log_stream_name" {
  type    = string
  default = "events"
}

variable "retention_in_days" {
  type    = number
  default = 30
}

variable "configure_kiro_policy" {
  description = "true = merge the seven OpenTelemetry export keys into your Kiro Controls policy and publish it. Nothing else changes."
  type        = bool
  default     = true
}

variable "kiro_policy_id" {
  description = "Controls policy (resource) ID. Empty = the one policy assigned to a Kiro profile."
  type        = string
  default     = ""
}

variable "kiro_profile_id" {
  description = "Kiro profile ID. Needed only if several profiles have policies, or together with kiro_identity_store_id."
  type        = string
  default     = ""
}

variable "kiro_identity_store_id" {
  description = "Only if your policy has rules with a when condition on users or groups, for example d-1234567890."
  type        = string
  default     = ""
}

variable "kiro_on_delete" {
  description = "disable = on destroy, turn the two exports off (only if they still point at these secrets). keep = leave them."
  type        = string
  default     = "disable"
  validation {
    condition     = contains(["disable", "keep"], var.kiro_on_delete)
    error_message = "Use disable or keep."
  }
}

variable "allow_existing_draft" {
  description = "true = publish even if the policy draft holds someone's unpublished changes (they would go live too)."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Tags for every resource."
  type        = map(string)
  default     = { purpose = "kiro-otel" }
}
