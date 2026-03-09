"""
Pydantic models for the Annotated Dependency Graph —
the canonical intermediate representation that flows through the pipeline.

GCP Terraform  →  AnnotatedGraph(cloud=gcp)
                →  AnnotatedGraph(cloud=aws)   (after mapping agent)
                →  AWS Terraform HCL files
"""

from __future__ import annotations
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


class CloudProvider(str, Enum):
    GCP = "gcp"
    AWS = "aws"


class MigrationComplexity(str, Enum):
    LOW = "low"        # Direct 1-to-1 equivalent (e.g. GCS → S3)
    MEDIUM = "medium"  # Equivalent with config translation needed
    HIGH = "high"      # No direct equivalent; architectural decision required


class ResourceNode(BaseModel):
    """
    A single Terraform resource or module, enriched with its full config payload.
    This is the unit the mapping agent operates on.
    """
    # ── Identity ─────────────────────────────────────────────────────────────
    id: str = Field(..., description="Terraform resource address, e.g. google_sql_database_instance.main")
    resource_type: str = Field(..., description="Terraform resource type, e.g. google_sql_database_instance")
    resource_name: str = Field(..., description="Terraform logical name, e.g. main")
    provider: CloudProvider

    # ── Configuration payload ─────────────────────────────────────────────────
    # All attribute values resolved from terraform show -json.
    # Falls back to HCL-parsed values if no state file is available.
    config: dict[str, Any] = Field(default_factory=dict)

    # ── Dependency relationships ──────────────────────────────────────────────
    depends_on: list[str] = Field(
        default_factory=list,
        description="List of resource IDs this node depends on (from terraform graph)"
    )

    # ── Migration metadata (populated by mapping agent) ───────────────────────
    aws_resource_type: str | None = None
    aws_config: dict[str, Any] = Field(default_factory=dict)
    migration_complexity: MigrationComplexity | None = None
    migration_notes: list[str] = Field(default_factory=list)
    requires_manual_review: bool = False


class AnnotatedGraph(BaseModel):
    """
    The full infrastructure graph for one cloud provider.
    Produced by terraform_analyzer (GCP) or mapping_agent (AWS).
    """
    cloud: CloudProvider
    project_id: str
    branch: str

    # Ordered list of nodes (topologically sorted by terraform graph)
    nodes: list[ResourceNode] = Field(default_factory=list)

    # Raw DOT string from `terraform graph` — used to render the visualisation
    dot_source: str = ""

    # Full JSON from `terraform show -json` — preserved for traceability
    tf_show_raw: dict[str, Any] = Field(default_factory=dict)

    # Summary stats (populated after all nodes are added)
    total_resources: int = 0
    high_complexity_count: int = 0
    manual_review_count: int = 0

    def compute_stats(self) -> None:
        self.total_resources = len(self.nodes)
        self.high_complexity_count = sum(
            1 for n in self.nodes if n.migration_complexity == MigrationComplexity.HIGH
        )
        self.manual_review_count = sum(1 for n in self.nodes if n.requires_manual_review)

    def get_node(self, resource_id: str) -> ResourceNode | None:
        return next((n for n in self.nodes if n.id == resource_id), None)

    def topological_order(self) -> list[ResourceNode]:
        """
        Returns nodes in dependency-safe order (dependencies before dependents).
        Uses Kahn's algorithm on the depends_on edges.
        """
        from collections import defaultdict, deque

        in_degree: dict[str, int] = {n.id: 0 for n in self.nodes}
        adj: dict[str, list[str]] = defaultdict(list)

        for node in self.nodes:
            for dep in node.depends_on:
                if dep in in_degree:
                    in_degree[node.id] += 1
                    adj[dep].append(node.id)

        queue = deque([nid for nid, deg in in_degree.items() if deg == 0])
        ordered: list[ResourceNode] = []

        while queue:
            nid = queue.popleft()
            node = self.get_node(nid)
            if node:
                ordered.append(node)
            for child in adj[nid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)

        # Append any remaining nodes (handles cycles gracefully)
        visited = {n.id for n in ordered}
        for node in self.nodes:
            if node.id not in visited:
                ordered.append(node)

        return ordered


class MigrationReport(BaseModel):
    """
    Human-readable migration summary written after Step 3.
    """
    project_id: str
    branch: str
    total_gcp_resources: int
    total_aws_resources: int
    low_complexity: int
    medium_complexity: int
    high_complexity: int
    manual_review_required: list[str] = Field(default_factory=list)
    unmapped_resources: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
