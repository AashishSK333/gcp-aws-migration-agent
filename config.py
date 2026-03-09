import os
from pathlib import Path
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()


@dataclass
class Config:
    # ── AWS Bedrock ─────────────────────────────────────────────────────────
    bedrock_region: str = os.getenv("AWS_REGION", "us-east-1")
    # Analyst + generator steps use Sonnet (reasoning-heavy)
    bedrock_model_sonnet: str = "anthropic.claude-3-5-sonnet-20241022-v2:0"
    # Quick tool-dispatch calls can use Haiku
    bedrock_model_haiku: str = "anthropic.claude-3-5-haiku-20241022-v1:0"

    # ── GitLab ───────────────────────────────────────────────────────────────
    gitlab_url: str = os.getenv("GITLAB_URL", "https://gitlab.com")
    gitlab_token: str = os.getenv("GITLAB_TOKEN", "")
    # Path or npx command that starts the GitLab MCP server process
    gitlab_mcp_command: str = os.getenv(
        "GITLAB_MCP_COMMAND", "npx -y @modelcontextprotocol/server-gitlab"
    )

    # ── Terraform ────────────────────────────────────────────────────────────
    terraform_bin: str = os.getenv("TERRAFORM_BIN", "terraform")
    # If False, fall back to python-hcl2 parsing (no tf binary needed)
    use_terraform_binary: bool = os.getenv("USE_TF_BINARY", "true").lower() == "true"

    # ── Paths ────────────────────────────────────────────────────────────────
    output_dir: Path = field(default_factory=lambda: Path(
        os.getenv("OUTPUT_DIR", "./migration_output")
    ))
    data_dir: Path = field(default_factory=lambda: Path(__file__).parent / "data")

    # ── Agent loop ───────────────────────────────────────────────────────────
    max_agent_iterations: int = 20
    temperature: float = 0.0


config = Config()
