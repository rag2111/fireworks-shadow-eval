# =============================================================================
# Inputs. Copy terraform.tfvars.example to terraform.tfvars and edit.
# =============================================================================

variable "subscription_id" {
  description = "Azure subscription that hosts the demo (must have Fireworks.EnableDeploy registered)."
  type        = string
}

variable "location" {
  description = "Region for the Foundry resource, APIM and Event Hubs. Global Standard Fireworks deployments work in every public region; Data Zone Standard only in US regions."
  type        = string
  default     = "swedencentral"
}

variable "name_prefix" {
  description = "Short prefix for resource names (lowercase letters and digits)."
  type        = string
  default     = "fwshadow"
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{2,11}$", var.name_prefix))
    error_message = "name_prefix: 3-12 lowercase letters/digits, starting with a letter."
  }
}

variable "resource_group_name" {
  description = "Resource group to create for the demo. Empty = <name_prefix>-rg."
  type        = string
  default     = ""
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = { workload = "fireworks-shadow-eval", SecurityControl = "Ignore" }
}

# ----------------------------------------------------------------------------- Foundry
variable "foundry_disable_local_auth" {
  description = "true = keyless Foundry (Entra ID only). APIM uses its managed identity and the evaluator uses your az login."
  type        = bool
  default     = true
}

variable "foundry_project_name" {
  description = "Name of the Foundry project created under the Foundry resource."
  type        = string
  default     = "shadow-eval"
}

variable "cognitive_api_version" {
  description = "ARM API version for Microsoft.CognitiveServices resources (account, project, deployments)."
  type        = string
  default     = "2025-06-01"
}

# ----------------------------------------------------------------------------- Primary (current frontier) model
variable "primary_model" {
  description = <<-EOT
    The model the customer uses today.
      source = "foundry"  -> deployed in the new Foundry resource (model_name / model_format / model_version / sku_name / capacity).
      source = "external" -> keep the customer's current endpoint (external_endpoint, external_kind, external_auth) and only
                             put APIM in front of it. Set the key with TF_VAR_primary_external_api_key.
    deployment_name is the name the customer app sends (Azure OpenAI deployment id or "model" field).
  EOT
  type = object({
    source            = optional(string, "foundry")
    deployment_name   = string
    model_name        = optional(string)
    model_format      = optional(string, "OpenAI")
    model_version     = optional(string)
    sku_name          = optional(string, "GlobalStandard")
    capacity          = optional(number, 50)
    rai_policy_name   = optional(string)
    external_endpoint = optional(string, "")
    external_kind     = optional(string, "azure-openai")
    external_auth     = optional(string, "api-key")
  })
  validation {
    condition     = contains(["foundry", "external"], var.primary_model.source)
    error_message = "primary_model.source must be foundry or external."
  }
  validation {
    condition     = contains(["azure-openai", "openai-compatible"], var.primary_model.external_kind)
    error_message = "primary_model.external_kind must be azure-openai or openai-compatible."
  }
  validation {
    condition     = contains(["api-key", "bearer", "managed-identity"], var.primary_model.external_auth)
    error_message = "primary_model.external_auth must be api-key, bearer or managed-identity."
  }
}

variable "primary_external_api_key" {
  description = "Key of the customer's external endpoint (only for primary_model.source = external with api-key/bearer auth)."
  type        = string
  default     = ""
  sensitive   = true
}

# ----------------------------------------------------------------------------- Fireworks open-weight models
variable "shadow_models" {
  description = <<-EOT
    Fireworks models deployed in Foundry that receive shadow copies of every sampled production call.
      name            Foundry deployment name (also the alias shown on the scoreboard).
      model_name      Fireworks catalog name in Foundry, e.g. FW-GLM-5.3 (run scripts/check-readiness.sh to list them).
      model_format    catalog format, "Fireworks" for the FW-* models (the readiness check confirms it).
      model_version   optional; omit to take the catalog default version.
      sku_name        GlobalStandard (any region) or DataZoneStandard (US data zone only).
      capacity        deployment allocation ("Tokens per Minute Rate Limit"); the readiness check prints the unit,
                      default and maximum for each model.
      min_max_tokens  floor applied to max_tokens on shadow calls (reasoning models need room to think).
      extra_body_json JSON merged into each shadow request body, e.g. "{\"reasoning_effort\":\"low\"}".
  EOT
  type = list(object({
    name            = string
    model_name      = string
    model_format    = optional(string, "Fireworks")
    model_version   = optional(string)
    sku_name        = optional(string, "GlobalStandard")
    capacity        = optional(number, 1000)
    min_max_tokens  = optional(number, 4096)
    extra_body_json = optional(string, "{}")
    rai_policy_name = optional(string)
  }))
  validation {
    condition     = length(var.shadow_models) > 0 && alltrue([for m in var.shadow_models : can(regex("^[A-Za-z0-9._-]{2,64}$", m.name))])
    error_message = "Provide at least one shadow model; names may only use letters, digits, '.', '_' and '-'."
  }
  validation {
    condition     = alltrue([for m in var.shadow_models : can(jsondecode(m.extra_body_json))])
    error_message = "extra_body_json must be valid JSON."
  }
}

variable "judge_model" {
  description = "Optional separate judge deployment in the same Foundry resource (recommended: a strong model that is not the production model). null = judge with the primary deployment."
  type = object({
    deployment_name = string
    model_name      = string
    model_format    = optional(string, "OpenAI")
    model_version   = optional(string)
    sku_name        = optional(string, "GlobalStandard")
    capacity        = optional(number, 50)
  })
  default = null
}

# ----------------------------------------------------------------------------- API Management
variable "create_apim" {
  description = "true = create a new APIM instance. false = configure the customer's existing APIM (existing_apim_name / existing_apim_resource_group)."
  type        = bool
  default     = true
}

variable "existing_apim_name" {
  description = "Existing APIM instance (create_apim = false). It needs a system-assigned managed identity."
  type        = string
  default     = ""
}

variable "existing_apim_resource_group" {
  description = "Resource group of the existing APIM instance (create_apim = false)."
  type        = string
  default     = ""
}

variable "apim_sku" {
  description = "SKU for a new APIM. BasicV2 / StandardV2 deploy in minutes; Developer takes 30-45 min."
  type        = string
  default     = "BasicV2"
  validation {
    condition     = contains(["BasicV2", "StandardV2", "Developer", "Basic", "Standard", "Premium"], var.apim_sku)
    error_message = "Unsupported APIM SKU."
  }
}

variable "apim_publisher_email" {
  description = "Publisher e-mail for a new APIM."
  type        = string
  default     = "admin@contoso.com"
}

variable "apim_publisher_name" {
  description = "Publisher name for a new APIM."
  type        = string
  default     = "LLM Shadow Evaluation Demo"
}

variable "deploy_customer_api" {
  description = "Create the customer-llm API that fronts the current model. false = the customer keeps its own API and only adds the include-fragment lines."
  type        = bool
  default     = true
}

variable "customer_api_path" {
  description = "URL path of the customer-llm API. Keep 'openai' so Azure OpenAI SDKs work unchanged."
  type        = string
  default     = "openai"
}

variable "fireworks_api_path" {
  description = "URL path of the open-weight facade API that receives the shadow copies."
  type        = string
  default     = "fireworks"
}

variable "shadow_sample_rate" {
  description = "Percentage (0-100) of production calls mirrored to the Fireworks models."
  type        = number
  default     = 100
  validation {
    condition     = var.shadow_sample_rate >= 0 && var.shadow_sample_rate <= 100
    error_message = "shadow_sample_rate must be between 0 and 100."
  }
}

variable "shadow_timeout_seconds" {
  description = "Timeout for each shadow call (seconds)."
  type        = number
  default     = 180
}

# ----------------------------------------------------------------------------- Tracing
variable "trace_retention_days" {
  description = "Event Hubs message retention (Standard tier: 1-7 days)."
  type        = number
  default     = 7
}
