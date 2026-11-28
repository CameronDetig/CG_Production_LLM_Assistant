variable "use_shared_contract" {
  description = "Enable after the extractor has published the shared SSM contract."
  type        = bool
  default     = false
}

data "aws_ssm_parameter" "shared" {
  count = var.use_shared_contract ? 1 : 0
  name  = "/cg-production/prod/shared/v1"
}

locals {
  shared = var.use_shared_contract ? jsondecode(nonsensitive(data.aws_ssm_parameter.shared[0].value)) : null
  environment = merge({ for key, value in var.lambda_environment : key => value if key != "BEDROCK_MODEL_ID" }, var.use_shared_contract ? {
    DB_HOST          = local.shared.database_host
    DB_PORT          = tostring(local.shared.database_port)
    THUMBNAIL_BUCKET = local.shared.thumbnail_bucket
    } : {}, {
    CHAT_QUOTA_TABLE      = aws_dynamodb_table.chat_quotas.name
    COGNITO_WEB_CLIENT_ID = aws_cognito_user_pool_client.frontend.id
  })
}

output "api_endpoint" {
  value = aws_lambda_function_url.assistant.function_url
}
output "image_uri" {
  value = aws_lambda_function.assistant.image_uri
}
