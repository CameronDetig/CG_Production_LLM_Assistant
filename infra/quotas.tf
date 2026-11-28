resource "aws_dynamodb_table" "chat_quotas" {
  name         = "cg-chatbot-quotas"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "bucket"

  attribute {
    name = "bucket"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_iam_role_policy" "chat_quotas" {
  name = "ChatQuotaCounters"
  role = "cg-chatbot-lambda-role"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Resource = aws_dynamodb_table.chat_quotas.arn
      Action   = ["dynamodb:UpdateItem", "dynamodb:ConditionCheckItem"]
    }]
  })
}
