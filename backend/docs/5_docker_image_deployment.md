> Historical manual setup reference. Use the [Terraform adoption and release guide](../../infra/README.md) for current deployment. Live configuration is recorded in `infra/INVENTORY.md`; older settings below may differ.

# Container Deployment Guide

This guide provides step-by-step instructions for deploying the Lambda function using Docker containers.

## Prerequisites

- Docker installed and running
- AWS CLI configured with credentials
- AWS account ID

## Step 1: Set Environment Variables

Using a bash shell (Linux, macOS, WSL):

```bash
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export REGION="us-east-1"
export REPO_NAME="cg-chatbot"
export FUNCTION_NAME="cg-production-chatbot"
```

## Step 2: Create ECR Repository

```bash
aws ecr create-repository \
    --repository-name $REPO_NAME \
    --region $REGION
```

## Step 3: Build Docker Image

**Important**: Use `docker buildx` with specific flags to ensure Lambda compatibility:

```bash
cd backend
docker buildx build \
  --platform linux/amd64 \
  --provenance=false \
  --sbom=false \
  --load \
  -t $REPO_NAME .
```

> **Why these flags?** AWS Lambda requires Docker v2 manifest format. Without `--provenance=false` and `--sbom=false`, Docker creates OCI manifests that Lambda rejects.

This will:
- Build for x86_64 architecture (required for standard Lambda)
- Install Python dependencies using multi-stage build
- Copy Lambda function code
- Set up the Lambda runtime environment

**Build time**: ~15-20 minutes first time (downloads PyTorch ~2GB + models ~500MB)

## Step 4: Authenticate with ECR

```bash
aws ecr get-login-password --region $REGION | \
    docker login --username AWS --password-stdin \
    $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com
```

## Step 5: Tag and Push Image

```bash
# Tag image
docker tag $REPO_NAME:latest \
    $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest

# Push to ECR
docker push $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest
```

**Upload time**: ~2-5 minutes depending on internet speed

## Step 6: Update Lambda Function

```bash
aws lambda update-function-code \
    --function-name $FUNCTION_NAME \
    --image-uri $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest \
    --region $REGION
```

## Step 7: Configure Lambda Settings

```bash
# Configure memory and timeout for LLM agent with CLIP models
aws lambda update-function-configuration \
    --function-name $FUNCTION_NAME \
    --memory-size 3072 \
    --timeout 300 \
    --region $REGION
```

> **Recommended Settings**:
> - **Memory**: 3072 MB (provides better CPU allocation for model inference)
> - **Timeout**: 300 seconds (5 minutes) for LLM agent workflow with multiple reasoning iterations
> - Models are preloaded during Lambda initialization to reduce cold start impact

## Step 8: Set Environment Variables

```bash
# Source your .env file or set variables manually
aws lambda update-function-configuration \
    --function-name $FUNCTION_NAME \
    --environment "Variables={
        DB_HOST=your-rds-endpoint.us-east-1.rds.amazonaws.com
        DB_NAME=your_database_name
        DB_USER=your_username
        DB_PASSWORD=your_password
        DB_PORT=5432
        CHAT_ENABLED_MODELS=gpt-oss-120b,gpt-oss-20b,claude-haiku-4-5
        THUMBNAIL_BUCKET=cg-production-data-thumbnails
        COGNITO_USER_POOL_ID=us-east-1_abc123xyz
        COGNITO_CLIENT_ID=your-client-id
        COGNITO_REGION=us-east-1
    }" \
    --region $REGION
```

### Under Configuration > RDS databases:
add a connection to the cg-metadate-db database

> **Note**: `AWS_REGION` is automatically set by Lambda and cannot be overridden. Your code will use the region where the Lambda function is deployed.

## Step 9: Test the Function

The image runs a FastAPI server behind the Lambda Web Adapter, so test it over HTTP rather than with a
raw `aws lambda invoke` payload:

```bash
# Through the deployed site (CloudFront -> Lambda Function URL)
curl https://<cloudfront-domain>/api/health   # {"status":"ok"}

# Or the image itself, locally
docker run --rm -p 8080:8080 --env-file .env $REPO_NAME
curl http://localhost:8080/health
```

`python tests/smoke/smoke.py https://<cloudfront-domain>` runs the full post-deploy check.

## Updating the Function

When you make code changes that require a new image to be built, follow these steps:

```bash
# Rebuild image with Lambda-compatible manifest
docker buildx build --platform linux/amd64 --provenance=false --sbom=false --load -t $REPO_NAME .

# Tag and push
docker tag $REPO_NAME:latest \
    $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest

docker push $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest

# Update Lambda
aws lambda update-function-code \
    --function-name $FUNCTION_NAME \
    --image-uri $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest \
    --region $REGION
```

## Troubleshooting

### "Image manifest, config or layer media type is not supported"

This error occurs when Lambda receives an OCI manifest instead of Docker v2 format.

**Solution**: Rebuild with the correct flags:
```bash
docker buildx build \
  --platform linux/amd64 \
  --provenance=false \
  --sbom=false \
  --load \
  -t $REPO_NAME .
```

Then re-tag and push to ECR.

### Build fails with "no space left on device"
```bash
# Clean up Docker
docker system prune -a
```

### Lambda timeout errors
```bash
# Increase timeout to 90 seconds
aws lambda update-function-configuration \
    --function-name $FUNCTION_NAME \
    --timeout 90 \
    --region $REGION
```

### Out of memory errors
```bash
# Increase memory to 3072 MB (max)
aws lambda update-function-configuration \
    --function-name $FUNCTION_NAME \
    --memory-size 3072 \
    --region $REGION
```

### DynamoDB connection timeout

If Lambda is in a VPC (for RDS access), it needs a VPC endpoint to reach DynamoDB.

**Quick fix** - Run the automated setup script:
```bash
cd backend
bash setup_dynamodb_vpc_endpoint.sh
```

**Manual setup**:
```bash
# Get Lambda VPC ID
VPC_ID=$(aws lambda get-function-configuration \
    --function-name $FUNCTION_NAME \
    --query 'VpcConfig.VpcId' \
    --output text)

# Get route tables
ROUTE_TABLES=$(aws ec2 describe-route-tables \
    --filters "Name=vpc-id,Values=$VPC_ID" \
    --query 'RouteTables[*].RouteTableId' \
    --output text)

# Create DynamoDB VPC endpoint (FREE)
aws ec2 create-vpc-endpoint \
    --vpc-id $VPC_ID \
    --service-name com.amazonaws.$REGION.dynamodb \
    --route-table-ids $ROUTE_TABLES \
    --region $REGION
```

See `docs/dynamodb_vpc_endpoint_setup.md` for detailed instructions.

### Cold start too slow
- First request after deployment takes 10-15 seconds (model loading)
- Consider using Lambda Provisioned Concurrency for production
- Or implement lazy loading (load models only when needed)

## Cost Optimization

- **ECR Storage**: ~$0.10/GB/month (~$0.05/month for this image)
- **Lambda**: Same pricing as ZIP deployment
- **Tip**: the release workflow (`deploy-backend.yml`) adds an incrementing version tag (v1, v2, v3, ...) to every image it pushes and never deletes old ones, so apply the lifecycle policy below once so old versions expire automatically instead of accumulating indefinitely:

```bash
# One-time setup: keep only the last 3 tagged images, expire the rest
aws ecr put-lifecycle-policy \
    --repository-name $REPO_NAME \
    --lifecycle-policy-text file://scripts/ecr-lifecycle-policy.json \
    --region $REGION
```

```bash
# List images
aws ecr list-images --repository-name $REPO_NAME --region $REGION

# Delete a specific image manually if needed
aws ecr batch-delete-image \
    --repository-name $REPO_NAME \
    --image-ids imageTag=old-tag \
    --region $REGION
```
