"""Thin wrappers around the AWS model calls.  Everything that talks to Bedrock
goes through here so tests can monkeypatch one place.

  embed()   — Titan text embeddings (boto3 bedrock-runtime)
  rerank()  — Cohere Rerank via the Bedrock Rerank API (boto3 bedrock-agent-runtime)
  claude()  — Anthropic SDK client for Claude on Bedrock (Mantle endpoint), with
              client-side refusal fallback: if the answer model declines on
              policy grounds, the request is retried on FALLBACK_MODEL_ID.
"""
from __future__ import annotations

import json
from functools import lru_cache

import anthropic
import boto3
from anthropic import AnthropicBedrockMantle, BetaRefusalFallbackMiddleware

from .config import (
    AWS_REGION,
    CLAUDE_MAX_RETRIES,
    EMBED_MODEL_ID,
    EMBEDDING_DIM,
    FALLBACK_MODEL_ID,
    RERANK_MODEL_ARN,
)

# Claude errors that mean the service is busy or briefly unavailable, not
# that something is wrong with the request
BUSY_ERRORS = (anthropic.OverloadedError, anthropic.RateLimitError, anthropic.InternalServerError,
               anthropic.ServiceUnavailableError, anthropic.APIConnectionError)

# Bedrock rejects the middleware's default fallback-credit-2026-07-01 header
_FALLBACK_BETAS = ["fallback-credit-2026-06-01"]


@lru_cache(maxsize=None)
def _runtime():
    return boto3.client("bedrock-runtime", region_name=AWS_REGION)


@lru_cache(maxsize=None)
def _agent_runtime():
    return boto3.client("bedrock-agent-runtime", region_name=AWS_REGION)


@lru_cache(maxsize=None)
def claude() -> AnthropicBedrockMantle:
    return AnthropicBedrockMantle(
        aws_region=AWS_REGION,
        max_retries=CLAUDE_MAX_RETRIES,
        middleware=[BetaRefusalFallbackMiddleware([{"model": FALLBACK_MODEL_ID}], betas=_FALLBACK_BETAS)],
    )


def embed(text: str) -> list[float]:
    resp = _runtime().invoke_model(
        modelId=EMBED_MODEL_ID,
        body=json.dumps({"inputText": text, "dimensions": EMBEDDING_DIM, "normalize": True}),
    )
    return json.loads(resp["body"].read())["embedding"]


def rerank(query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
    """Return [(document_index, relevance_score)] best first."""
    if not documents:
        return []
    resp = _agent_runtime().rerank(
        queries=[{"type": "TEXT", "textQuery": {"text": query}}],
        sources=[
            {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": d}}}
            for d in documents
        ],
        rerankingConfiguration={
            "type": "BEDROCK_RERANKING_MODEL",
            "bedrockRerankingConfiguration": {
                "numberOfResults": min(top_n, len(documents)),
                "modelConfiguration": {"modelArn": RERANK_MODEL_ARN},
            },
        },
    )
    return [(r["index"], r["relevanceScore"]) for r in resp["results"]]
