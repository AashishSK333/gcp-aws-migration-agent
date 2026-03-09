"""
Step 1 — GitLab Fetcher Agent

Connects to GitLab via MCP server (primary) or python-gitlab REST API (fallback).
Recursively fetches all Terraform files (.tf, .tfvars) from the specified
project + branch and writes them to a local directory.

MCP Server expected: @modelcontextprotocol/server-gitlab
  https://github.com/modelcontextprotocol/servers/tree/main/src/gitlab
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any

import gitlab
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from config import config

logger = logging.getLogger(__name__)

# File extensions to fetch from the repo
TF_EXTENSIONS = {".tf", ".tfvars", ".tfvars.json", ".hcl"}


class GitLabFetcher:

    def __init__(self):
        self._mcp_command = config.gitlab_mcp_command
        self._gitlab_url = config.gitlab_url
        self._token = config.gitlab_token

    # ── Public API ─────────────────────────────────────────────────────────────

    def fetch_terraform_files(
        self,
        project_id: str,
        branch: str,
    ) -> dict[str, str]:
        """
        Returns {relative_path: file_content} for all Terraform files
        in the project at the given branch.
        """
        logger.info(f"Fetching Terraform files from {project_id} @ {branch}")
        try:
            files = asyncio.run(self._fetch_via_mcp(project_id, branch))
            logger.info(f"MCP fetch successful: {len(files)} files")
            return files
        except Exception as exc:
            logger.warning(f"MCP fetch failed ({exc}) — falling back to GitLab REST API")
            return self._fetch_via_rest(project_id, branch)

    def save_locally(self, files: dict[str, str], destination: Path) -> None:
        """Writes fetched files to disk, recreating the repository tree."""
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)

        for rel_path, content in files.items():
            target = destination / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        logger.info(f"Saved {len(files)} files to {destination}")

    # ── MCP path ───────────────────────────────────────────────────────────────

    async def _fetch_via_mcp(
        self, project_id: str, branch: str
    ) -> dict[str, str]:
        """
        Uses the GitLab MCP server to list and read files.
        MCP tools used:
          - list_repository_tree   (recursive file listing)
          - get_file_contents      (read individual file)
        """
        server_params = StdioServerParameters(
            command=self._mcp_command.split()[0],
            args=self._mcp_command.split()[1:],
            env={
                "GITLAB_PERSONAL_ACCESS_TOKEN": self._token,
                "GITLAB_URL": self._gitlab_url,
            },
        )

        files: dict[str, str] = {}

        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # List all files in the repository tree
                tree_result = await session.call_tool(
                    "list_repository_tree",
                    {
                        "project_id": project_id,
                        "ref": branch,
                        "recursive": True,
                        "path": "",
                    },
                )
                tree = self._parse_mcp_result(tree_result)

                # Filter to Terraform files only
                tf_files = [
                    item for item in tree
                    if item.get("type") == "blob"
                    and Path(item["path"]).suffix in TF_EXTENSIONS
                ]

                logger.info(f"Found {len(tf_files)} Terraform files via MCP")

                # Fetch each file's content
                for item in tf_files:
                    file_path = item["path"]
                    content_result = await session.call_tool(
                        "get_file_contents",
                        {
                            "project_id": project_id,
                            "file_path": file_path,
                            "ref": branch,
                        },
                    )
                    content = self._parse_mcp_file_content(content_result)
                    if content:
                        files[file_path] = content

        return files

    @staticmethod
    def _parse_mcp_result(result: Any) -> list[dict]:
        """Extracts list payload from MCP CallToolResult."""
        if hasattr(result, "content"):
            for block in result.content:
                if hasattr(block, "text"):
                    import json
                    try:
                        return json.loads(block.text)
                    except Exception:
                        pass
        return []

    @staticmethod
    def _parse_mcp_file_content(result: Any) -> str:
        """Extracts text content from MCP file read result."""
        if hasattr(result, "content"):
            for block in result.content:
                if hasattr(block, "text"):
                    import json
                    try:
                        data = json.loads(block.text)
                        # MCP GitLab server returns base64-encoded content
                        if "content" in data:
                            import base64
                            return base64.b64decode(data["content"]).decode("utf-8")
                        if "text" in data:
                            return data["text"]
                    except Exception:
                        return block.text
        return ""

    # ── REST API fallback ──────────────────────────────────────────────────────

    def _fetch_via_rest(
        self, project_id: str, branch: str
    ) -> dict[str, str]:
        """
        Fallback using python-gitlab when MCP server is unavailable.
        Handles pagination automatically.
        """
        gl = gitlab.Gitlab(self._gitlab_url, private_token=self._token)
        gl.auth()

        project = gl.projects.get(project_id)
        files: dict[str, str] = {}

        # Paginate the repository tree
        items = project.repository_tree(
            ref=branch,
            recursive=True,
            all=True,
        )

        tf_items = [
            item for item in items
            if item["type"] == "blob"
            and Path(item["path"]).suffix in TF_EXTENSIONS
        ]

        logger.info(f"Found {len(tf_items)} Terraform files via REST API")

        for item in tf_items:
            try:
                file_obj = project.files.get(
                    file_path=item["path"],
                    ref=branch,
                )
                files[item["path"]] = file_obj.decode().decode("utf-8")
            except Exception as e:
                logger.warning(f"Could not fetch {item['path']}: {e}")

        return files
