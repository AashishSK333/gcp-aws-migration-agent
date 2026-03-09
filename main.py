"""
GCP → AWS Migration Agent — Main Orchestrator
=============================================

Usage:
  python main.py --project-id <gitlab-project-id> --branch <branch> [options]

Steps:
  1. Fetch Terraform from GitLab (MCP or REST)
  2. Analyze GCP infrastructure (terraform graph + show -json)
  3. Map GCP resources → AWS (Bedrock agent)
  4. Generate AWS Terraform (Bedrock agent)

Human-in-the-loop checkpoints after each step.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.rule import Rule

from agents.gitlab_fetcher import GitLabFetcher
from agents.terraform_analyzer import TerraformAnalyzer
from agents.mapping_agent import MappingAgent
from agents.terraform_generator import TerraformGenerator
from checkpoints import (
    HumanCheckpoint,
    CheckpointSkipped,
    step1_summary,
    step2_summary,
    step3_summary,
    step4_summary,
)
from config import config

console = Console()

# ── Logging setup ──────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("migration_agent")


# ── CLI ────────────────────────────────────────────────────────────────────────

@click.command()
@click.option("--project-id", required=True, help="GitLab project ID or namespace/project slug")
@click.option("--branch", required=True, default="main", show_default=True, help="Git branch to read Terraform from")
@click.option("--output-dir", default="./migration_output", show_default=True, help="Directory for all outputs")
@click.option("--skip-checkpoints", is_flag=True, default=False, help="Run end-to-end without human review pauses")
@click.option("--start-step", default=1, type=click.IntRange(1, 4), show_default=True,
              help="Resume pipeline from a specific step (requires previous outputs)")
@click.option("--log-level", default="INFO",
              type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]), show_default=True)
def main(
    project_id: str,
    branch: str,
    output_dir: str,
    skip_checkpoints: bool,
    start_step: int,
    log_level: str,
):
    """GCP → AWS Infrastructure Migration Agent powered by AWS Bedrock."""
    logging.getLogger().setLevel(getattr(logging, log_level))

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    checkpoint = HumanCheckpoint(out)
    skip_flag = skip_checkpoints

    console.print()
    console.print(Rule("[bold blue]GCP → AWS Migration Agent[/bold blue]"))
    console.print(f"  Project:  [cyan]{project_id}[/cyan]")
    console.print(f"  Branch:   [cyan]{branch}[/cyan]")
    console.print(f"  Output:   [cyan]{out.resolve()}[/cyan]")
    console.print(f"  Bedrock:  [cyan]{config.bedrock_model_sonnet}[/cyan]")
    console.print()

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 1 — Fetch Terraform from GitLab
    # ═══════════════════════════════════════════════════════════════════════════
    tf_local_path = out / "terraform_gcp"
    tf_files: dict[str, str] = {}

    if start_step <= 1:
        console.print(Rule("[bold]Step 1 — Fetch Terraform from GitLab[/bold]"))

        fetcher = GitLabFetcher()
        tf_files = fetcher.fetch_terraform_files(project_id, branch)
        fetcher.save_locally(tf_files, tf_local_path)

        checkpoint.save("step1", step1_summary(tf_files))

        if not skip_flag:
            try:
                approved = checkpoint.pause(
                    step_number=1,
                    step_name="GitLab Terraform Fetch",
                    summary=step1_summary(tf_files),
                    review_paths=[tf_local_path],
                )
                if not approved:
                    sys.exit(1)
            except CheckpointSkipped:
                skip_flag = True
    else:
        console.print("[dim]Skipping Step 1 — using existing files[/dim]")
        if not tf_local_path.exists():
            console.print(f"[red]Error: {tf_local_path} not found. Run from step 1.[/red]")
            sys.exit(1)

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 2 — Analyze GCP Terraform (terraform graph + show -json)
    # ═══════════════════════════════════════════════════════════════════════════
    gcp_graph_path = out / "step2_gcp_graph.json"
    gcp_graph = None

    if start_step <= 2:
        console.print(Rule("[bold]Step 2 — Analyze GCP Infrastructure[/bold]"))

        analyzer = TerraformAnalyzer()
        gcp_graph = analyzer.analyze(tf_local_path, project_id, branch)

        # Save JSON intermediate
        gcp_graph_path.write_text(gcp_graph.model_dump_json(indent=2))

        # Render DOT visualization
        gcp_viz_path = out / "step2_gcp_architecture"
        analyzer.render_visualization(gcp_graph, gcp_viz_path)

        checkpoint.save("step2", step2_summary(gcp_graph))

        if not skip_flag:
            try:
                approved = checkpoint.pause(
                    step_number=2,
                    step_name="GCP Architecture Analysis",
                    summary=step2_summary(gcp_graph),
                    review_paths=[
                        gcp_graph_path,
                        out / "step2_gcp_architecture.png",
                    ],
                    warnings=[
                        f"{gcp_graph.total_resources} resources found. "
                        "Verify the graph captures all expected services before mapping."
                    ],
                )
                if not approved:
                    sys.exit(1)
            except CheckpointSkipped:
                skip_flag = True
    else:
        console.print("[dim]Skipping Step 2 — loading existing graph[/dim]")
        from models.graph import AnnotatedGraph
        gcp_graph = AnnotatedGraph.model_validate_json(gcp_graph_path.read_text())

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 3 — Map GCP → AWS (Bedrock)
    # ═══════════════════════════════════════════════════════════════════════════
    aws_graph_path = out / "step3_aws_graph.json"
    migration_report_path = out / "step3_migration_report.json"
    aws_graph = None

    if start_step <= 3:
        console.print(Rule("[bold]Step 3 — Map GCP → AWS (Bedrock Agent)[/bold]"))

        mapper = MappingAgent()
        aws_graph = mapper.map_to_aws(gcp_graph)
        report = mapper.build_migration_report(gcp_graph, aws_graph)

        # Save outputs
        aws_graph_path.write_text(aws_graph.model_dump_json(indent=2))
        migration_report_path.write_text(report.model_dump_json(indent=2))

        # Render AWS visualization
        aws_viz_path = out / "step3_aws_architecture"
        mapper.render_visualization(aws_graph, aws_viz_path)

        checkpoint.save("step3", step3_summary(gcp_graph, aws_graph, report))

        warnings = []
        if report.unmapped_resources:
            warnings.append(f"{len(report.unmapped_resources)} resources could not be mapped: "
                            + ", ".join(report.unmapped_resources))
        if report.high_complexity:
            warnings.append(
                f"{report.high_complexity} HIGH complexity resources require architectural decisions"
            )

        if not skip_flag:
            try:
                approved = checkpoint.pause(
                    step_number=3,
                    step_name="GCP → AWS Service Mapping",
                    summary=step3_summary(gcp_graph, aws_graph, report),
                    review_paths=[
                        aws_graph_path,
                        out / "step3_aws_architecture.png",
                        migration_report_path,
                    ],
                    warnings=warnings or None,
                )
                if not approved:
                    sys.exit(1)
            except CheckpointSkipped:
                skip_flag = True
    else:
        console.print("[dim]Skipping Step 3 — loading existing AWS graph[/dim]")
        from models.graph import AnnotatedGraph
        aws_graph = AnnotatedGraph.model_validate_json(aws_graph_path.read_text())

    # ═══════════════════════════════════════════════════════════════════════════
    # STEP 4 — Generate AWS Terraform (Bedrock)
    # ═══════════════════════════════════════════════════════════════════════════
    if start_step <= 4:
        console.print(Rule("[bold]Step 4 — Generate AWS Terraform (Bedrock Agent)[/bold]"))

        generator = TerraformGenerator()
        hcl_files = generator.generate(aws_graph)

        aws_tf_path = out / "terraform_aws"
        generator.save(hcl_files, aws_tf_path)

        checkpoint.save("step4", step4_summary(hcl_files))

        if not skip_flag:
            try:
                warnings = []
                if "MIGRATION_WARNINGS.md" in hcl_files:
                    warnings.append(
                        "MIGRATION_WARNINGS.md contains resources needing manual decisions — "
                        "review before running terraform plan"
                    )

                approved = checkpoint.pause(
                    step_number=4,
                    step_name="AWS Terraform Generation",
                    summary=step4_summary(hcl_files),
                    review_paths=[
                        aws_tf_path,
                        aws_tf_path / "MIGRATION_WARNINGS.md",
                    ],
                    warnings=warnings or None,
                )
                if not approved:
                    sys.exit(1)
            except CheckpointSkipped:
                pass

    # ═══════════════════════════════════════════════════════════════════════════
    # DONE
    # ═══════════════════════════════════════════════════════════════════════════
    console.print()
    console.print(Rule("[bold green]✅ Migration Pipeline Complete[/bold green]"))
    console.print()
    console.print("[bold]Outputs:[/bold]")
    console.print(f"  GCP Terraform (fetched):   [cyan]{out / 'terraform_gcp'}[/cyan]")
    console.print(f"  GCP annotated graph:        [cyan]{out / 'step2_gcp_graph.json'}[/cyan]")
    console.print(f"  GCP architecture diagram:   [cyan]{out / 'step2_gcp_architecture.png'}[/cyan]")
    console.print(f"  AWS annotated graph:        [cyan]{out / 'step3_aws_graph.json'}[/cyan]")
    console.print(f"  AWS architecture diagram:   [cyan]{out / 'step3_aws_architecture.png'}[/cyan]")
    console.print(f"  Migration report:           [cyan]{out / 'step3_migration_report.json'}[/cyan]")
    console.print(f"  AWS Terraform (generated):  [cyan]{out / 'terraform_aws'}[/cyan]")
    console.print()
    console.print("[bold yellow]Next steps:[/bold yellow]")
    console.print("  1. Review MIGRATION_WARNINGS.md for architectural decisions")
    console.print("  2. Run: cd migration_output/terraform_aws && terraform init")
    console.print("  3. Run: terraform plan  (review diff carefully)")
    console.print("  4. Apply to a non-prod environment first")
    console.print()


if __name__ == "__main__":
    main()
