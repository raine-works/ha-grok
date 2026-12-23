"""Tests for the xAI Grok integration against a local fake of the xAI API."""

import asyncio
from collections.abc import AsyncGenerator
import json
from pathlib import Path
from unittest.mock import patch

from homeassistant.components import ai_task, conversation, media_source, stt
from homeassistant.components.tts import TTSAudioRequest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_LLM_HASS_API
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import chat_session, entity_registry as er, llm
import probatio as vol
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.xai_grok.const import (
    CONF_CHAT_MODEL,
    CONF_REASONING_EFFORT,
    CONF_TTS_LATENCY,
    CONF_VOICE,
    CONF_WEB_SEARCH,
    DOMAIN,
)
from custom_components.xai_grok.entity import _supports_reasoning_effort

from .conftest import API_KEY, FakeXai


def _text_script(*deltas: str) -> list[dict]:
    return [
        {"type": "response.created", "response": {}},
        *({"type": "response.output_text.delta", "delta": delta} for delta in deltas),
        {
            "type": "response.completed",
            "response": {
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "input_tokens_details": {"cached_tokens": 8},
                }
            },
        },
    ]


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None
    return entity_id


class EchoTool(llm.Tool):
    """Tool that returns its input."""

    name = "echo"
    description = "Echo the text"
    parameters = vol.Schema({vol.Required("text"): str})

    async def async_call(self, hass, tool_input, llm_context):
        """Call the tool."""
        return llm.ToolResult(data={"echoed": tool_input.tool_args["text"]})


class EchoAPI(llm.API):
    """LLM API exposing the echo tool."""

    async def async_get_api_instance(self, llm_context):
        """Return the instance."""
        return llm.APIInstance(
            api=self,
            api_prompt="Use echo.",
            llm_context=llm_context,
            tools=[EchoTool()],
        )


async def test_config_flow(hass: HomeAssistant, fake_xai: FakeXai) -> None:
    """The user flow validates the key and the options flow renders and saves."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.runtime_data.models == ["grok-4.20-0309-non-reasoning", "grok-4.7"]

    client = entry.runtime_data

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CHAT_MODEL: "grok-4.7",
            CONF_REASONING_EFFORT: "medium",
            CONF_WEB_SEARCH: True,
            "x_search": False,
            CONF_VOICE: "rex",
            "tts_speed": 1.2,
            CONF_TTS_LATENCY: "2",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_VOICE] == "rex"
    assert CONF_LLM_HASS_API not in entry.options
    await hass.async_block_till_done()
    # Set up again with the new options
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not client


async def test_setup_rejected_key_starts_reauth(
    hass: HomeAssistant, fake_xai: FakeXai, config_entry: MockConfigEntry
) -> None:
    """A rejected key fails setup and starts reauth; the right key reloads it."""
    hass.config_entries.async_update_entry(config_entry, data={CONF_API_KEY: "revoked"})
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR

    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert flow["context"]["entry_id"] == config_entry.entry_id
    assert flow["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_API_KEY: "still-wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert config_entry.data[CONF_API_KEY] == API_KEY
    assert config_entry.state is ConfigEntryState.LOADED


async def test_setup_api_error_retries(
    hass: HomeAssistant, fake_xai: FakeXai, config_entry: MockConfigEntry
) -> None:
    """Another API error retries setup, truncates the body and hides the key."""
    fake_xai.models_error = (500, "x" * 2000)
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()
    assert config_entry.reason is not None
    assert "500" in config_entry.reason
    assert "x" * 500 in config_entry.reason
    assert "x" * 501 not in config_entry.reason
    assert API_KEY not in config_entry.reason


async def test_config_flow_cannot_connect(
    hass: HomeAssistant, fake_xai: FakeXai
) -> None:
    """An API error in the user step shows cannot_connect and creates nothing."""
    fake_xai.models_error = (500, "Internal error")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_reauth_sets_the_entry_up_again(
    hass: HomeAssistant,
    fake_xai: FakeXai,
    setup_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key given again reloads a running entry, without Home Assistant objecting."""
    client = setup_entry.runtime_data
    result = await setup_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: API_KEY}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert setup_entry.state is ConfigEntryState.LOADED
    assert setup_entry.runtime_data is not client
    assert "has an update listener" not in caplog.text


async def _chat(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await conversation.async_converse(
        hass,
        "hi",
        None,
        Context(),
        agent_id=_entity_id(hass, "conversation", entry.entry_id),
    )


async def _transcribe(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    async def audio() -> AsyncGenerator[bytes]:
        yield b"\x01\x02"

    result = await (
        hass.data["stt"]
        .get_entity(_entity_id(hass, "stt", f"{entry.entry_id}_stt"))
        .async_process_audio_stream(
            stt.SpeechMetadata(
                language="en",
                format=stt.AudioFormats.WAV,
                codec=stt.AudioCodecs.PCM,
                bit_rate=stt.AudioBitRates.BITRATE_16,
                sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                channel=stt.AudioChannels.CHANNEL_MONO,
            ),
            audio(),
        )
    )
    assert result.result is stt.SpeechResultState.ERROR


async def _speak(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entity = hass.data["tts"].get_entity(
        _entity_id(hass, "tts", f"{entry.entry_id}_tts")
    )
    with pytest.raises(HomeAssistantError):
        await entity.async_get_tts_audio("Hi", "en", {})


@pytest.mark.parametrize("use", [_chat, _transcribe, _speak])
async def test_key_revoked_while_running_starts_reauth(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry, use
) -> None:
    """The first request a revoked key fails asks for a new one, only once."""
    fake_xai.api_key = "another-key"
    for _ in range(2):
        await use(hass, setup_entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert flow["context"]["entry_id"] == setup_entry.entry_id


@pytest.mark.parametrize("use", [_transcribe, _speak])
async def test_key_without_voice_access_starts_no_reauth(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry, use
) -> None:
    """A working key that's only refused a feature isn't asked for again."""
    fake_xai.voice_access = False
    await use(hass, setup_entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hass.config_entries.flow.async_progress()


async def test_failed_key_check_starts_no_reauth(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """When xAI can't say whether the key works, nothing is asked."""
    fake_xai.voice_access = False
    fake_xai.models_error = (500, "Internal error")
    await _speak(hass, setup_entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hass.config_entries.flow.async_progress()


async def test_conversation_streams_text(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """Text deltas become the spoken response."""
    hass.config_entries.async_update_entry(
        setup_entry, options={**setup_entry.options, CONF_LLM_HASS_API: []}
    )
    await hass.async_block_till_done()

    fake_xai.response_scripts.append(_text_script("Hello", " there", "!"))
    result = await conversation.async_converse(
        hass,
        "hi",
        None,
        Context(),
        agent_id=_entity_id(hass, "conversation", setup_entry.entry_id),
    )

    assert result.response.speech["plain"]["speech"] == "Hello there!"
    request = fake_xai.response_requests[0]
    assert request["model"] == "grok-4.20-0309-non-reasoning"
    assert request["stream"] is True
    assert request["store"] is False
    assert request["prompt_cache_key"] == setup_entry.entry_id
    assert "reasoning" not in request
    assert "tools" not in request
    assert [item["role"] for item in request["input"]] == ["system", "user"]


async def test_conversation_tool_call_and_reasoning(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """Tools run, and results and encrypted reasoning go back on the next request."""
    llm.async_register_api(hass, EchoAPI(hass=hass, id="echo_api", name="Echo"))
    hass.config_entries.async_update_entry(
        setup_entry,
        options={
            **setup_entry.options,
            CONF_LLM_HASS_API: ["echo_api"],
            CONF_CHAT_MODEL: "grok-4.7",
            CONF_WEB_SEARCH: True,
        },
    )
    await hass.async_block_till_done()

    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "secret"}
    fake_xai.response_scripts.append(
        [
            {"type": "response.output_item.done", "item": reasoning},
            {
                "type": "response.output_item.done",
                "item": {"type": "web_search_call", "id": "ws_1"},
            },
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "echo",
                    "arguments": json.dumps({"text": "ping"}),
                },
            },
            {"type": "response.completed", "response": {}},
        ]
    )
    fake_xai.response_scripts.append(_text_script("Echoed ping."))

    result = await conversation.async_converse(
        hass,
        "echo ping",
        None,
        Context(),
        agent_id=_entity_id(hass, "conversation", setup_entry.entry_id),
    )

    assert result.response.speech["plain"]["speech"] == "Echoed ping."
    first, second = fake_xai.response_requests
    assert first["reasoning"] == {"effort": "low"}
    assert first["tools"][0]["type"] == "function"
    assert first["tools"][0]["name"] == "echo"
    assert first["tools"][0]["parameters"]["properties"] == {"text": {"type": "string"}}
    assert first["tools"][-1] == {"type": "web_search"}
    assert first["include"] == ["no_inline_citations"]
    assert "without links" in first["input"][0]["content"]

    assert second["input"][-3:-1] == [
        reasoning,
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "echo",
            "arguments": '{"text":"ping"}',
        },
    ]
    output = second["input"][-1]
    assert output["type"] == "function_call_output"
    assert output["call_id"] == "call_1"
    assert json.loads(output["output"])["data"] == {"echoed": "ping"}


class ScheduleTool(llm.Tool):
    """Tool whose parameters are a union, like Home Assistant 2026.12's schedule."""

    name = "schedule"
    description = "Run a command later"
    parameters = vol.Schema(
        vol.Any(
            {vol.Required("command"): str, vol.Optional("delay"): int},
            {vol.Required("command"): str, vol.Required("time"): str},
            None,
        )
    )

    async def async_call(self, hass, tool_input, llm_context):
        """Call the tool."""
        return llm.ToolResult(data={})


class ScheduleAPI(llm.API):
    """LLM API exposing the schedule tool."""

    async def async_get_api_instance(self, llm_context):
        """Return the instance."""
        return llm.APIInstance(
            api=self, api_prompt="", llm_context=llm_context, tools=[ScheduleTool()]
        )


async def test_a_missing_api_does_not_stop_the_others(
    hass: HomeAssistant,
    fake_xai: FakeXai,
    setup_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An MCP server that's down only costs its own tools; with none left, it errors."""
    llm.async_register_api(hass, EchoAPI(hass=hass, id="echo_api", name="Echo"))
    agent_id = _entity_id(hass, "conversation", setup_entry.entry_id)
    hass.config_entries.async_update_entry(
        setup_entry,
        options={**setup_entry.options, CONF_LLM_HASS_API: ["echo_api", "mcp-gone"]},
    )
    fake_xai.response_scripts.append(_text_script("Sure."))
    result = await conversation.async_converse(
        hass, "hi", None, Context(), agent_id=agent_id
    )
    assert result.response.speech["plain"]["speech"] == "Sure."
    assert [tool["name"] for tool in fake_xai.response_requests[0]["tools"]] == ["echo"]
    assert "Answering without mcp-gone" in caplog.text

    hass.config_entries.async_update_entry(
        setup_entry,
        options={**setup_entry.options, CONF_LLM_HASS_API: ["mcp-gone"]},
    )
    result = await conversation.async_converse(
        hass, "hi", None, Context(), agent_id=agent_id
    )
    assert result.response.error_code == "unknown"
    assert len(fake_xai.response_requests) == 1


@pytest.mark.parametrize(
    ("data", "sent"),
    [
        # Music Assistant's: the same answer twice
        (
            {
                "content": [
                    {"type": "text", "text": '{"items": [{"name": "Dreams"}]}'}
                ],
                "structuredContent": {"items": [{"name": "Dreams"}]},
                "isError": False,
            },
            {
                "structuredContent": {"items": [{"name": "Dreams"}]},
                "isError": False,
            },
        ),
        # Text that says something else, or a server without structured content
        (
            {
                "content": [{"type": "text", "text": "Found one"}],
                "structuredContent": {"count": 1},
            },
            {
                "content": [{"type": "text", "text": "Found one"}],
                "structuredContent": {"count": 1},
            },
        ),
        (
            {"content": [{"type": "text", "text": "Not allowed"}], "isError": True},
            {"content": [{"type": "text", "text": "Not allowed"}], "isError": True},
        ),
        ({"success": True}, {"success": True}),
    ],
)
async def test_mcp_results_are_sent_once(
    hass: HomeAssistant,
    fake_xai: FakeXai,
    setup_entry: MockConfigEntry,
    data: dict,
    sent: dict,
) -> None:
    """A tool result reaches Grok without the text copy of its structured content."""
    llm.async_register_api(hass, EchoAPI(hass=hass, id="echo_api", name="Echo"))
    hass.config_entries.async_update_entry(
        setup_entry,
        options={**setup_entry.options, CONF_LLM_HASS_API: ["echo_api"]},
    )
    call = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "echo",
        "arguments": '{"text": "x"}',
    }
    fake_xai.response_scripts.append(
        [
            {"type": "response.output_item.done", "item": call},
            {"type": "response.completed", "response": {}},
        ]
    )
    fake_xai.response_scripts.append(_text_script("Done."))
    with patch.object(EchoTool, "async_call", return_value=llm.ToolResult(data=data)):
        await conversation.async_converse(
            hass,
            "hi",
            None,
            Context(),
            agent_id=_entity_id(hass, "conversation", setup_entry.entry_id),
        )
    output = fake_xai.response_requests[1]["input"][-1]
    assert output["type"] == "function_call_output"
    assert json.loads(output["output"]) == {"data": sent, "error": False}


async def test_union_tool_parameters_become_one_object(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """xAI refuses a tool whose parameters' root is a union: it gets one object."""
    llm.async_register_api(hass, ScheduleAPI(hass=hass, id="sched_api", name="S"))
    hass.config_entries.async_update_entry(
        setup_entry,
        options={**setup_entry.options, CONF_LLM_HASS_API: ["sched_api"]},
    )
    await hass.async_block_till_done()
    fake_xai.response_scripts.append(_text_script("Sure."))

    await conversation.async_converse(
        hass,
        "turn the lights off in an hour",
        None,
        Context(),
        agent_id=_entity_id(hass, "conversation", setup_entry.entry_id),
    )

    (request,) = fake_xai.response_requests
    parameters = request["tools"][0]["parameters"]
    assert "anyOf" not in parameters
    assert "oneOf" not in parameters
    assert parameters["type"] == "object"
    assert parameters["properties"] == {
        "command": {"type": "string"},
        "delay": {"type": "integer"},
        "time": {"type": "string"},
    }
    # Required only where every shape requires it
    assert parameters["required"] == ["command"]


async def test_tts_streams_and_prewarms(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """Text is forwarded as it arrives, and the next turn reuses a warm socket."""
    entity = hass.data["tts"].get_entity(
        _entity_id(hass, "tts", f"{setup_entry.entry_id}_tts")
    )
    assert entity.async_supports_streaming_input()
    assert [v.voice_id for v in entity.async_get_supported_voices("en")] == [
        "eve",
        "rex",
    ]

    received: list[bytes] = []
    release = asyncio.Event()

    async def message_gen() -> AsyncGenerator[str]:
        yield "Hello **there**. "
        # Audio for the first chunk must arrive before the text is complete
        await release.wait()
        yield "Second sentence."

    response = await entity.async_stream_tts_audio(
        TTSAudioRequest("en", {"voice": "rex"}, message_gen())
    )
    assert response.extension == "mp3"
    async for chunk in response.data_gen:
        received.append(chunk)
        release.set()

    assert received == [b"<Hello there. >", b"<Second sentence.>"]
    assert fake_xai.tts_connections == [
        {
            "language": "en",
            "voice": "rex",
            "codec": "mp3",
            "speed": "1.0",
            "optimize_streaming_latency": "1",
        }
    ]

    # A conversation turn opens the next connection ahead of time
    client = setup_entry.runtime_data
    client.async_prewarm_tts()
    client.async_prewarm_tts()
    await client._tts_warm[1]
    assert len(fake_xai.tts_connections) == 2

    async def one_chunk() -> AsyncGenerator[str]:
        yield "Again."

    response = await entity.async_stream_tts_audio(
        TTSAudioRequest("en", {"voice": "rex"}, one_chunk())
    )
    assert [chunk async for chunk in response.data_gen] == [b"<Again.>"]
    assert len(fake_xai.tts_connections) == 2

    # Different settings do not reuse a warm connection, and empty text ends cleanly
    client.async_prewarm_tts()

    async def nothing() -> AsyncGenerator[str]:
        yield "  "

    response = await entity.async_stream_tts_audio(TTSAudioRequest("de", {}, nothing()))
    assert [chunk async for chunk in response.data_gen] == []
    assert fake_xai.tts_connections[-1]["language"] == "de"
    assert fake_xai.tts_connections[-1]["voice"] == "eve"


async def test_tts_rest(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """A complete message uses the REST endpoint."""
    entity = hass.data["tts"].get_entity(
        _entity_id(hass, "tts", f"{setup_entry.entry_id}_tts")
    )
    assert await entity.async_get_tts_audio("Hi *you*", "en", {}) == (
        "mp3",
        b"rest-audio",
    )
    assert fake_xai.tts_requests == [
        {"text": "Hi you", "language": "en", "voice_id": "eve", "speed": 1.0}
    ]


async def test_stt_streams(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """Audio is forwarded chunk by chunk and the final transcript returned."""
    entity = hass.data["stt"].get_entity(
        _entity_id(hass, "stt", f"{setup_entry.entry_id}_stt")
    )

    async def audio() -> AsyncGenerator[bytes]:
        yield b"\x01\x02"
        yield b""
        yield b"\x03\x04"

    result = await entity.async_process_audio_stream(
        stt.SpeechMetadata(
            language="en-US",
            format=stt.AudioFormats.WAV,
            codec=stt.AudioCodecs.PCM,
            bit_rate=stt.AudioBitRates.BITRATE_16,
            sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
            channel=stt.AudioChannels.CHANNEL_MONO,
        ),
        audio(),
    )

    assert result.result == stt.SpeechResultState.SUCCESS
    assert result.text == "Turn on the lights. Then lock the door. Thanks."
    assert fake_xai.stt_audio == b"\x01\x02\x03\x04"
    assert fake_xai.stt_connections == [
        {"sample_rate": "16000", "encoding": "pcm", "language": "en", "format": "true"}
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("grok-4.7", True),
        ("grok-4.5", True),
        ("grok-5", True),
        ("grok-4.3", False),
        ("grok-4.20-0309-reasoning", False),
        ("grok-4.20-0309-non-reasoning", False),
        ("grok-build-0.1", False),
    ],
)
def test_supports_reasoning_effort(model: str, expected: bool) -> None:
    """Only grok-4.5 and newer take reasoning.effort."""
    assert _supports_reasoning_effort(model) is expected


async def test_ai_task_generate_data(
    hass: HomeAssistant,
    fake_xai: FakeXai,
    setup_entry: MockConfigEntry,
    tmp_path: Path,
) -> None:
    """Data tasks return text, or parsed JSON for a structure, and send images."""
    entity_id = _entity_id(hass, "ai_task", f"{setup_entry.entry_id}_ai_task")

    fake_xai.response_scripts.append(_text_script("A short ", "poem."))
    result = await ai_task.async_generate_data(
        hass, task_name="Poem", entity_id=entity_id, instructions="Write a poem"
    )
    assert result.data == "A short poem."
    assert "text" not in fake_xai.response_requests[0]

    image = tmp_path / "door.png"
    image.write_bytes(b"png-bytes")
    fake_xai.response_scripts.append(_text_script('{"open": ', "true}"))
    with patch(
        "homeassistant.components.media_source.async_resolve_media",
        return_value=media_source.PlayMedia(
            url="http://example/door.png", mime_type="image/png", path=image
        ),
    ):
        result = await ai_task.async_generate_data(
            hass,
            task_name="Door state",
            entity_id=entity_id,
            instructions="Is the door open?",
            structure=vol.Schema({vol.Required("open"): bool}),
            attachments=[
                {"media_content_id": "media-source://media/door.png"},
            ],
        )
    assert result.data == {"open": True}

    request = fake_xai.response_requests[1]
    text_format = request["text"]["format"]
    assert text_format["type"] == "json_schema"
    assert text_format["name"] == "door_state"
    assert text_format["strict"] is True
    assert text_format["schema"]["properties"] == {"open": {"type": "boolean"}}
    assert text_format["schema"]["required"] == ["open"]
    assert request["input"][-1] == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "Is the door open?"},
            {"type": "input_image", "image_url": "data:image/png;base64,cG5nLWJ5dGVz"},
        ],
    }


@pytest.mark.parametrize(
    ("name", "mime_type", "create", "message"),
    [
        ("missing.png", "image/png", False, "does not exist"),
        ("notes.txt", "text/plain", True, "is not an image"),
        ("unknown", None, True, "is not an image"),
    ],
)
async def test_ai_task_rejects_bad_attachments(
    hass: HomeAssistant,
    fake_xai: FakeXai,
    setup_entry: MockConfigEntry,
    tmp_path: Path,
    name: str,
    mime_type: str | None,
    create: bool,
    message: str,
) -> None:
    """A missing or non-image attachment fails before anything is sent to xAI."""
    entity_id = _entity_id(hass, "ai_task", f"{setup_entry.entry_id}_ai_task")
    path = tmp_path / name
    if create:
        path.write_bytes(b"not an image")

    with (
        patch(
            "homeassistant.components.media_source.async_resolve_media",
            return_value=media_source.PlayMedia(
                url=f"http://example/{name}", mime_type=mime_type, path=path
            ),
        ),
        pytest.raises(HomeAssistantError, match=message),
    ):
        await ai_task.async_generate_data(
            hass,
            task_name="Attachment",
            entity_id=entity_id,
            instructions="Describe this",
            attachments=[{"media_content_id": f"media-source://media/{name}"}],
        )
    assert fake_xai.response_requests == []


async def test_ai_task_generate_image(
    hass: HomeAssistant, fake_xai: FakeXai, setup_entry: MockConfigEntry
) -> None:
    """Image tasks use the image generation endpoint."""
    entity = hass.data["ai_task"].get_entity(
        _entity_id(hass, "ai_task", f"{setup_entry.entry_id}_ai_task")
    )
    assert entity.supported_features & ai_task.AITaskEntityFeature.GENERATE_IMAGE

    with (
        chat_session.async_get_chat_session(hass, context=None) as session,
        conversation.async_get_chat_log(hass, session) as chat_log,
    ):
        result = await entity._async_generate_image(
            ai_task.GenImageTask(name="Cat", instructions="A cat"), chat_log
        )

    assert result.image_data == b"\xff\xd8jpeg"
    assert result.mime_type == "image/jpeg"
    assert result.model == "grok-imagine-image-2.0"
    assert fake_xai.image_requests == [
        {
            "model": "grok-imagine-image-2.0",
            "prompt": "A cat",
            "response_format": "b64_json",
        }
    ]
