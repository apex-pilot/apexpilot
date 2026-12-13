"""多模态块出站：图片 / 音频 / 视频，以及「发不出去就报错」的约束。

最要紧的一条：每类块要么进请求，要么明确报错。静默丢弃会让「模型答非所问」
成为唯一症状——历史上图片和音频都吃过这个亏。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.message import ContentBlock, Message
from apexpilot.agentkit.model import ModelCapabilities, ModelCapabilityError
from apexpilot.providers.anthropic import _to_anthropic
from apexpilot.providers.openai_compat import OpenAICompatibleProvider, _to_openai


def _user(*blocks):
    return Message(role="user", content=tuple(blocks))


def test_image_goes_out_as_image_url():
    content = _to_openai(_user(ContentBlock.text_block("看"), ContentBlock.image("https://x/a.png")))[
        "content"
    ]
    assert content[0] == {"type": "text", "text": "看"}
    assert content[1] == {"type": "image_url", "image_url": {"url": "https://x/a.png"}}


def test_audio_goes_out_as_input_audio_base64():
    part = _to_openai(_user(ContentBlock.audio("data:audio/wav;base64,QUJD")))["content"][0]
    assert part == {"type": "input_audio", "input_audio": {"data": "QUJD", "format": "wav"}}


def test_audio_requires_inline_data_url():
    """OpenAI 兼容协议不接受音频的外部 URL，必须内联 base64。"""
    with pytest.raises(ModelCapabilityError, match="data: URL"):
        _to_openai(_user(ContentBlock.audio("https://x/a.wav")))


def test_video_goes_out_as_video_url():
    part = _to_openai(_user(ContentBlock.video("https://x/a.mp4")))["content"][0]
    assert part == {"type": "video_url", "video_url": {"url": "https://x/a.mp4"}}


def test_file_block_raises_instead_of_being_dropped():
    with pytest.raises(ModelCapabilityError, match="file"):
        _to_openai(_user(ContentBlock.file("https://x/a.pdf")))


def test_json_block_is_sent_as_text():
    block = ContentBlock.json_block({"a": 1})
    assert _to_openai(_user(block))["content"] == block.text


def test_anthropic_image_is_base64_source():
    _, messages = _to_anthropic([_user(ContentBlock.image("data:image/png;base64,QUJD"))])
    assert messages[0]["content"][0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
    }


def test_anthropic_rejects_media_it_cannot_carry():
    for block in (
        ContentBlock.audio("data:audio/wav;base64,QQ=="),
        ContentBlock.video("https://x/a.mp4"),
        ContentBlock.file("https://x/a.pdf"),
    ):
        with pytest.raises(ModelCapabilityError, match="不支持"):
            _to_anthropic([_user(block)])


@pytest.mark.asyncio
async def test_capability_check_rejects_video_when_not_declared():
    """未声明 supports_video 时，请求出站前就该被拒。"""
    provider = OpenAICompatibleProvider(
        api_key="k",
        model="m",
        base_url="https://x/v1",
        capabilities=ModelCapabilities(supports_tools=True),
    )
    with pytest.raises(ModelCapabilityError, match="supports_video"):
        async for _ in provider.astream([_user(ContentBlock.video("https://x/a.mp4"))]):
            pass
