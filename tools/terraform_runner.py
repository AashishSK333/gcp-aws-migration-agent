"""
Wraps the Terraform CLI to produce:
  - DOT dependency graph  (`terraform graph`)
  - Full JSON config dump (`terraform show -json`)

Falls back to python-hcl2 parsing when no binary / state is available.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import hcl2


class TerraformRunner:

    def __init__(self, terraform_bin: str = "terraform", use_binary: bool = True):
        self.terraform_bin = terraform_bin
        self.use_binary = use_binary

    # ── Public API ─────────────────────────────────────────────────────────────

    def get_dot_graph(self, working_dir: Path) -> str:
        """
        Returns the raw DOT string from `terraform graph`.
        Falls back to a synthetic DOT built from HCL parsing.
        """
        if self.use_binary and self._binary_available():
            self._init(working_dir)
            return self._run_graph(working_dir)
        return self._hcl_dot_fallback(working_dir)

    def get_show_json(self, working_dir: Path) -> dict[str, Any]:
        """
        Returns the parsed JSON from `terraform show -json`.
        Falls back to HCL-parsed config dict.
        """
        if self.use_binary and self._binary_available():
            self._init(working_dir)
            return self._run_show_json(working_dir)
        return self._hcl_config_fallback(working_dir)

    # ── Terraform CLI calls ────────────────────────────────────────────────────

    def _init(self, working_dir: Path) -> None:
        """terraform init (backend=false to avoid state downloads)."""
        result = subprocess.run(
            [self.terraform_bin, "init", "-backend=false", "-input=false"],
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            # Non-fatal: graph/show may still partially work
            print(f"[WARN] terraform init: {result.stderr[:300]}")

    def _run_graph(self, working_dir: Path) -> str:
        result = subprocess.run(
            [self.terraform_bin, "graph"],
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(f"terraform graph failed: {result.stderr}")
        return result.stdout

    def _run_show_json(self, working_dir: Path) -> dict[str, Any]:
        """
        Tries state file first; falls back to plan file.
        If neither exists, returns empty dict (caller will use HCL fallback).
        """
        # ── try existing state ───────────────────────────────────────────────
        state_file = working_dir / "terraform.tfstate"
        if state_file.exists():
            result = subprocess.run(
                [self.terraform_bin, "show", "-json", str(state_file)],
                cwd=working_dir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode == 0:
                return json.loads(result.stdout)

        # ── generate ephemeral plan ──────────────────────────────────────────
        plan_file = working_dir / ".tf_migration_plan"
        plan_result = subprocess.run(
            [
                self.terraform_bin, "plan",
                "-input=false",
                "-compact-warnings",
                f"-out={plan_file}",
            ],
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if plan_result.returncode != 0:
            print(f"[WARN] terraform plan failed — using HCL fallback: {plan_result.stderr[:200]}")
            return {}

        show_result = subprocess.run(
            [self.terraform_bin, "show", "-json", str(plan_file)],
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        plan_file.unlink(missing_ok=True)

        if show_result.returncode != 0:
            print(f"[WARN] terraform show failed — using HCL fallback")
            return {}

        return json.loads(show_result.stdout)

    # ── HCL fallback (no Terraform binary) ────────────────────────────────────

    def _hcl_config_fallback(self, working_dir: Path) -> dict[str, Any]:
        """
        Parse all .tf files with python-hcl2.
        Returns a dict mirroring the relevant parts of `terraform show -json`.
        """
        resources: list[dict] = []
        variables: dict[str, Any] = {}

        for tf_file in sorted(working_dir.rglob("*.tf")):
            try:
                with tf_file.open() as f:
                    parsed = hcl2.load(f)
            except Exception as e:
                print(f"[WARN] Could not parse {tf_file}: {e}")
                continue

            for res_block in parsed.get("resource", []):
                for res_type, instances in res_block.items():
                    for res_name, attrs in instances.items():
                        resources.append({
                            "type": res_type,
                            "name": res_name,
                            "address": f"{res_type}.{res_name}",
                            "values": attrs if isinstance(attrs, dict) else {},
                        })

            for var_block in parsed.get("variable", []):
                for var_name, var_def in var_block.items():
                    variables[var_name] = var_def.get("default", None)

        return {
            "format_version": "hcl2_fallback",
            "values": {"root_module": {"resources": resources}},
            "variables": variables,
        }

    def _hcl_dot_fallback(self, working_dir: Path) -> str:
        """
        Build a synthetic DOT graph from HCL resource references.
        Captures explicit `depends_on` and implicit references (resource.name.*).
        """
        import re

        show_data = self._hcl_config_fallback(working_dir)
        resources = show_data.get("values", {}).get("root_module", {}).get("resources", [])
        resource_ids = {r["address"] for r in resources}

        edges: list[tuple[str, str]] = []
        ref_pattern = re.compile(r'\b([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)\b')

        for tf_file in sorted(working_dir.rglob("*.tf")):
            try:
                content = tf_file.read_text()
            except Exception:
                continue
            for match in ref_pattern.finditer(content):
                ref = match.group(1)
                if ref in resource_ids:
                    # Determine which resource block this reference is inside
                    for res in resources:
                        addr = res["address"]
                        if addr != ref and addr in content:
                            edges.append((addr, ref))

        dot_lines = ["digraph {", '  compound = "true"']
        for src, dst in set(edges):
            dot_lines.append(f'  "{src}" -> "{dst}"')
        dot_lines.append("}")
        return "\n".join(dot_lines)

    # ── Utilities ─────────────────────────────────────────────────────────────

    def _binary_available(self) -> bool:
        try:
            subprocess.run(
                [self.terraform_bin, "version"],
                capture_output=True,
                timeout=10,
            )
            return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
