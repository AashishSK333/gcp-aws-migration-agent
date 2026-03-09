"""
Step 4 — AWS Terraform Generator Agent (Bedrock-powered)

Consumes the AWS AnnotatedGraph and generates valid, production-ready
Terraform HCL files in the correct dependency order.

Tool set exposed to the model:
  - get_ordered_nodes          : returns nodes in topological order
  - get_node_detail            : full node payload for a specific resource
  - write_terraform_block      : record a generated HCL block
  - write_provider_block       : record provider/required_providers config
  - write_variable_block       : record a variable declaration
  - mark_complete              : signal that generation is finished
"""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path
from typing import Any

from models.graph import AnnotatedGraph, ResourceNode
from agents.bedrock_client import BedrockAgentClient, make_tool
from config import config

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """You are a senior AWS infrastructure engineer with deep Terraform expertise.

Your task: generate complete, production-ready AWS Terraform HCL from the
provided AWS infrastructure graph.

Instructions:
1. Call get_ordered_nodes to retrieve the full topologically-sorted resource list.
2. For each node call get_node_detail to see its full config.
3. Generate HCL using write_terraform_block for each resource.
4. Group resources by service domain (networking, compute, database, etc.)
   and write them to logically named files (vpc.tf, compute.tf, rds.tf, etc.).
5. Extract repeated values into variables — call write_variable_block for each.
6. Write the provider block via write_provider_block.
7. When all resources are written, call mark_complete.

HCL quality rules:
- Use snake_case for all resource names.
- Reference sibling resources using Terraform interpolation: ${aws_vpc.main.id}
- Add a `tags` block to every taggable resource with at minimum: Name, Environment, ManagedBy=terraform.
- Use `lifecycle { prevent_destroy = true }` on stateful resources (RDS, S3, KMS).
- Wrap sensitive values in `sensitive = true` variables.
- Add inline comments for any migration_notes present on the node.
- Do not use deprecated attributes; use AWS provider v5+ syntax.
"""


class TerraformGenerator:

    def __init__(self):
        self._client = BedrockAgentClient(model_id=config.bedrock_model_sonnet)
        # Will be populated during the agent run
        self._aws_graph: AnnotatedGraph | None = None
        self._hcl_blocks: dict[str, list[str]] = {}   # filename → [hcl blocks]
        self._variables: dict[str, dict] = {}         # var_name → definition
        self._provider_block: str = ""
        self._done: bool = False

    # ── Public API ─────────────────────────────────────────────────────────────

    def generate(self, aws_graph: AnnotatedGraph) -> dict[str, str]:
        """
        Runs the Bedrock generator agent.
        Returns {filename: hcl_content} ready to be written to disk.
        """
        self._aws_graph = aws_graph
        self._hcl_blocks = {}
        self._variables = {}
        self._provider_block = ""
        self._done = False

        user_message = (
            f"Generate AWS Terraform for project '{aws_graph.project_id}' "
            f"(branch: {aws_graph.branch}).\n"
            f"Total resources: {aws_graph.total_resources}\n"
            f"High-complexity nodes requiring care: {aws_graph.high_complexity_count}\n\n"
            "Start by calling get_ordered_nodes."
        )

        self._client.run(
            system_prompt=_SYSTEM_PROMPT,
            user_message=user_message,
            tools=self._build_tools(),
            tool_handler=self._handle_tool,
        )

        return self._assemble_files()

    def save(self, hcl_files: dict[str, str], destination: Path) -> None:
        """Writes all generated .tf files to the destination directory."""
        destination.mkdir(parents=True, exist_ok=True)
        for filename, content in hcl_files.items():
            (destination / filename).write_text(content, encoding="utf-8")
        logger.info(f"[Generator] Saved {len(hcl_files)} Terraform files to {destination}")

    # ── Tool definitions ───────────────────────────────────────────────────────

    def _build_tools(self) -> list[dict]:
        return [
            make_tool(
                "get_ordered_nodes",
                "Returns all AWS resource nodes in topological dependency order (safe for Terraform).",
                {"type": "object", "properties": {}, "required": []},
            ),
            make_tool(
                "get_node_detail",
                "Returns the full detail of a single resource node including its AWS config and migration notes.",
                {
                    "type": "object",
                    "properties": {
                        "resource_id": {
                            "type": "string",
                            "description": "Full AWS resource address, e.g. aws_instance.web"
                        }
                    },
                    "required": ["resource_id"],
                },
            ),
            make_tool(
                "write_terraform_block",
                "Records a generated HCL resource block for a specific .tf file.",
                {
                    "type": "object",
                    "properties": {
                        "filename": {
                            "type": "string",
                            "description": "Target .tf filename, e.g. vpc.tf, compute.tf, rds.tf"
                        },
                        "hcl_block": {
                            "type": "string",
                            "description": "Complete HCL block including resource type and name"
                        }
                    },
                    "required": ["filename", "hcl_block"],
                },
            ),
            make_tool(
                "write_provider_block",
                "Records the provider and required_providers configuration.",
                {
                    "type": "object",
                    "properties": {
                        "hcl_block": {
                            "type": "string",
                            "description": "Complete provider.tf HCL content"
                        }
                    },
                    "required": ["hcl_block"],
                },
            ),
            make_tool(
                "write_variable_block",
                "Records a Terraform variable declaration.",
                {
                    "type": "object",
                    "properties": {
                        "var_name": {"type": "string"},
                        "type": {"type": "string"},
                        "description": {"type": "string"},
                        "default": {},
                        "sensitive": {"type": "boolean"}
                    },
                    "required": ["var_name", "type", "description"],
                },
            ),
            make_tool(
                "mark_complete",
                "Signals that all Terraform blocks have been written.",
                {"type": "object", "properties": {}, "required": []},
            ),
        ]

    # ── Tool handler ───────────────────────────────────────────────────────────

    def _handle_tool(self, tool_name: str, tool_input: dict) -> Any:
        match tool_name:
            case "get_ordered_nodes":
                return self._tool_get_ordered_nodes()
            case "get_node_detail":
                return self._tool_get_node_detail(tool_input["resource_id"])
            case "write_terraform_block":
                return self._tool_write_block(tool_input["filename"], tool_input["hcl_block"])
            case "write_provider_block":
                return self._tool_write_provider(tool_input["hcl_block"])
            case "write_variable_block":
                return self._tool_write_variable(tool_input)
            case "mark_complete":
                self._done = True
                return {"status": "generation_complete"}
            case _:
                raise ValueError(f"Unknown tool: {tool_name}")

    def _tool_get_ordered_nodes(self) -> list[dict]:
        ordered = self._aws_graph.topological_order()
        return [
            {
                "id": n.id,
                "resource_type": n.resource_type,
                "resource_name": n.resource_name,
                "depends_on": n.depends_on,
                "migration_complexity": n.migration_complexity.value if n.migration_complexity else "medium",
                "requires_manual_review": n.requires_manual_review,
                "migration_notes": n.migration_notes,
            }
            for n in ordered
        ]

    def _tool_get_node_detail(self, resource_id: str) -> dict:
        node = self._aws_graph.get_node(resource_id)
        if not node:
            return {"error": f"Node {resource_id} not found"}
        return {
            "id": node.id,
            "resource_type": node.resource_type,
            "resource_name": node.resource_name,
            "gcp_config": node.config,
            "aws_config": node.aws_config,
            "depends_on": node.depends_on,
            "migration_complexity": node.migration_complexity.value if node.migration_complexity else "medium",
            "migration_notes": node.migration_notes,
            "requires_manual_review": node.requires_manual_review,
        }

    def _tool_write_block(self, filename: str, hcl_block: str) -> dict:
        if not filename.endswith(".tf"):
            filename = filename + ".tf"
        self._hcl_blocks.setdefault(filename, []).append(hcl_block.strip())
        logger.debug(f"[Generator] Block written → {filename}")
        return {"status": "written", "file": filename}

    def _tool_write_provider(self, hcl_block: str) -> dict:
        self._provider_block = hcl_block.strip()
        return {"status": "provider_written"}

    def _tool_write_variable(self, var_def: dict) -> dict:
        self._variables[var_def["var_name"]] = var_def
        return {"status": "variable_written", "name": var_def["var_name"]}

    # ── Assemble final file map ────────────────────────────────────────────────

    def _assemble_files(self) -> dict[str, str]:
        files: dict[str, str] = {}

        # provider.tf
        if self._provider_block:
            files["provider.tf"] = self._provider_block + "\n"
        else:
            files["provider.tf"] = _DEFAULT_PROVIDER_TF

        # variables.tf
        if self._variables:
            var_blocks = [self._render_variable(name, defn) for name, defn in self._variables.items()]
            files["variables.tf"] = "\n\n".join(var_blocks) + "\n"

        # Domain-specific .tf files
        for filename, blocks in self._hcl_blocks.items():
            header = f"# Generated by GCP→AWS Migration Agent\n# Project: {self._aws_graph.project_id}\n\n"
            files[filename] = header + "\n\n".join(blocks) + "\n"

        # migration_warnings.tf.md (human reference — not valid HCL)
        warnings = [n for n in self._aws_graph.nodes if n.requires_manual_review]
        if warnings:
            files["MIGRATION_WARNINGS.md"] = self._render_warnings(warnings)

        return files

    @staticmethod
    def _render_variable(name: str, defn: dict) -> str:
        lines = [f'variable "{name}" {{']
        lines.append(f'  type        = {defn.get("type", "string")}')
        lines.append(f'  description = "{defn.get("description", "")}"')
        if defn.get("default") is not None:
            default = defn["default"]
            if isinstance(default, str):
                lines.append(f'  default     = "{default}"')
            else:
                lines.append(f'  default     = {default}')
        if defn.get("sensitive"):
            lines.append("  sensitive   = true")
        lines.append("}")
        return "\n".join(lines)

    @staticmethod
    def _render_warnings(flagged_nodes: list[ResourceNode]) -> str:
        lines = [
            "# Migration Warnings — Manual Review Required",
            "# These resources require architectural decisions before applying Terraform.",
            "",
        ]
        for node in flagged_nodes:
            lines.append(f"## {node.id}")
            lines.append(f"**AWS Resource Type:** {node.aws_resource_type or 'UNMAPPED'}")
            lines.append(f"**Complexity:** {node.migration_complexity.value if node.migration_complexity else 'unknown'}")
            lines.append("")
            for note in node.migration_notes:
                lines.append(f"- {note}")
            lines.append("")
        return "\n".join(lines)


# ── Default provider block ─────────────────────────────────────────────────────

_DEFAULT_PROVIDER_TF = textwrap.dedent("""\
    terraform {
      required_version = ">= 1.6.0"

      required_providers {
        aws = {
          source  = "hashicorp/aws"
          version = "~> 5.0"
        }
      }

      # TODO: configure remote backend
      # backend "s3" {
      #   bucket = "your-terraform-state-bucket"
      #   key    = "migration/terraform.tfstate"
      #   region = "us-east-1"
      # }
    }

    provider "aws" {
      region = var.aws_region

      default_tags {
        tags = {
          ManagedBy   = "terraform"
          MigratedFrom = "gcp"
          Environment  = var.environment
        }
      }
    }
""")
