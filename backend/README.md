> Historical manual setup reference. Use the [Terraform adoption and release guide](../infra/README.md) for current deployment. Live configuration is recorded in `infra/INVENTORY.md`; older settings below may differ.

# Quick Start Guide - Lambda Backend

## Overview

Production-ready Lambda chatbot backend with semantic search for CG production assets.

**Key Features:**
- ✅ Semantic text search (all-MiniLM-L6-v2, 384 dims)
- ✅ Visual search with CLIP (512 dims) 
- ✅ Streaming AI responses (Llama 3.2 via Bedrock)
- ✅ Hybrid search (semantic + keyword fallback)

---

## Database Schema

### Main Table: `files`
Core metadata + `metadata_embedding` (Vector 384)

### Type-Specific Tables:
- `images` - width, height, mode, `visual_embedding` (Vector 512)
- `videos` - duration, fps, codec, `visual_embedding` (Vector 512)
- `blend_files` - render_engine, resolution, objects, `visual_embedding` (Vector 512)

See [docs/SCHEMA.md](docs/SCHEMA.md) for details.

---

## Project Structure

The container runs `api_app.py`, a FastAPI app, with uvicorn. The AWS Lambda Web Adapter
(copied into `/opt/extensions` by the `Dockerfile`) turns each Lambda invocation into an HTTP request
to that server, so there is no Lambda handler function. The routes are documented in [`docs/api.md`](../docs/api.md).

| Path | Purpose |
|------|---------|
| `api_app.py` | FastAPI app: auth, chat (SSE stream), conversations, filters, warmup, health |
| `src/core/chat_agent.py` | LangGraph agent that plans, generates and checks SQL; prompt context in `semantic_file.yaml` |
| `src/core/download_models.py` | Downloads the embedding models into the image at build time |
| `src/services/database.py` | PostgreSQL pools, read-only SQL execution, filter options |
| `src/services/search_filters.py` | Applies show/file-type filters to generated SQL |
| `src/services/embeddings.py` | Text (MiniLM) and image (CLIP) embeddings |
| `src/services/bedrock_client.py` | Bedrock model calls, streaming and not |
| `src/services/conversations.py` | DynamoDB conversation history |
| `src/services/streaming.py` | SSE formatting and JSON/DynamoDB value conversion |
| `src/services/s3_thumbnail_utils.py` | Presigned thumbnail and download URLs |
| `src/services/warmup.py` | Pre-loads models and database pools after login |
| `src/auth/cognito.py` | Cognito token validation, sign-in and sign-up |
| `scripts/` | Local model download, OpenAPI export, ECR lifecycle policy |

---

## Deployment (Container Required)

### Why Container?
Embedding models (~500MB) exceed Lambda's 250MB ZIP limit.

### Quick Deploy

```bash
# Set variables
export AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export REGION="us-east-1"
export REPO_NAME="cg-chatbot"

# Create ECR repo
aws ecr create-repository --repository-name $REPO_NAME --region $REGION

# Build with Lambda-compatible manifest (IMPORTANT!)
docker buildx build --platform linux/amd64 --provenance=false --sbom=false --load -t $REPO_NAME .

# Login to ECR
aws ecr get-login-password --region $REGION | \
    docker login --username AWS --password-stdin \
    $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com

# Tag and push
docker tag $REPO_NAME:latest \
    $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest
docker push $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest

# Update Lambda
aws lambda update-function-code \
    --function-name cg-production-chatbot \
    --image-uri $AWS_ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/$REPO_NAME:latest
```

> **Note**: The `--provenance=false --sbom=false` flags are required to create Docker v2 manifests that Lambda accepts. Without these, you'll get "image manifest media type not supported" errors.

---

## Configuration

### Environment Variables

Copy `.env.example` to `.env` and fill in:

```bash
DB_HOST=your-rds-endpoint.us-east-1.rds.amazonaws.com
DB_NAME=your_database_name
DB_USER=your_username
DB_PASSWORD=your_password
DB_PORT=5432
CHAT_ENABLED_MODELS=gpt-oss-120b,gpt-oss-20b,claude-haiku-4-5
```

> **Note**: `AWS_REGION` is automatically set by Lambda. Only set it in `.env` for local testing.

### Lambda Settings

- **Memory**: 3072 MB (for embedding models)
- **Timeout**: 120 seconds
- **Runtime**: Container (Python 3.11 base)
- **Network**: No VPC (public internet access)

---

## Network Architecture

### Current Setup: Lambda Outside VPC ✅

**Benefits**:
- ✅ Full internet access (AWS services + external APIs)
- ✅ No additional networking costs ($0/month)
- ✅ Simpler configuration
- ✅ Faster cold starts

**Database Access**:
- RDS is publicly accessible
- Security Group restricts access
- SSL/TLS encryption enabled

**See**: [docs/vpc_connectivity_guide.md](docs/vpc_connectivity_guide.md) for VPC options and cost comparison.

---

## Testing

### Local server

```bash
pip install -r requirements-dev.txt   # Python 3.11 or 3.12; see docs/testing.md
cp .env.example .env
# Edit .env with your credentials, then load it into the shell
set -a; source .env; set +a
uvicorn api_app:app --reload --port 8080
curl http://localhost:8080/health
```

Authenticated routes need a Cognito token in `Authorization: Bearer <token>`; see [`docs/api.md`](../docs/api.md).
Service checks and an end-to-end chat script live in `tests/backend/integration/` (see [`docs/testing.md`](../docs/testing.md)).

---

## LangSmith Tracing (Optional)

Enable observability for debugging and monitoring LangGraph agent execution.

### Setup

1. Create account at [smith.langchain.com](https://smith.langchain.com/)
2. Create a project (e.g., "cg-production-assistant")
3. Generate an API key from Settings → API Keys
4. Add to `.env`:

```bash
LANGCHAIN_TRACING_V2=true
LANGCHAIN_ENDPOINT=https://api.smith.langchain.com
LANGCHAIN_API_KEY=lsv2_pt_your_api_key_here
LANGCHAIN_PROJECT=cg-production-assistant
```

### What You Get

- Complete agent execution flow visualization
- LLM prompts and responses
- SQL queries and results
- Node-by-node timing
- Error stacktraces

### Lambda Deployment

Add the same environment variables to your Lambda function configuration.

To disable: set `LANGCHAIN_TRACING_V2=false` or remove the variables.

## How It Works

### Query Flow

1. **User Query** → API Gateway
2. **Generate Embedding** (all-MiniLM-L6-v2)
3. **Vector Search** (pgvector cosine similarity on `files.metadata_embedding`)
4. **Build Context** (format metadata for Llama)
5. **Stream Response** (Bedrock Llama 3.2 via SSE)

### Search Strategies

**Semantic Search** (default):
```sql
SELECT * FROM files
WHERE metadata_embedding IS NOT NULL
ORDER BY metadata_embedding <=> query_embedding
LIMIT 10
```

**Visual Search**:
```sql
SELECT * FROM images/videos/blend_files
WHERE visual_embedding IS NOT NULL
ORDER BY visual_embedding <=> clip_embedding
LIMIT 10
```

**Keyword Fallback**:
```sql
SELECT * FROM files
WHERE file_name ILIKE '%keyword%'
   OR metadata_json::text ILIKE '%keyword%'
```

---

## Cost Estimate

**Monthly (1,000 queries):**
- Lambda: ~$0.50
- API Gateway: ~$0.004
- Bedrock (Llama 3.2 11B): ~$1.13
- RDS PostgreSQL: ~$15
- ECR Storage: ~$0.05
- **Total: ~$16.67/month**

---

## Next Steps

1. ✅ Deploy Lambda function (container)
2. ✅ Build web frontend
3. ⏳ Create Blender plugin
4. ⏳ Test end-to-end workflow

---

## Troubleshooting

**"Image manifest media type not supported"?**
- Lambda rejects OCI manifests (Docker Buildx default)
- Rebuild with: `docker buildx build --platform linux/amd64 --provenance=false --sbom=false --load -t $REPO_NAME .`
- Then re-tag and push to ECR

**Cold start slow?**
- First request loads models (~10-15s)
- Subsequent requests are fast (<2s)
- Consider Provisioned Concurrency for production

**Database connection errors?**
- Check RDS security group allows Lambda
- Verify environment variables
- Check CloudWatch logs

**Bedrock access denied?**
- Enable model access in Bedrock console
- Check IAM policy includes `bedrock:InvokeModelWithResponseStream`

---

## Support

- **Schema**: [docs/SCHEMA.md](docs/SCHEMA.md)
- **Deployment**: See Dockerfile and deploy commands above
- **Logs**: CloudWatch → Lambda → cg-production-chatbot
