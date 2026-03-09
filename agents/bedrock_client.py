"""
AWS Bedrock Converse API wrapper with an agentic tool-use loop.

Pattern:
  1. Send message + tool definitions to Bedrock
  2. If model returns tool_use → execute locally → send tool_result back
  3. Repeat until stop_reason == 'end_turn' or max iterations reached

This is the foundation all four pipeline agents are built on.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

import boto3
from botocore.exceptions import ClientError
from tenacity import retry, stop_after_attempt, wait_exponential

from config import config

logger = logging.getLogger(__name__)


# ── Tool definition helpers ────────────────────────────────────────────────────

def make_tool(
    name: str,
    description: str,
    input_schema: dict[str, Any],
) -> dict:
    """Builds a Bedrock-compatible tool definition dict."""
    return {
        "toolSpec": {
            "name": name,
            "description": description,
            "inputSchema": {"json": input_schema},
        }
    }


# ── Core Bedrock client ────────────────────────────────────────────────────────

class BedrockAgentClient:
    """
    Wraps the Bedrock Converse API with:
      - Tool-use agentic loop
      - Automatic retry with exponential backoff (throttling)
      - Structured logging of each turn
    """

    def __init__(self, model_id: str | None = None):
        self.model_id = model_id or config.bedrock_model_sonnet
        self._client = boto3.client(
            "bedrock-runtime",
            region_name=config.bedrock_region,
        )

    # ── Main entry point ───────────────────────────────────────────────────────

    def run(
        self,
        system_prompt: str,
        user_message: str,
        tools: list[dict],
        tool_handler: Callable[[str, dict], Any],
        max_iterations: int | None = None,
    ) -> str:
        """
        Runs the agentic loop until the model returns end_turn.

        Args:
            system_prompt:   Instructions that stay constant across turns.
            user_message:    The initial human message.
            tools:           List of tool defs from make_tool().
            tool_handler:    Callable(tool_name, tool_input) → result (any JSON-serialisable).
            max_iterations:  Safety cap on tool-use rounds.

        Returns:
            The final text output from the model.
        """
        max_iters = max_iterations or config.max_agent_iterations
        messages: list[dict] = [{"role": "user", "content": [{"text": user_message}]}]

        for iteration in range(max_iters):
            logger.debug(f"[Bedrock] Turn {iteration + 1}/{max_iters}")

            response = self._converse(
                messages=messages,
                system_prompt=system_prompt,
                tools=tools,
            )

            stop_reason = response["stopReason"]
            output_message = response["output"]["message"]
            messages.append(output_message)

            logger.debug(f"[Bedrock] stop_reason={stop_reason}")

            # ── Model finished ─────────────────────────────────────────────
            if stop_reason == "end_turn":
                return self._extract_text(output_message)

            # ── Tool use requested ─────────────────────────────────────────
            if stop_reason == "tool_use":
                tool_result_content = []

                for block in output_message.get("content", []):
                    if block.get("type") != "tool_use":
                        continue

                    tool_name = block["name"]
                    tool_use_id = block["id"]
                    tool_input = block.get("input", {})

                    logger.info(f"[Bedrock] → tool call: {tool_name}({list(tool_input.keys())})")

                    try:
                        result = tool_handler(tool_name, tool_input)
                        result_content = json.dumps(result) if not isinstance(result, str) else result
                        tool_result_content.append({
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": result_content,
                        })
                    except Exception as exc:
                        logger.error(f"[Bedrock] Tool {tool_name} error: {exc}")
                        tool_result_content.append({
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": f"ERROR: {exc}",
                            "is_error": True,
                        })

                messages.append({"role": "user", "content": tool_result_content})
                continue

            # ── Unexpected stop reason ─────────────────────────────────────
            logger.warning(f"[Bedrock] Unexpected stop_reason: {stop_reason}")
            return self._extract_text(output_message)

        raise RuntimeError(f"Agent loop exceeded max_iterations={max_iters}")

    # ── Low-level API call with retry ──────────────────────────────────────────

    @retry(
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=2, min=2, max=30),
        reraise=True,
    )
    def _converse(
        self,
        messages: list[dict],
        system_prompt: str,
        tools: list[dict],
    ) -> dict:
        try:
            kwargs: dict[str, Any] = {
                "modelId": self.model_id,
                "messages": messages,
                "inferenceConfig": {
                    "temperature": config.temperature,
                    "maxTokens": 8192,
                },
            }
            if system_prompt:
                kwargs["system"] = [{"text": system_prompt}]
            if tools:
                kwargs["toolConfig"] = {
                    "tools": tools,
                    "toolChoice": {"auto": {}},
                }
            return self._client.converse(**kwargs)
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code in ("ThrottlingException", "ServiceUnavailableException"):
                logger.warning(f"[Bedrock] Throttled — retrying: {e}")
                raise
            raise

    # ── Helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _extract_text(message: dict) -> str:
        texts = [
            block.get("text", "")
            for block in message.get("content", [])
            if block.get("type") == "text"
        ]
        return "\n".join(texts).strip()
