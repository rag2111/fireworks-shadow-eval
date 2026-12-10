# =============================================================================
# Fireworks open-weight shadow evaluation - Terraform root module
#
#   - Microsoft Foundry resource (new generation, AIServices kind with projects) + project
#   - Deployments: the customer's current model (primary) + Fireworks open-weight models (+ optional judge)
#   - Azure API Management (new or existing) with the shadow fan-out and tracing policies
#   - Event Hubs hub that receives one JSON trace per LLM call
# =============================================================================

data "azurerm_client_config" "current" {}

resource "random_string" "suffix" {
  length  = 6
  lower   = true
  upper   = false
  numeric = true
  special = false
}

locals {
  suffix              = random_string.suffix.result
  resource_group_name = var.resource_group_name != "" ? var.resource_group_name : "${var.name_prefix}-rg"
  foundry_name        = "${var.name_prefix}-foundry-${local.suffix}"
  eventhub_namespace  = "${var.name_prefix}-eh-${local.suffix}"
  trace_hub_name      = "llm-traces"
}

resource "azurerm_resource_group" "main" {
  name     = local.resource_group_name
  location = var.location
  tags     = var.tags
}

# ----------------------------------------------------------------------------- Event Hubs (trace sink)
resource "azurerm_eventhub_namespace" "traces" {
  name                = local.eventhub_namespace
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "Standard"
  capacity            = 1
  minimum_tls_version = "1.2"
  tags                = var.tags
}

resource "azurerm_eventhub" "traces" {
  name              = local.trace_hub_name
  namespace_id      = azurerm_eventhub_namespace.traces.id
  partition_count   = 2
  message_retention = var.trace_retention_days
}

resource "azurerm_eventhub_authorization_rule" "apim_send" {
  name                = "apim-send"
  namespace_name      = azurerm_eventhub_namespace.traces.name
  eventhub_name       = azurerm_eventhub.traces.name
  resource_group_name = azurerm_resource_group.main.name
  listen              = false
  send                = true
  manage              = false
}

resource "azurerm_eventhub_authorization_rule" "evaluator_listen" {
  name                = "evaluator-listen"
  namespace_name      = azurerm_eventhub_namespace.traces.name
  eventhub_name       = azurerm_eventhub.traces.name
  resource_group_name = azurerm_resource_group.main.name
  listen              = true
  send                = false
  manage              = false
}

resource "azurerm_eventhub_consumer_group" "evaluator" {
  name                = "evaluator"
  namespace_name      = azurerm_eventhub_namespace.traces.name
  eventhub_name       = azurerm_eventhub.traces.name
  resource_group_name = azurerm_resource_group.main.name
}
