# GCP → AWS Migration Agent

An AI-powered pipeline that automatically migrates Google Cloud Platform infrastructure to AWS by reading Terraform from GitLab, analyzing the resource graph, mapping every GCP service to its AWS equivalent, and generating production-ready AWS Terraform HCL — with human-in-the-loop checkpoints at every stage.

---

## How it works

The pipeline runs four sequential steps, pausing for human approval between each one:

```
GitLab repo (GCP Terraform)
        │
        ▼
[Step 1] GitLabFetcher
  Fetches all .tf / .tfvars files via MCP server (or REST fallback)
        │
        ▼
[Step 2] TerraformAnalyzer
  Runs terraform graph + terraform show -json
  → AnnotatedGraph (GCP) + architecture diagram (PNG)
        │
        ▼  ← AWS Bedrock (Claude 3.5 Sonnet)
[Step 3] MappingAgent
  Maps every GCP resource to its AWS equivalent
  → AnnotatedGraph (AWS) + migration report
        │
        ▼  ← AWS Bedrock (Claude 3.5 Sonnet)
[Step 4] TerraformGenerator
  Generates production-ready AWS Terraform HCL
  → vpc.tf, compute.tf, rds.tf, … + MIGRATION_WARNINGS.md
```

At each checkpoint the agent prints a summary and waits for `y/n` (or `skip` to disable all remaining checkpoints).

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Python 3.11+ | |
| Terraform CLI | Only needed for `terraform graph` / `show -json`; set `USE_TF_BINARY=false` to skip |
| AWS account | Bedrock must be enabled in your region with Claude 3.5 Sonnet access |
| AWS credentials | `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` or an IAM role / instance profile |
| GitLab personal access token | `read_api` + `read_repository` scopes |
| Node.js + npx | For the GitLab MCP server (falls back to python-gitlab REST if unavailable) |

---

## Installation

```bash
# 1. Clone the repository
git clone <repo-url>
cd gcp-aws-migration-agent

# 2. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt
```

---

## Configuration

Copy the example below to a `.env` file in the project root:

```dotenv
# AWS
AWS_REGION=us-east-1
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...

# GitLab
GITLAB_URL=https://gitlab.com          # or your self-hosted URL
GITLAB_TOKEN=glpat-...

# Optional overrides
TERRAFORM_BIN=terraform                # path to terraform binary
USE_TF_BINARY=true                     # set false to use python-hcl2 parser instead
OUTPUT_DIR=./migration_output          # where all outputs are written
GITLAB_MCP_COMMAND=npx -y @modelcontextprotocol/server-gitlab
```

AWS credentials are also picked up automatically from `~/.aws/credentials`, environment variables, or an IAM instance profile.

---

## Usage

```bash
python main.py --project-id <gitlab-project-id> --branch <branch>
```

### Options

| Flag | Default | Description |
|---|---|---|
| `--project-id` | *(required)* | GitLab project ID or `namespace/project` slug |
| `--branch` | `main` | Git branch to read Terraform from |
| `--output-dir` | `./migration_output` | Directory for all generated outputs |
| `--skip-checkpoints` | `false` | Run end-to-end without human review pauses |
| `--start-step` | `1` | Resume from a specific step (1–4) |
| `--log-level` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

### Examples

```bash
# Full run with checkpoints
python main.py --project-id myorg/infra-repo --branch main

# Run without pauses (CI/CD mode)
python main.py --project-id 12345 --branch staging --skip-checkpoints

# Resume from Step 3 (mapping) after fixing Step 2 outputs manually
python main.py --project-id myorg/infra-repo --branch main --start-step 3

# Verbose debug output
python main.py --project-id myorg/infra-repo --branch main --log-level DEBUG
```

---

## Output structure

After a successful run the output directory contains:

```
migration_output/
├── terraform_gcp/            # Fetched GCP Terraform files (Step 1)
├── step2_gcp_graph.json      # Annotated GCP dependency graph
├── step2_gcp_architecture.png
├── step3_aws_graph.json      # Annotated AWS dependency graph
├── step3_aws_architecture.png
├── step3_migration_report.json
├── terraform_aws/            # Generated AWS Terraform (Step 4)
│   ├── provider.tf
│   ├── variables.tf
│   ├── vpc.tf
│   ├── compute.tf
│   ├── rds.tf
│   ├── ...
│   └── MIGRATION_WARNINGS.md # Resources requiring manual decisions
└── checkpoints/              # JSON summaries saved at each step
```

---

## Supported GCP → AWS service mappings

The mapping table in [data/service_mapping.json](data/service_mapping.json) covers:

| GCP resource | AWS resource | Complexity |
|---|---|---|
| `google_compute_instance` | `aws_instance` | Medium |
| `google_compute_network` | `aws_vpc` | Medium |
| `google_compute_subnetwork` | `aws_subnet` | Low |
| `google_compute_firewall` | `aws_security_group` | Medium |
| `google_compute_router` | `aws_route_table` | Medium |
| `google_compute_router_nat` | `aws_nat_gateway` | Low |
| `google_container_cluster` | `aws_eks_cluster` | Medium |
| `google_container_node_pool` | `aws_eks_node_group` | Medium |
| `google_sql_database_instance` | `aws_db_instance` | Medium |
| `google_storage_bucket` | `aws_s3_bucket` | Low |
| `google_pubsub_topic` | `aws_sns_topic` | Medium |
| `google_pubsub_subscription` | `aws_sqs_queue` | Medium |
| `google_cloudfunctions_function` | `aws_lambda_function` | Medium |
| `google_cloud_run_service` | `aws_ecs_service` | High |
| `google_redis_instance` | `aws_elasticache_replication_group` | Low |
| `google_bigtable_instance` | `aws_dynamodb_table` | High |
| `google_spanner_instance` | `aws_rds_cluster` | High |
| `google_service_account` | `aws_iam_role` | Medium |
| `google_kms_crypto_key` | `aws_kms_key` | Low |
| `google_secret_manager_secret` | `aws_secretsmanager_secret` | Low |
| `google_dns_managed_zone` | `aws_route53_zone` | Low |
| `google_artifact_registry_repository` | `aws_ecr_repository` | Low |
| `google_bigquery_dataset` | `aws_glue_catalog_database` | High |
| `google_workflows_workflow` | `aws_sfn_state_machine` | High |

Resources with **High** complexity or no direct equivalent are flagged in `MIGRATION_WARNINGS.md` for human architectural review.

---

## Architecture

```
main.py                  ← CLI orchestrator + checkpoint loop
├── agents/
│   ├── gitlab_fetcher.py      ← Step 1: MCP + REST fallback
│   ├── terraform_analyzer.py  ← Step 2: terraform graph/show wrapper
│   ├── mapping_agent.py       ← Step 3: Bedrock tool-use agent
│   ├── terraform_generator.py ← Step 4: Bedrock tool-use agent
│   └── bedrock_client.py      ← Shared Bedrock agentic loop
├── models/
│   └── graph.py               ← AnnotatedGraph / ResourceNode / MigrationReport
├── tools/
│   ├── graph_processor.py     ← DOT parsing + graphviz rendering
│   └── terraform_runner.py    ← subprocess wrapper for terraform CLI
├── data/
│   └── service_mapping.json   ← GCP → AWS mapping table
├── checkpoints.py             ← Human-in-the-loop pause logic
└── config.py                  ← Environment-driven configuration
```

Both the mapping agent (Step 3) and generator agent (Step 4) run as Bedrock tool-use loops: the model is given a set of typed tools, calls them iteratively to process every resource node, and the loop exits when the model signals completion or reaches the iteration limit.

---

## After migration

1. Review `MIGRATION_WARNINGS.md` for resources that need architectural decisions.
2. Inspect the generated `.tf` files and adjust as needed.
3. Initialize Terraform:
   ```bash
   cd migration_output/terraform_aws
   terraform init
   ```
4. Preview the plan:
   ```bash
   terraform plan
   ```
5. Apply to a non-production environment first:
   ```bash
   terraform apply -var="environment=staging"
   ```

---

## License

MIT
