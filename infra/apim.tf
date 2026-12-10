# =============================================================================
# Azure API Management: new instance or the customer's existing one, plus the
# shadow-evaluation configuration (APIs, backends, named values, logger, policies).
# =============================================================================

locals {
  apim_rg_name = var.create_apim ? azurerm_resource_group.main.name : var.existing_apim_resource_group
  apim_name    = var.create_apim ? "${var.name_prefix}-apim-${local.suffix}" : var.existing_apim_name
  apim_id      = "/subscriptions/${var.subscription_id}/resourceGroups/${local.apim_rg_name}/providers/Microsoft.ApiManagement/service/${local.apim_name}"

  # try() picks whichever of the two (new / existing) instances exists.
  apim_gateway_url  = try(azapi_resource.apim[0].output.properties.gatewayUrl, data.azapi_resource.apim_existing[0].output.properties.gatewayUrl)
  apim_principal_id = try(azapi_resource.apim[0].output.identity.principalId, data.azapi_resource.apim_existing[0].output.identity.principalId, "")

  # ---- primary backend --------------------------------------------------------------------
  primary_external_url = trimsuffix(var.primary_model.external_endpoint, "/")
  primary_backend_url = local.primary_in_foundry ? (
    var.primary_model.model_format == "OpenAI" ? "${local.foundry_openai_endpoint}/openai" : "${local.foundry_services_endpoint}/openai"
    ) : (
    var.primary_model.external_kind == "azure-openai" ? "${local.primary_external_url}/openai" : local.primary_external_url
  )
  primary_auth_mode = local.primary_in_foundry ? "managed-identity" : var.primary_model.external_auth

  # ---- policy rendering (same placeholders as tools/render_policies.py) ----------------------
  auth_snippets = {
    "api-key"          = "\t\t<set-header name=\"api-key\" exists-action=\"override\">\n\t\t\t<value>{{primary-api-key}}</value>\n\t\t</set-header>"
    "bearer"           = "\t\t<set-header name=\"api-key\" exists-action=\"delete\" />\n\t\t<set-header name=\"Authorization\" exists-action=\"override\">\n\t\t\t<value>Bearer {{primary-api-key}}</value>\n\t\t</set-header>"
    "managed-identity" = "\t\t<set-header name=\"api-key\" exists-action=\"delete\" />\n\t\t<authentication-managed-identity resource=\"https://cognitiveservices.azure.com\" />"
  }

  shadow_call_tpl = file("${path.module}/policies/shadow-call.xml")
  shadow_calls = join("\n", [
    for m in var.shadow_models : replace(replace(replace(replace(replace(replace(
      local.shadow_call_tpl,
      "__ALIAS__", m.name),
      "__MODEL_ID__", m.name),
      "__MIN_MAX_TOKENS__", tostring(m.min_max_tokens)),
      "__EXTRA_B64__", base64encode(jsonencode(jsondecode(m.extra_body_json)))),
      "__FIREWORKS_PATH__", var.fireworks_api_path),
    "__TIMEOUT__", tostring(var.shadow_timeout_seconds))
  ])

  fanout_fragment_xml = replace(file("${path.module}/policies/fragment-shadow-fanout.xml"), "__SHADOW_CALLS__", local.shadow_calls)
  trace_fragment_xml  = file("${path.module}/policies/fragment-trace-log.xml")
  error_fragment_xml  = file("${path.module}/policies/fragment-trace-error.xml")
  customer_policy_xml = replace(file("${path.module}/policies/customer-api-policy.xml"), "__PRIMARY_AUTH__", local.auth_snippets[local.primary_auth_mode])
  fireworks_policy_xml = replace(replace(file("${path.module}/policies/fireworks-api-policy.xml"),
    "__FW_TIMEOUT__", tostring(var.shadow_timeout_seconds)),
  "__FOUNDRY_AUTH__", local.auth_snippets["managed-identity"])
}

# ----------------------------------------------------------------------------- APIM instance
resource "azapi_resource" "apim" {
  count     = var.create_apim ? 1 : 0
  type      = "Microsoft.ApiManagement/service@2024-05-01"
  name      = local.apim_name
  parent_id = azurerm_resource_group.main.id
  location  = var.location
  tags      = var.tags

  identity {
    type = "SystemAssigned"
  }

  body = {
    sku = {
      name     = var.apim_sku
      capacity = 1
    }
    properties = {
      publisherEmail = var.apim_publisher_email
      publisherName  = var.apim_publisher_name
    }
  }

  response_export_values = ["properties.gatewayUrl", "identity.principalId"]

  timeouts {
    create = "90m"
  }
}

data "azapi_resource" "apim_existing" {
  count                  = var.create_apim ? 0 : 1
  type                   = "Microsoft.ApiManagement/service@2024-05-01"
  resource_id            = local.apim_id
  response_export_values = ["properties.gatewayUrl", "identity.principalId"]
}

resource "terraform_data" "apim_identity_check" {
  input = local.apim_principal_id
  lifecycle {
    precondition {
      condition     = local.apim_principal_id != null && local.apim_principal_id != ""
      error_message = "The APIM instance has no system-assigned managed identity. Enable it (APIM > Security > Managed identities) and re-run."
    }
  }
}

# ----------------------------------------------------------------------------- secrets / keys
resource "random_password" "shadow_key" {
  length  = 40
  special = false
}

resource "random_password" "client_key" {
  length  = 40
  special = false
}

# ----------------------------------------------------------------------------- named values
resource "azurerm_api_management_named_value" "shadow_key" {
  name                = "shadow-subscription-key"
  display_name        = "shadow-subscription-key"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  secret              = true
  value               = random_password.shadow_key.result
  depends_on          = [azapi_resource.apim]
}

resource "azurerm_api_management_named_value" "gateway_url" {
  name                = "apim-gateway-url"
  display_name        = "apim-gateway-url"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  value               = local.apim_gateway_url
  depends_on          = [azapi_resource.apim]
}

resource "azurerm_api_management_named_value" "sample_rate" {
  name                = "shadow-sample-rate"
  display_name        = "shadow-sample-rate"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  value               = tostring(var.shadow_sample_rate)
  depends_on          = [azapi_resource.apim]
}

resource "azurerm_api_management_named_value" "primary_key" {
  count               = var.deploy_customer_api && contains(["api-key", "bearer"], local.primary_auth_mode) ? 1 : 0
  name                = "primary-api-key"
  display_name        = "primary-api-key"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  secret              = true
  value               = var.primary_external_api_key == "" ? "not-set" : var.primary_external_api_key
  depends_on          = [azapi_resource.apim]
}

# ----------------------------------------------------------------------------- Event Hubs logger
resource "azurerm_api_management_logger" "eval" {
  name                = "eval-logger"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  description         = "LLM shadow-evaluation traces"
  buffered            = true

  eventhub {
    name              = azurerm_eventhub.traces.name
    connection_string = azurerm_eventhub_authorization_rule.apim_send.primary_connection_string
  }
  depends_on = [azapi_resource.apim]
}

# ----------------------------------------------------------------------------- backends
resource "azurerm_api_management_backend" "foundry" {
  name                = "foundry-openweight-backend"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  protocol            = "http"
  url                 = "${local.foundry_services_endpoint}/openai"
  description         = "Microsoft Foundry - Fireworks open-weight deployments (OpenAI v1 API)"
  tls {
    validate_certificate_chain = true
    validate_certificate_name  = true
  }
  depends_on = [azapi_resource.apim]
}

resource "azurerm_api_management_backend" "primary" {
  count               = var.deploy_customer_api ? 1 : 0
  name                = "primary-backend"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  protocol            = "http"
  url                 = local.primary_backend_url
  description         = "Customer current (frontier) model"
  tls {
    validate_certificate_chain = true
    validate_certificate_name  = true
  }
  depends_on = [azapi_resource.apim]
}

# ----------------------------------------------------------------------------- policy fragments (rawxml)
resource "azapi_resource" "frag_trace" {
  type      = "Microsoft.ApiManagement/service/policyFragments@2024-05-01"
  name      = "llm-trace-log"
  parent_id = local.apim_id
  body = {
    properties = {
      description = "Logs every LLM call (primary, shadow, direct) to Event Hubs for evaluation"
      format      = "rawxml"
      value       = local.trace_fragment_xml
    }
  }
  depends_on = [azurerm_api_management_logger.eval]
}

resource "azapi_resource" "frag_error" {
  type      = "Microsoft.ApiManagement/service/policyFragments@2024-05-01"
  name      = "llm-trace-error"
  parent_id = local.apim_id
  body = {
    properties = {
      description = "Logs gateway-side LLM call failures to Event Hubs"
      format      = "rawxml"
      value       = local.error_fragment_xml
    }
  }
  depends_on = [azurerm_api_management_logger.eval]
}

resource "azapi_resource" "frag_fanout" {
  type      = "Microsoft.ApiManagement/service/policyFragments@2024-05-01"
  name      = "llm-shadow-fanout"
  parent_id = local.apim_id
  body = {
    properties = {
      description = "Mirrors chat-completions calls to the Fireworks open-weight deployments (fire-and-forget)"
      format      = "rawxml"
      value       = local.fanout_fragment_xml
    }
  }
  depends_on = [
    azurerm_api_management_named_value.shadow_key,
    azurerm_api_management_named_value.gateway_url,
    azurerm_api_management_named_value.sample_rate,
  ]
}

# ----------------------------------------------------------------------------- open-weight facade API
resource "azurerm_api_management_api" "fireworks" {
  name                  = "fireworks-openweight"
  api_management_name   = local.apim_name
  resource_group_name   = local.apim_rg_name
  revision              = "1"
  display_name          = "Fireworks open-weight models (Foundry)"
  path                  = var.fireworks_api_path
  protocols             = ["https"]
  api_type              = "http"
  subscription_required = true
  subscription_key_parameter_names {
    header = "api-key"
    query  = "subscription-key"
  }
  depends_on = [azapi_resource.apim]
}

resource "azurerm_api_management_api_operation" "fireworks_chat" {
  operation_id        = "chat-completions"
  api_name            = azurerm_api_management_api.fireworks.name
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  display_name        = "Chat completions"
  method              = "POST"
  url_template        = "/v1/chat/completions"
}

resource "azapi_resource" "fireworks_policy" {
  type      = "Microsoft.ApiManagement/service/apis/policies@2024-05-01"
  name      = "policy"
  parent_id = "${local.apim_id}/apis/${azurerm_api_management_api.fireworks.name}"
  body = {
    properties = {
      format = "rawxml"
      value  = local.fireworks_policy_xml
    }
  }
  depends_on = [
    azapi_resource.frag_trace,
    azapi_resource.frag_error,
    azurerm_api_management_backend.foundry,
    azurerm_api_management_api_operation.fireworks_chat,
  ]
}

# ----------------------------------------------------------------------------- customer (primary) API
resource "azurerm_api_management_api" "customer" {
  count                 = var.deploy_customer_api ? 1 : 0
  name                  = "customer-llm"
  api_management_name   = local.apim_name
  resource_group_name   = local.apim_rg_name
  revision              = "1"
  display_name          = "Customer LLM (current model + shadow evaluation)"
  path                  = var.customer_api_path
  protocols             = ["https"]
  api_type              = "http"
  subscription_required = true
  subscription_key_parameter_names {
    header = "api-key"
    query  = "subscription-key"
  }
  depends_on = [azapi_resource.apim]
}

resource "azurerm_api_management_api_operation" "customer_deployment_route" {
  count               = var.deploy_customer_api ? 1 : 0
  operation_id        = "chat-completions-deployment"
  api_name            = azurerm_api_management_api.customer[0].name
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  display_name        = "Chat completions (Azure OpenAI deployment route)"
  method              = "POST"
  url_template        = "/deployments/{deployment-id}/chat/completions"
  template_parameter {
    name     = "deployment-id"
    type     = "string"
    required = true
  }
}

resource "azurerm_api_management_api_operation" "customer_v1_route" {
  count               = var.deploy_customer_api ? 1 : 0
  operation_id        = "chat-completions-v1"
  api_name            = azurerm_api_management_api.customer[0].name
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  display_name        = "Chat completions (OpenAI v1 route)"
  method              = "POST"
  url_template        = "/v1/chat/completions"
}

resource "azapi_resource" "customer_policy" {
  count     = var.deploy_customer_api ? 1 : 0
  type      = "Microsoft.ApiManagement/service/apis/policies@2024-05-01"
  name      = "policy"
  parent_id = "${local.apim_id}/apis/${azurerm_api_management_api.customer[0].name}"
  body = {
    properties = {
      format = "rawxml"
      value  = local.customer_policy_xml
    }
  }
  depends_on = [
    azapi_resource.frag_fanout,
    azapi_resource.frag_trace,
    azapi_resource.frag_error,
    azapi_resource.fireworks_policy,
    azurerm_api_management_named_value.primary_key,
    azurerm_api_management_backend.primary,
    azurerm_api_management_api_operation.customer_deployment_route,
    azurerm_api_management_api_operation.customer_v1_route,
  ]
}

# ----------------------------------------------------------------------------- subscriptions
# Internal key used only by the shadow fan-out to call the open-weight facade.
resource "azurerm_api_management_subscription" "shadow" {
  subscription_id     = "shadow-internal"
  display_name        = "Shadow fan-out (internal)"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  api_id              = "${local.apim_id}/apis/${azurerm_api_management_api.fireworks.name}"
  primary_key         = random_password.shadow_key.result
  state               = "active"
  allow_tracing       = false
}

# Key handed to the customer's (test) application.
resource "azurerm_api_management_subscription" "client" {
  count               = var.deploy_customer_api ? 1 : 0
  subscription_id     = "demo-client"
  display_name        = "Customer demo application"
  api_management_name = local.apim_name
  resource_group_name = local.apim_rg_name
  api_id              = "${local.apim_id}/apis/${azurerm_api_management_api.customer[0].name}"
  primary_key         = random_password.client_key.result
  state               = "active"
  allow_tracing       = false
}
