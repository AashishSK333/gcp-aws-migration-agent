"""
Human-in-the-Loop Checkpoint Handler

After each pipeline step the orchestrator calls checkpoint.pause().
This prints a structured review summary, shows the output location,
and waits for the operator to confirm before proceeding.

In a production setting this can be extended to:
  - Post a Slack message with diff / summary
  - Open a GitHub PR for review
  - Send an SNS notification to an approval queue
  - Integrate with AWS Step Functions Human Approval task
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich import box

console = Console()


class HumanCheckpoint:

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self._step_results: dict[str, Any] = {}

    # ── Save step artefacts ────────────────────────────────────────────────────

    def save(self, step_name: str, data: Any) -> Path:
        """Persists step metadata to JSON for audit trail."""
        path = self.output_dir / f"{step_name}_metadata.json"
        with path.open("w") as f:
            json.dump(data, f, indent=2, default=str)
        self._step_results[step_name] = data
        return path

    # ── Human review pause ─────────────────────────────────────────────────────

    def pause(
        self,
        step_number: int,
        step_name: str,
        summary: dict[str, Any],
        review_paths: list[Path] | None = None,
        warnings: list[str] | None = None,
    ) -> bool:
        """
        Displays a rich review panel and waits for operator input.

        Returns True if the operator approves, False to abort.
        """
        console.print()
        console.rule(f"[bold blue]⏸  Checkpoint — Step {step_number}: {step_name}[/bold blue]")

        # ── Summary table ──────────────────────────────────────────────────────
        table = Table(box=box.SIMPLE, show_header=False, padding=(0, 2))
        table.add_column("Key", style="bold cyan")
        table.add_column("Value")

        for key, value in summary.items():
            table.add_row(str(key), str(value))
        console.print(table)

        # ── Warnings ───────────────────────────────────────────────────────────
        if warnings:
            console.print()
            console.print(Panel(
                "\n".join(f"⚠️  {w}" for w in warnings),
                title="[bold yellow]Warnings[/bold yellow]",
                border_style="yellow",
            ))

        # ── Output paths ───────────────────────────────────────────────────────
        if review_paths:
            console.print()
            console.print("[bold]Review outputs:[/bold]")
            for p in review_paths:
                if p.exists():
                    console.print(f"  📄 {p}")
                else:
                    console.print(f"  ❌ {p} [dim](not found)[/dim]")

        # ── Decision prompt ────────────────────────────────────────────────────
        console.print()
        console.print("[bold]Review the outputs above before proceeding.[/bold]")

        while True:
            raw = input("  Continue? [y]es / [n]o / [s]kip-all-checks : ").strip().lower()
            if raw in ("y", "yes"):
                console.print("[green]✓ Approved — proceeding to next step.[/green]")
                return True
            if raw in ("n", "no", "abort"):
                console.print("[red]✗ Aborted by operator.[/red]")
                return False
            if raw in ("s", "skip", "skip-all-checks"):
                console.print("[yellow]⚡ Skipping remaining checkpoints.[/yellow]")
                # Signal pipeline to skip future checkpoints via exception
                raise CheckpointSkipped()
            console.print("  Please enter y, n, or s.")


class CheckpointSkipped(Exception):
    """Raised when operator chooses to skip all remaining checkpoints."""
    pass


# ── Step-specific summary builders ────────────────────────────────────────────

def step1_summary(files: dict[str, str]) -> dict:
    tf_count = sum(1 for p in files if p.endswith(".tf"))
    tfvars_count = sum(1 for p in files if ".tfvars" in p)
    return {
        "Total files fetched": len(files),
        "Terraform files (.tf)": tf_count,
        "Variable files (.tfvars)": tfvars_count,
    }


def step2_summary(graph) -> dict:
    from models.graph import MigrationComplexity
    return {
        "Total GCP resources":    graph.total_resources,
        "Nodes in graph":         len(graph.nodes),
        "Has DOT source":         bool(graph.dot_source),
        "Has terraform show JSON": bool(graph.tf_show_raw),
    }


def step3_summary(gcp_graph, aws_graph, report) -> dict:
    return {
        "GCP resources":           gcp_graph.total_resources,
        "AWS resources":           aws_graph.total_resources,
        "Low complexity":          report.low_complexity,
        "Medium complexity":       report.medium_complexity,
        "High complexity 🔴":      report.high_complexity,
        "Manual review required":  len(report.manual_review_required),
        "Unmapped resources":      len(report.unmapped_resources),
    }


def step4_summary(hcl_files: dict) -> dict:
    total_lines = sum(len(v.splitlines()) for v in hcl_files.values())
    return {
        "Generated .tf files":    len([f for f in hcl_files if f.endswith(".tf")]),
        "Total HCL lines":        total_lines,
        "Has MIGRATION_WARNINGS": "MIGRATION_WARNINGS.md" in hcl_files,
    }
