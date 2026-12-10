output "resource_group" {
  value = azurerm_resource_group.main.name
}

output "foundry_name" {
  value = azapi_resource.foundry.name
}

output "foundry_project" {
  value = azapi_resource.project.name
}

output "foundry_endpoint" {
  description = "Foundry resource endpoint (OpenAI v1 API at <endpoint>/openai/v1)."
  value       = local.foundry_services_endpoint
}

output "primary_deployment" {
  value = var.primary_model.deployment_name
}

output "judge_deployment" {
  description = "Deployment used by the LLM-as-judge (falls back to the primary deployment)."
  value       = var.judge_model != null ? var.judge_model.deployment_name : (local.primary_in_foundry ? var.primary_model.deployment_name : "")
}

output "deployments" {
  description = "Every Foundry deployment: name -> role, model and SKU (used for pricing and the readiness check)."
  value = {
    for k, v in local.all_deployments : k => {
      role       = v.role
      model_name = v.model_name
      format     = v.model_format
      sku_name   = v.sku_name
      capacity   = v.capacity
    }
  }
}

output "shadow_models" {
  description = "Shadow configuration in the JSON shape used by the emulator and the evaluator."
  value = [
    for m in var.shadow_models : {
      alias        = m.name
      modelId      = m.name
      foundryModel = m.model_name
      minMaxTokens = m.min_max_tokens
      extraBody    = jsondecode(m.extra_body_json)
    }
  ]
}

output "apim_name" {
  value = local.apim_name
}

output "apim_resource_group" {
  value = local.apim_rg_name
}

output "apim_gateway_url" {
  value = local.apim_gateway_url
}

output "customer_api_base_url" {
  value = var.deploy_customer_api ? "${local.apim_gateway_url}/${var.customer_api_path}" : ""
}

output "fireworks_api_base_url" {
  value = "${local.apim_gateway_url}/${var.fireworks_api_path}"
}

output "client_subscription_key" {
  description = "APIM key for the customer (test) application."
  value       = var.deploy_customer_api ? random_password.client_key.result : ""
  sensitive   = true
}

output "eventhub_namespace" {
  value = azurerm_eventhub_namespace.traces.name
}

output "eventhub_name" {
  value = azurerm_eventhub.traces.name
}

output "eventhub_listen_connection_string" {
  description = "Listen-only connection string for the trace collector."
  value       = azurerm_eventhub_authorization_rule.evaluator_listen.primary_connection_string
  sensitive   = true
}

output "rendered_fanout_fragment" {
  description = "Rendered llm-shadow-fanout fragment (paste into an existing APIM if you do not let Terraform manage it)."
  value       = local.fanout_fragment_xml
}
