"""
Step 3 — GCP → AWS Mapping Agent (Bedrock-powered)

For each node in the GCP AnnotatedGraph the agent:
  1. Looks up the GCP resource type in the service mapping table
  2. Calls Bedrock to translate configs (using the mapping as grounding context)
  3. Flags ambiguous mappings for human review
  4. Produces an AWS AnnotatedGraph + DOT visualization

Tool set exposed to the model:
  - lookup_service_mapping   : structured lookup in service_mapping.json
  - map_resource_node        : translate one ResourceNode from GCP → AWS
  - flag_for_review          : mark a node as requiring human decision
  - get_all_gcp_nodes        : retrieve the full list of nodes to process
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

from models.graph import (
    AnnotatedGraph,
    CloudProvider,
    MigrationComplexity,
    MigrationReport,
    ResourceNode,
)
from tools.graph_processor import GraphProcessor
from agents.bedrock_client import BedrockAgentClient, make_tool
from config import config

logger = logging.getLogger(__name__)

# ── System prompt ──────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """You are a cloud infrastructure migration expert specialising in
GCP → AWS Terraform migrations.

Your task: given a GCP infrastructure graph (list of ResourceNode objects),
map every GCP resource to its AWS equivalent using the service mapping table
and your own cloud expertise.

For each node:
1. Call `lookup_service_mapping` to retrieve the canonical mapping.
2. Translate the GCP config attributes to AWS config attributes.
3. Call `map_resource_node` to record the mapping.
4. If the mapping is ambiguous or has HIGH complexity, call `flag_for_review`
   with a clear explanation of the architectural decision required.

Rules:
- Preserve all dependency edges (depends_on) — only the resource types change.
- Do not invent resource IDs; keep the same logical names.
- If a GCP resource has no AWS equivalent, set aws_resource_type to null and flag it.
- Translate config keys and values accurately (e.g. machine_type → instance_type).
- Be precise: include specific values (POSTGRES_14 → postgres/14), not placeholders.
- Process ALL nodes before finishing.
"""


class MappingAgent:

    def __init__(self):
        self._client = BedrockAgentClient(model_id=config.bedrock_model_sonnet)
        self._processor = GraphProcessor()
        self._mapping_table = self._load_mapping_table()
        # Will be populated during the agent run
        self._gcp_graph: AnnotatedGraph | None = None
        self._mapped_nodes: dict[str, dict] = {}  # id → mapped payload
        self._flagged: list[dict] = []

    # ── Public API ─────────────────────────────────────────────────────────────

    def map_to_aws(self, gcp_graph: AnnotatedGraph) -> AnnotatedGraph:
        """
        Runs the Bedrock mapping agent and returns an AWS AnnotatedGraph.
        """
        self._gcp_graph = gcp_graph
        self._mapped_nodes = {}
        self._flagged = []

        user_message = (
            f"Map the following GCP infrastructure graph to AWS.\n\n"
            f"Project: {gcp_graph.project_id}  Branch: {gcp_graph.branch}\n"
            f"Total GCP resources: {gcp_graph.total_resources}\n\n"
            f"Use the provided tools to process each node. "
            f"Call get_all_gcp_nodes first to see the full list."
        )

        self._client.run(
            system_prompt=_SYSTEM_PROMPT,
            user_message=user_message,
            tools=self._build_tools(),
            tool_handler=self._handle_tool,
        )

        return self._build_aws_graph()

    def render_visualization(self, graph: AnnotatedGraph, output_path: Path) -> Path:
        return self._processor.render_visualization(graph, output_path, format="png")

    def build_migration_report(
        self, gcp_graph: AnnotatedGraph, aws_graph: AnnotatedGraph
    ) -> MigrationReport:
        low = sum(
            1 for n in aws_graph.nodes
            if n.migration_complexity == MigrationComplexity.LOW
        )
        mid = sum(
            1 for n in aws_graph.nodes
            if n.migration_complexity == MigrationComplexity.MEDIUM
        )
        high = sum(
            1 for n in aws_graph.nodes
            if n.migration_complexity == MigrationComplexity.HIGH
        )
        return MigrationReport(
            project_id=gcp_graph.project_id,
            branch=gcp_graph.branch,
            total_gcp_resources=gcp_graph.total_resources,
            total_aws_resources=aws_graph.total_resources,
            low_complexity=low,
            medium_complexity=mid,
            high_complexity=high,
            manual_review_required=[n.id for n in aws_graph.nodes if n.requires_manual_review],
            unmapped_resources=[
                n.id for n in aws_graph.nodes if not n.aws_resource_type
            ],
            warnings=[f["reason"] for f in self._flagged],
        )

    # ── Tool definitions ───────────────────────────────────────────────────────

    def _build_tools(self) -> list[dict]:
        return [
            make_tool(
                "get_all_gcp_nodes",
                "Returns the complete list of GCP resource nodes to be mapped.",
                {"type": "object", "properties": {}, "required": []},
            ),
            make_tool(
                "lookup_service_mapping",
                "Looks up the canonical GCP→AWS service mapping for a given GCP resource type.",
                {
                    "type": "object",
                    "properties": {
                        "gcp_resource_type": {
                            "type": "string",
                            "description": "GCP Terraform resource type, e.g. google_compute_instance"
                        }
                    },
                    "required": ["gcp_resource_type"],
                },
            ),
            make_tool(
                "map_resource_node",
                "Records the AWS mapping for a single GCP resource node.",
                {
                    "type": "object",
                    "properties": {
                        "gcp_resource_id": {
                            "type": "string",
                            "description": "Full Terraform address, e.g. google_compute_instance.web"
                        },
                        "aws_resource_type": {
                            "type": "string",
                            "description": "AWS Terraform resource type, e.g. aws_instance. Null if no equivalent."
                        },
                        "aws_config": {
                            "type": "object",
                            "description": "Translated AWS configuration attributes"
                        },
                        "complexity": {
                            "type": "string",
                            "enum": ["low", "medium", "high"],
                            "description": "Migration complexity assessment"
                        },
                        "migration_notes": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of migration notes or warnings"
                        }
                    },
                    "required": ["gcp_resource_id", "aws_resource_type", "aws_config", "complexity"],
                },
            ),
            make_tool(
                "flag_for_review",
                "Flags a resource node as requiring human architectural decision.",
                {
                    "type": "object",
                    "properties": {
                        "gcp_resource_id": {"type": "string"},
                        "reason": {
                            "type": "string",
                            "description": "Clear description of the architectural decision required"
                        },
                        "options": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Available AWS options to choose from"
                        }
                    },
                    "required": ["gcp_resource_id", "reason"],
                },
            ),
        ]

    # ── Tool handler ───────────────────────────────────────────────────────────

    def _handle_tool(self, tool_name: str, tool_input: dict) -> Any:
        match tool_name:
            case "get_all_gcp_nodes":
                return self._tool_get_all_nodes()
            case "lookup_service_mapping":
                return self._tool_lookup_mapping(tool_input["gcp_resource_type"])
            case "map_resource_node":
                return self._tool_map_node(tool_input)
            case "flag_for_review":
                return self._tool_flag_review(tool_input)
            case _:
                raise ValueError(f"Unknown tool: {tool_name}")

    def _tool_get_all_nodes(self) -> list[dict]:
        return [
            {
                "id": n.id,
                "resource_type": n.resource_type,
                "resource_name": n.resource_name,
                "config": n.config,
                "depends_on": n.depends_on,
            }
            for n in self._gcp_graph.nodes
        ]

    def _tool_lookup_mapping(self, gcp_resource_type: str) -> dict:
        mapping = self._mapping_table.get(gcp_resource_type)
        if mapping:
            return mapping
        # Partial match fallback
        for key, val in self._mapping_table.items():
            if gcp_resource_type.startswith(key.split("_")[0]):
                return {"_partial_match": key, **val}
        return {
            "aws_resource_type": None,
            "complexity": "high",
            "requires_manual_review": True,
            "notes": [f"No mapping found for {gcp_resource_type}. Manual mapping required."],
        }

    def _tool_map_node(self, payload: dict) -> dict:
        self._mapped_nodes[payload["gcp_resource_id"]] = payload
        logger.info(
            f"[Mapper] Mapped {payload['gcp_resource_id']} → {payload.get('aws_resource_type')}"
            f" [{payload.get('complexity')}]"
        )
        return {"status": "recorded", "id": payload["gcp_resource_id"]}

    def _tool_flag_review(self, payload: dict) -> dict:
        self._flagged.append(payload)
        # Also update the mapped node's review flag if already mapped
        if payload["gcp_resource_id"] in self._mapped_nodes:
            self._mapped_nodes[payload["gcp_resource_id"]]["requires_manual_review"] = True
        logger.warning(f"[Mapper] Flagged for review: {payload['gcp_resource_id']} — {payload['reason']}")
        return {"status": "flagged"}

    # ── Build final AWS graph ──────────────────────────────────────────────────

    def _build_aws_graph(self) -> AnnotatedGraph:
        aws_nodes: list[ResourceNode] = []

        for gcp_node in self._gcp_graph.nodes:
            mapped = self._mapped_nodes.get(gcp_node.id, {})
            flagged = any(f["gcp_resource_id"] == gcp_node.id for f in self._flagged)

            # Derive AWS resource ID from mapping
            aws_type = mapped.get("aws_resource_type") or gcp_node.resource_type
            aws_id = f"{aws_type}.{gcp_node.resource_name}"

            # Remap depends_on IDs to AWS addresses
            aws_depends_on = [
                self._remap_dep(dep) for dep in gcp_node.depends_on
            ]

            aws_node = ResourceNode(
                id=aws_id,
                resource_type=aws_type,
                resource_name=gcp_node.resource_name,
                provider=CloudProvider.AWS,
                config=gcp_node.config,  # original GCP config preserved for traceability
                depends_on=aws_depends_on,
                aws_resource_type=aws_type,
                aws_config=mapped.get("aws_config", {}),
                migration_complexity=MigrationComplexity(
                    mapped.get("complexity", "medium")
                ),
                migration_notes=mapped.get("migration_notes", []),
                requires_manual_review=flagged or mapped.get("requires_manual_review", False),
            )
            aws_nodes.append(aws_node)

        # Rebuild DOT source with AWS resource IDs for the renderer
        aws_dot = self._rebuild_dot(aws_nodes)

        aws_graph = AnnotatedGraph(
            cloud=CloudProvider.AWS,
            project_id=self._gcp_graph.project_id,
            branch=self._gcp_graph.branch,
            nodes=aws_nodes,
            dot_source=aws_dot,
            tf_show_raw=self._gcp_graph.tf_show_raw,
        )
        aws_graph.compute_stats()
        return aws_graph

    def _remap_dep(self, gcp_dep: str) -> str:
        """Translates a GCP resource ID to its AWS equivalent ID."""
        if gcp_dep in self._mapped_nodes:
            aws_type = self._mapped_nodes[gcp_dep].get("aws_resource_type")
            if aws_type:
                _, name = gcp_dep.split(".", 1)
                return f"{aws_type}.{name}"
        return gcp_dep  # unchanged if not mapped

    @staticmethod
    def _rebuild_dot(nodes: list[ResourceNode]) -> str:
        lines = ['digraph {', '  compound = "true"']
        for node in nodes:
            for dep in node.depends_on:
                lines.append(f'  "{dep}" -> "{node.id}"')
        lines.append("}")
        return "\n".join(lines)

    # ── Load mapping table ─────────────────────────────────────────────────────

    @staticmethod
    def _load_mapping_table() -> dict:
        mapping_path = Path(__file__).parent.parent / "data" / "service_mapping.json"
        with mapping_path.open() as f:
            data = json.load(f)
        # Strip _meta key
        return {k: v for k, v in data.items() if not k.startswith("_")}
