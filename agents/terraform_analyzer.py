"""
Step 2 — Terraform Analyzer Agent

Runs terraform graph + terraform show -json against the fetched GCP Terraform
directory, merges the outputs into an AnnotatedGraph, and renders the DOT
visualization for human review.

This step is deterministic (no LLM) — pure tool execution and data merging.
"""

from __future__ import annotations

import logging
from pathlib import Path

from models.graph import AnnotatedGraph, CloudProvider
from tools.graph_processor import GraphProcessor
from tools.terraform_runner import TerraformRunner

logger = logging.getLogger(__name__)


class TerraformAnalyzer:

    def __init__(self):
        self._runner = TerraformRunner(
            terraform_bin="terraform",
            use_binary=True,
        )
        self._processor = GraphProcessor()

    # ── Public API ─────────────────────────────────────────────────────────────

    def analyze(
        self,
        terraform_dir: Path,
        project_id: str,
        branch: str,
    ) -> AnnotatedGraph:
        """
        Produces the Annotated GCP Dependency Graph.

        Steps:
          1. terraform graph    → DOT topology
          2. terraform show -json (or HCL fallback) → config values
          3. GraphProcessor merges both into AnnotatedGraph
        """
        logger.info(f"[Analyzer] Running terraform graph on {terraform_dir}")
        dot_source = self._runner.get_dot_graph(terraform_dir)
        logger.debug(f"[Analyzer] DOT length: {len(dot_source)} chars")

        logger.info(f"[Analyzer] Running terraform show -json on {terraform_dir}")
        show_json = self._runner.get_show_json(terraform_dir)

        if not show_json:
            logger.warning("[Analyzer] show -json returned empty — using HCL fallback for configs")
            show_json = self._runner._hcl_config_fallback(terraform_dir)

        logger.info("[Analyzer] Building annotated graph")
        graph = self._processor.build_annotated_graph(
            dot_source=dot_source,
            show_json=show_json,
            cloud=CloudProvider.GCP,
            project_id=project_id,
            branch=branch,
        )

        logger.info(
            f"[Analyzer] Graph built: {graph.total_resources} resources, "
            f"{len(graph.nodes)} nodes"
        )
        return graph

    def render_visualization(self, graph: AnnotatedGraph, output_path: Path) -> Path:
        """Renders the DOT graph to PNG and returns the saved path."""
        logger.info(f"[Analyzer] Rendering visualization → {output_path}")
        return self._processor.render_visualization(graph, output_path, format="png")
