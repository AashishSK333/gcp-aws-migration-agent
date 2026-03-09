"""
Merges the DOT topology from `terraform graph` with the config payload
from `terraform show -json` into an AnnotatedGraph.

Also renders the DOT source to PNG/SVG for human review.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import graphviz

from models.graph import AnnotatedGraph, CloudProvider, ResourceNode


class GraphProcessor:

    # ── Build annotated graph ──────────────────────────────────────────────────

    def build_annotated_graph(
        self,
        dot_source: str,
        show_json: dict[str, Any],
        cloud: CloudProvider,
        project_id: str,
        branch: str,
    ) -> AnnotatedGraph:
        """
        Merges the DOT dependency topology with configuration values
        extracted from `terraform show -json` (or HCL fallback).
        """
        # 1. Parse dependency edges from DOT
        edges = self._parse_dot_edges(dot_source)

        # 2. Build in-degree map → identifies all resource IDs
        all_node_ids: set[str] = set()
        adj: dict[str, list[str]] = {}
        for src, dst in edges:
            all_node_ids.add(src)
            all_node_ids.add(dst)
            adj.setdefault(dst, []).append(src)  # dst depends_on src

        # 3. Extract config map from terraform show -json
        config_map = self._extract_config_map(show_json)

        # 4. Build ResourceNode list
        nodes: list[ResourceNode] = []
        for node_id in all_node_ids:
            res_type, res_name = self._split_address(node_id)
            if not res_type:
                continue  # skip provider/meta nodes

            node = ResourceNode(
                id=node_id,
                resource_type=res_type,
                resource_name=res_name,
                provider=cloud,
                config=config_map.get(node_id, {}),
                depends_on=adj.get(node_id, []),
            )
            nodes.append(node)

        graph = AnnotatedGraph(
            cloud=cloud,
            project_id=project_id,
            branch=branch,
            nodes=nodes,
            dot_source=dot_source,
            tf_show_raw=show_json,
        )
        graph.compute_stats()
        return graph

    # ── Render DOT visualization ───────────────────────────────────────────────

    def render_visualization(
        self,
        graph: AnnotatedGraph,
        output_path: Path,
        format: str = "png",
    ) -> Path:
        """
        Renders the annotated graph to a PNG/SVG with:
          - Node labels showing resource type + name
          - Color coding by service category (network=blue, db=orange, etc.)
          - Dependency edges
        """
        dot = graphviz.Digraph(
            name=f"{graph.cloud.value}_architecture",
            graph_attr={
                "rankdir": "LR",
                "splines": "ortho",
                "nodesep": "0.8",
                "ranksep": "1.2",
                "fontname": "Helvetica",
            },
            node_attr={
                "shape": "box",
                "style": "filled,rounded",
                "fontname": "Helvetica",
                "fontsize": "10",
            },
        )

        # Group nodes by service category
        for node in graph.nodes:
            category = self._categorise(node.resource_type)
            color = _CATEGORY_COLORS.get(category, "#f5f5f5")
            label = f"{node.resource_type}\n{node.resource_name}"

            # Add migration complexity badge for AWS graphs
            if node.migration_complexity:
                badge = _COMPLEXITY_BADGE.get(node.migration_complexity.value, "")
                label = f"{label}\n{badge}"

            dot.node(node.id, label=label, fillcolor=color)

        # Add dependency edges
        for node in graph.nodes:
            for dep in node.depends_on:
                dot.edge(dep, node.id)

        # Save — graphviz appends the format extension automatically
        base = output_path.with_suffix("")
        dot.render(str(base), format=format, cleanup=True)
        rendered_path = output_path.with_suffix(f".{format}")
        return rendered_path

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _parse_dot_edges(self, dot_source: str) -> list[tuple[str, str]]:
        """
        Extracts (source, destination) pairs from a DOT digraph string.
        Handles both quoted and unquoted identifiers.
        """
        edge_pattern = re.compile(
            r'"?([^";\n\[\]{}]+?)"?\s*->\s*"?([^";\n\[\]{}]+?)"?'
            r'\s*(?:\[.*?\])?\s*;?',
            re.MULTILINE,
        )
        edges = []
        for match in edge_pattern.finditer(dot_source):
            src = match.group(1).strip()
            dst = match.group(2).strip()
            # Skip Terraform meta-nodes (provider, module meta, etc.)
            if not _is_meta_node(src) and not _is_meta_node(dst):
                edges.append((src, dst))
        return edges

    def _extract_config_map(self, show_json: dict[str, Any]) -> dict[str, dict]:
        """
        Builds a {resource_address: config_dict} from terraform show -json output.
        Handles both plan format and state format.
        """
        config_map: dict[str, dict] = {}

        # ── State format ────────────────────────────────────────────────────
        resources = (
            show_json
            .get("values", {})
            .get("root_module", {})
            .get("resources", [])
        )
        for res in resources:
            addr = res.get("address", "")
            if addr:
                config_map[addr] = res.get("values", {})

        # ── Plan format (resource_changes) ──────────────────────────────────
        for change in show_json.get("resource_changes", []):
            addr = change.get("address", "")
            after = change.get("change", {}).get("after", {}) or {}
            if addr and after:
                config_map.setdefault(addr, after)

        # ── HCL fallback format ─────────────────────────────────────────────
        for res in show_json.get("values", {}).get("root_module", {}).get("resources", []):
            addr = res.get("address", "")
            if addr and addr not in config_map:
                config_map[addr] = res.get("values", {})

        return config_map

    @staticmethod
    def _split_address(address: str) -> tuple[str, str]:
        """
        Splits 'google_compute_instance.web' → ('google_compute_instance', 'web').
        Returns ('', '') for provider/meta addresses.
        """
        parts = address.split(".")
        if len(parts) >= 2:
            return parts[0], parts[1]
        return "", ""

    @staticmethod
    def _categorise(resource_type: str) -> str:
        for category, prefixes in _CATEGORY_PREFIXES.items():
            for prefix in prefixes:
                if prefix in resource_type:
                    return category
        return "other"


# ── Constants ──────────────────────────────────────────────────────────────────

_CATEGORY_PREFIXES = {
    "network":  ["vpc", "subnet", "firewall", "router", "compute_network",
                 "compute_subnetwork", "compute_firewall", "aws_vpc",
                 "aws_subnet", "aws_security_group", "aws_route"],
    "compute":  ["compute_instance", "container_cluster", "container_node",
                 "aws_instance", "aws_eks", "aws_ecs", "aws_lambda"],
    "database": ["sql_database", "bigtable", "spanner", "redis",
                 "aws_db", "aws_rds", "aws_dynamodb", "aws_elasticache"],
    "storage":  ["storage_bucket", "aws_s3"],
    "iam":      ["service_account", "project_iam", "aws_iam"],
    "messaging":["pubsub", "aws_sns", "aws_sqs", "aws_kinesis"],
    "dns":      ["dns_", "aws_route53"],
    "secret":   ["secret_manager", "aws_secretsmanager", "aws_kms"],
    "cdn_lb":   ["compute_backend", "compute_url_map", "compute_target",
                 "aws_lb", "aws_alb", "aws_cloudfront"],
}

_CATEGORY_COLORS = {
    "network":   "#dbeafe",  # blue-100
    "compute":   "#d1fae5",  # green-100
    "database":  "#ffedd5",  # orange-100
    "storage":   "#fef9c3",  # yellow-100
    "iam":       "#f3e8ff",  # purple-100
    "messaging": "#fce7f3",  # pink-100
    "dns":       "#e0f2fe",  # sky-100
    "secret":    "#fee2e2",  # red-100
    "cdn_lb":    "#d1fae5",  # green-100
    "other":     "#f5f5f5",  # gray-100
}

_COMPLEXITY_BADGE = {
    "low":    "✅ Low",
    "medium": "⚠️ Medium",
    "high":   "🔴 High",
}


def _is_meta_node(node_id: str) -> bool:
    """Filters out Terraform provider and meta-argument nodes."""
    META_PREFIXES = [
        "provider[", "module.", "var.", "local.", "data.",
        "(close)", "root", "[root]",
    ]
    return any(node_id.startswith(p) or p in node_id for p in META_PREFIXES)
