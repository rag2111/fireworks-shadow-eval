# =============================================================================
# Microsoft Foundry (new generation): Foundry resource + project + model deployments
# Prerequisite for the FW-* models: the subscription has the Fireworks.EnableDeploy
# preview feature registered (scripts/check-readiness.sh checks and can register it).
# =============================================================================

locals {
  primary_in_foundry = var.primary_model.source == "foundry"

  # One map for every deployment so they can be created in a deterministic order.
  primary_deployment = local.primary_in_foundry ? {
    (var.primary_model.deployment_name) = {
      role            = "primary"
      model_format    = var.primary_model.model_format
      model_name      = coalesce(var.primary_model.model_name, var.primary_model.deployment_name)
      model_version   = var.primary_model.model_version
      sku_name        = var.primary_model.sku_name
      capacity        = var.primary_model.capacity
      rai_policy_name = var.primary_model.rai_policy_name
    }
  } : {}

  judge_deployment = var.judge_model == null ? {} : {
    (var.judge_model.deployment_name) = {
      role            = "judge"
      model_format    = var.judge_model.model_format
      model_name      = var.judge_model.model_name
      model_version   = var.judge_model.model_version
      sku_name        = var.judge_model.sku_name
      capacity        = var.judge_model.capacity
      rai_policy_name = null
    }
  }

  shadow_deployments = {
    for m in var.shadow_models : m.name => {
      role            = "shadow"
      model_format    = m.model_format
      model_name      = m.model_name
      model_version   = m.model_version
      sku_name        = m.sku_name
      capacity        = m.capacity
      rai_policy_name = m.rai_policy_name
    }
  }

  all_deployments = merge(local.primary_deployment, local.judge_deployment, local.shadow_deployments)

  foundry_services_endpoint = "https://${local.foundry_name}.services.ai.azure.com"
  foundry_openai_endpoint   = "https://${local.foundry_name}.openai.azure.com"
}

resource "azapi_resource" "foundry" {
  type      = "Microsoft.CognitiveServices/accounts@${var.cognitive_api_version}"
  name      = local.foundry_name
  parent_id = azurerm_resource_group.main.id
  location  = var.location
  tags      = var.tags

  identity {
    type = "SystemAssigned"
  }

  body = {
    kind = "AIServices"
    sku  = { name = "S0" }
    properties = {
      allowProjectManagement = true
      customSubDomainName    = local.foundry_name
      disableLocalAuth       = var.foundry_disable_local_auth
      publicNetworkAccess    = "Enabled"
    }
  }

  response_export_values = ["properties.endpoint", "properties.endpoints"]
}

resource "azapi_resource" "project" {
  type      = "Microsoft.CognitiveServices/accounts/projects@${var.cognitive_api_version}"
  name      = var.foundry_project_name
  parent_id = azapi_resource.foundry.id
  location  = var.location
  tags      = var.tags

  identity {
    type = "SystemAssigned"
  }

  body = {
    properties = {
      displayName = "Fireworks shadow evaluation"
      description = "Primary model + Fireworks open-weight models compared through APIM shadow traffic"
    }
  }
}

# Deployments on one Foundry resource cannot be created in parallel (the service answers
# 409 / RequestConflict). The retry block absorbs that; deploy.sh also uses -parallelism=4.
resource "azapi_resource" "deployment" {
  for_each  = local.all_deployments
  type      = "Microsoft.CognitiveServices/accounts/deployments@${var.cognitive_api_version}"
  name      = each.key
  parent_id = azapi_resource.foundry.id

  body = {
    sku = {
      name     = each.value.sku_name
      capacity = each.value.capacity
    }
    properties = merge(
      {
        model = merge(
          { format = each.value.model_format, name = each.value.model_name },
          each.value.model_version == null ? {} : { version = each.value.model_version }
        )
        versionUpgradeOption = "NoAutoUpgrade"
      },
      each.value.rai_policy_name == null ? {} : { raiPolicyName = each.value.rai_policy_name }
    )
  }

  retry = {
    error_message_regex  = ["RequestConflict", "AnotherOperationInProgress", "another operation", "Conflict"]
    interval_seconds     = 15
    max_interval_seconds = 120
  }

  timeouts {
    create = "60m"
    update = "60m"
  }

  depends_on = [azapi_resource.project]

  lifecycle {
    precondition {
      condition     = each.value.role != "primary" || var.primary_model.model_name != null
      error_message = "primary_model.model_name is required when primary_model.source = \"foundry\"."
    }
  }
}

# ----------------------------------------------------------------------------- data-plane access
# "Cognitive Services User" (built-in role, id is stable across tenants): inference on every model
# deployed in the Foundry resource, OpenAI and Fireworks alike. Assigning roles needs Owner or
# User Access Administrator on the resource group.
locals {
  cognitive_services_user_role_id = "/subscriptions/${var.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/a97b65f3-24c7-4388-baec-2e87135dc908"
}

# APIM calls Foundry with its managed identity.
resource "azurerm_role_assignment" "apim_foundry_user" {
  scope                            = azapi_resource.foundry.id
  role_definition_id               = local.cognitive_services_user_role_id
  principal_id                     = local.apim_principal_id
  principal_type                   = "ServicePrincipal"
  skip_service_principal_aad_check = true
  depends_on                       = [terraform_data.apim_identity_check]
}

# The person running the demo calls the judge model with az login (keyless).
resource "azurerm_role_assignment" "deployer_foundry_user" {
  scope              = azapi_resource.foundry.id
  role_definition_id = local.cognitive_services_user_role_id
  principal_id         = data.azurerm_client_config.current.object_id
}
