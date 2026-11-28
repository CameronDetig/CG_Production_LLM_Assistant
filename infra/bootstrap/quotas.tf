resource "aws_iam_role_policy" "apply_chat_quotas" {
  name = "ManageChatQuotaTable"
  role = aws_iam_role.apply.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["dynamodb:CreateTable", "dynamodb:UpdateTimeToLive", "dynamodb:TagResource", "dynamodb:UntagResource"]
      Resource = "arn:aws:dynamodb:us-east-1:001879457662:table/cg-chatbot-quotas"
    }]
  })
}
