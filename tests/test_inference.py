"""Test making simple predictions with the API."""

import asyncio
import logging
import time

from contextlib import contextmanager
from typing import Any, Iterator, cast

import pytest
from pytest import LogCaptureFixture as LogCap
from pytest_subtests import SubTests

from lmstudio import (
    AsyncClient,
    Chat,
    LlmPredictionConfig,
    LMStudioValueError,
    PredictionResult,
    ToolFunctionDef,
)
from lmstudio.json_api import ChatResponseEndpoint
from lmstudio.sync_api import LLM
from lmstudio._sdk_models import LlmToolParameters

from .support import (
    ADDITION_TOOL_SPEC,
    EXPECTED_LLM_ID,
    MAX_PREDICTED_TOKENS,
    SHORT_PREDICTION_CONFIG,
    log_adding_two_integers,
)

SC_PREDICTION_CONFIG = {
    "max_tokens": MAX_PREDICTED_TOKENS,
    "temperature": 0,
}


def test_prediction_config_translation() -> None:
    # Ensure prediction config with snake_case keys is translated
    assert SC_PREDICTION_CONFIG != SHORT_PREDICTION_CONFIG
    # We expect this to fail static type checking
    struct_config = LlmPredictionConfig.from_dict(SC_PREDICTION_CONFIG)  # type: ignore[arg-type]
    expected_struct_config = LlmPredictionConfig(
        max_tokens=MAX_PREDICTED_TOKENS, temperature=0
    )
    assert struct_config == expected_struct_config
    assert struct_config.to_dict() == SHORT_PREDICTION_CONFIG


@pytest.mark.asyncio
@pytest.mark.slow
@pytest.mark.lmstudio
async def test_concurrent_predictions(caplog: LogCap, subtests: SubTests) -> None:
    phrase = "I am a robot"
    refusal = "I cannot repeat"
    request = f"Repeat the phrase '{phrase}' ten times."
    history = Chat(
        "You are a very obedient automatic assistant that always behaves as requested. "
        "You give terse responses."
    )
    history.add_user_message(request)

    caplog.set_level(logging.DEBUG)
    model_id = EXPECTED_LLM_ID
    async with AsyncClient() as client:
        session = client.llm

        async def _request_response() -> PredictionResult:
            llm = await session.model(model_id)
            return await llm.respond(
                history=history,
                config=SHORT_PREDICTION_CONFIG,
            )

        # Note: too many parallel requests risks overloading the local API server
        requests = [_request_response() for i in range(5)]
        responses = await asyncio.gather(*requests)
    subtests_passed = 0
    for i, response in enumerate(responses):
        with subtests.test("Check prediction response", i=i):
            # The responses are variable enough that not much can be checked here
            assert phrase in response.content or refusal in response.content
            subtests_passed += 1

    # Work around pytest-subtests not showing full output when subtests fail
    # https://github.com/pytest-dev/pytest-subtests/issues/76
    assert subtests_passed == len(responses), "Fail due to failed subtest(s)"


# TODO: write sync concurrent predictions test with external locking and concurrent.futures


def test_tool_def_from_callable() -> None:
    default_def = ToolFunctionDef.from_callable(log_adding_two_integers)
    assert default_def == ToolFunctionDef(
        name=log_adding_two_integers.__name__,
        description="Log adding two integers together.",
        parameters=ADDITION_TOOL_SPEC["parameters"],
        implementation=log_adding_two_integers,
    )
    custom_def = ToolFunctionDef.from_callable(
        log_adding_two_integers, name="add", description="Add two numbers"
    )
    assert custom_def == ToolFunctionDef(**ADDITION_TOOL_SPEC)


def test_parse_tools() -> None:
    addition_def = ToolFunctionDef.from_callable(
        log_adding_two_integers, name="add_as_tool_def"
    )
    tools: list[Any] = [ADDITION_TOOL_SPEC, addition_def, log_adding_two_integers]
    expected_implementations = {
        "add": log_adding_two_integers,
        "add_as_tool_def": log_adding_two_integers,
        "log_adding_two_integers": log_adding_two_integers,
    }
    expected_names = list(expected_implementations.keys())
    expected_param_schemas = 3 * [
        LlmToolParameters(
            type="object",
            properties={"a": {"type": "integer"}, "b": {"type": "integer"}},
            required=["a", "b"],
            additional_properties=None,
        )
    ]
    llm_tools, client_map = ChatResponseEndpoint.parse_tools(tools)
    assert llm_tools.tools is not None
    assert [t.function.name for t in llm_tools.tools] == expected_names
    assert [t.function.parameters for t in llm_tools.tools] == expected_param_schemas
    assert client_map.keys() == set(expected_names)
    client_tools = {k: v[1] for k, v in client_map.items()}
    assert client_tools == expected_implementations


def test_duplicate_tool_names_rejected() -> None:
    addition_def = ToolFunctionDef.from_callable(log_adding_two_integers, name="add")
    tools: list[Any] = [ADDITION_TOOL_SPEC, addition_def]
    with pytest.raises(
        LMStudioValueError, match="Duplicate tool names are not permitted"
    ):
        ChatResponseEndpoint.parse_tools(tools)


async def example_async_tool() -> int:
    """Example asynchronous tool definition"""
    return 42


def test_async_tool_rejected() -> None:
    tools: list[Any] = [example_async_tool]
    with pytest.raises(LMStudioValueError, match=".*example_async_tool.*not supported"):
        ChatResponseEndpoint.parse_tools(tools)


def test_async_tool_accepted() -> None:
    tools: list[Any] = [example_async_tool]
    llm_tools, client_map = ChatResponseEndpoint.parse_tools(tools, allow_async=True)
    assert llm_tools.tools is not None
    assert len(llm_tools.tools) == 1
    assert len(client_map) == 1


_FAKE_LLM_INFO = {
    "type": "llm",
    "modelKey": "fake-model",
    "format": "gguf",
    "displayName": "Fake model",
    "path": "fake-model",
    "sizeBytes": 1,
    "vision": False,
    "trainedForToolUse": True,
    "maxContextLength": 4096,
}

_FAKE_PREDICTION_SUCCESS = {
    "type": "success",
    "stats": {"stopReason": "eosFound"},
    "modelInfo": _FAKE_LLM_INFO,
    "loadModelConfig": {"fields": []},
    "predictionConfig": {"fields": []},
}


def _fake_tool_call_message(call_id: str, name: str) -> dict[str, Any]:
    return {
        "type": "toolCallGenerationEnd",
        "toolCallRequest": {
            "type": "function",
            "id": call_id,
            "name": name,
            "arguments": {},
        },
    }


class _FakePredictionChannel:
    def __init__(self, messages: list[dict[str, Any]], final_delay: float) -> None:
        self._messages = messages
        self._final_delay = final_delay

    def rx_stream(self) -> Iterator[dict[str, Any]]:
        for message in self._messages:
            if message["type"] == "success":
                # Simulate the model still generating after the tool call requests
                time.sleep(self._final_delay)
            yield message

    def cancel(self) -> None:
        pass


class _FakeSyncSession:
    def __init__(self, rounds: list[list[dict[str, Any]]], final_delay: float) -> None:
        self._rounds = iter(rounds)
        self._final_delay = final_delay

    @contextmanager
    def _create_channel(self, _endpoint: Any) -> Iterator[_FakePredictionChannel]:
        yield _FakePredictionChannel(next(self._rounds), self._final_delay)


def _slow_tool() -> str:
    """Tool that takes a while to run"""
    time.sleep(0.2)
    return "slow"


def _fast_tool() -> str:
    """Tool that runs immediately"""
    return "fast"


@pytest.mark.parametrize(
    "max_parallel_tool_calls,final_delay",
    [
        # All tool calls complete before the prediction does
        (1, 0.3),
        # The first tool call is still running when the prediction completes
        (4, 0.05),
    ],
)
def test_sync_act_tool_results_follow_request_order(
    max_parallel_tool_calls: int, final_delay: float
) -> None:
    tool_names = ["_slow_tool", *(["_fast_tool"] * 7)]
    call_ids = [f"call_{i}" for i in range(len(tool_names))]
    first_round = [
        _fake_tool_call_message(call_id, name)
        for call_id, name in zip(call_ids, tool_names)
    ]
    first_round.append(_FAKE_PREDICTION_SUCCESS)
    session = _FakeSyncSession([first_round, [_FAKE_PREDICTION_SUCCESS]], final_delay)
    llm = LLM("fake-model", cast(Any, session))
    messages: list[Any] = []
    llm.act(
        "Run the tools",
        [_slow_tool, _fast_tool],
        max_parallel_tool_calls=max_parallel_tool_calls,
        on_message=messages.append,
    )
    requests_message, results_message = messages[:2]
    request_ids = [part.tool_call_request.id for part in requests_message.content[1:]]
    assert request_ids == call_ids
    result_ids = [part.tool_call_id for part in results_message.content]
    assert result_ids == call_ids
    result_contents = [part.content for part in results_message.content]
    assert result_contents == ['"slow"', *(['"fast"'] * 7)]
