"""Shared utilities for MiroThinker-2.0 benchmark evaluation and grading."""

from .chat_client import ChatError, JudgeError, ModelEndpoint, judge_chat, post_chat, preflight_endpoint
from .stats import (
    bootstrap_ci,
    mcnemar_exact,
    mean,
    paired_bootstrap_ci,
    pass_at_k,
    redact,
    safe_name,
    sha256_file,
    sha256_text,
    sign_flip_p,
    stdev,
)

__all__ = [
    "ChatError",
    "JudgeError",
    "ModelEndpoint",
    "bootstrap_ci",
    "judge_chat",
    "mcnemar_exact",
    "mean",
    "paired_bootstrap_ci",
    "pass_at_k",
    "post_chat",
    "preflight_endpoint",
    "redact",
    "safe_name",
    "sha256_file",
    "sha256_text",
    "sign_flip_p",
    "stdev",
]
