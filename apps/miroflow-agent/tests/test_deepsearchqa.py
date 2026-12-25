import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def judge_response(details):
    content = json.dumps(
        {
            "Answer Correctness": {
                "Correctness Details": details,
                "Excessive Answers": [],
            }
        }
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["false", 1])
async def test_deepsearchqa_retries_non_boolean_judgments(monkeypatch, invalid):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setattr("dotenv.load_dotenv", lambda: None)
    from benchmarks.evaluators import eval_utils

    create = AsyncMock(
        side_effect=[
            judge_response({"Belgium": True, "France": invalid}),
            judge_response({"Belgium": True, "France": False}),
        ]
    )
    monkeypatch.setattr(
        eval_utils.evaluation_llm_client.chat.completions, "create", create
    )

    result, _, details = await eval_utils.verify_answer_for_datasets(
        "deepsearchqa",
        "Name the two countries.",
        "Belgium, France",
        "Belgium",
        metadata={"answer_type": "Set Answer"},
        max_retries=2,
        retry_interval=0,
    )

    assert result == "INCORRECT"
    assert create.await_count == 2
    assert details["num_correct"] == 1
    assert details["num_expected"] == 2
