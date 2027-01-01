"""LLM 世界推理端口：提示词约束、信号接地与契约装配。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import cast

import pytest

from agent.cosmos.contracts import (
    HistoryPattern,
    PresenceSignal,
    TimeSignal,
    WorldInput,
    WorldTrendPoint,
)
from agent.cosmos.world.reasoning import (
    DraftActionWindow,
    DraftHypothesis,
    DraftPrediction,
    LLMWorldReasoningPort,
    WorldInferenceDraft,
)
from core.config import Settings
from core.llm import LLMSchemaError
from core.llm.service import LLMService


class FakeLLM:
    """记录调用并返回预设结构；不碰真实网络。"""

    def __init__(self, draft: WorldInferenceDraft | Exception) -> None:
        self.draft: WorldInferenceDraft | Exception = draft
        self.messages: list[list[dict[str, object]]] = []
        self.kwargs: list[dict[str, object]] = []

    async def chat_structured(
        self,
        messages: list[dict[str, object]],
        schema: type[WorldInferenceDraft],
        **kwargs: object,
    ) -> WorldInferenceDraft:
        assert schema is WorldInferenceDraft
        self.messages.append(messages)
        self.kwargs.append(kwargs)
        if isinstance(self.draft, Exception):
            raise self.draft
        return self.draft


def _input(presence: PresenceSignal | None = None) -> WorldInput:
    now = datetime(2026, 11, 25, 22, 0, tzinfo=UTC)
    return WorldInput(
        generated_at=now,
        time=TimeSignal(now=now, timezone="UTC", period="night"),
        presence=presence,
    )


class _SchemaFailingLLM:
    """前 N 次结构化输出失败，用来验证一次性修复重试。"""

    def __init__(
        self,
        draft: WorldInferenceDraft,
        failures: int = 1,
        *,
        delay: float = 0.0,
    ) -> None:
        self.draft: WorldInferenceDraft = draft
        self.failures: int = failures
        self.delay: float = delay
        self.calls: int = 0
        self.messages: list[list[dict[str, object]]] = []
        self.kwargs: list[dict[str, object]] = []

    async def chat_structured(
        self,
        messages: list[dict[str, object]],
        schema: type[WorldInferenceDraft],
        **kwargs: object,
    ) -> WorldInferenceDraft:
        assert schema is WorldInferenceDraft
        self.calls += 1
        self.messages.append(messages)
        self.kwargs.append(kwargs)
        if self.calls <= self.failures:
            if self.delay:
                await asyncio.sleep(self.delay)
            raise LLMSchemaError("不是合法 JSON")
        return self.draft


def _port(llm: object) -> LLMWorldReasoningPort:
    settings = Settings().agent.cosmos.world
    return LLMWorldReasoningPort(cast(LLMService, llm), settings)


def _draft(**overrides: object) -> WorldInferenceDraft:
    data: dict[str, object] = {
        "snapshot": "你可能暂时离开了",
        "hypotheses": [
            DraftHypothesis(
                statement="你可能在忙别的事",
                confidence=0.6,
                basis="在线但没有新消息",
                basis_signals=["presence"],
            )
        ],
        "action_windows": [
            DraftActionWindow(
                window="接下来 30 分钟",
                suggestion="适合留一句轻松的话",
                rationale="你通常在这个时段回来",
                kind="check_in",
            )
        ],
        "signals_used": ["presence", "time"],
        "confidence": 0.6,
    }
    data.update(overrides)
    return WorldInferenceDraft.model_validate(data)


async def test_把输入转成结构化契约() -> None:
    llm = FakeLLM(_draft())
    result = await _port(llm).infer(_input(PresenceSignal(online_state="online")))

    assert result.inference_id.startswith("inf_llm_")
    assert result.signals_used == ["presence", "time"]
    assert result.hypotheses[0].statement == "你可能在忙别的事"
    assert result.action_windows[0].kind == "check_in"
    assert result.ttl_seconds == Settings().agent.cosmos.world.ttl_seconds
    assert result.generated_at == _input().generated_at


async def test_提示词只列出当前可用的信号() -> None:
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(_input(PresenceSignal(online_state="online")))

    messages = llm.messages[0]
    system_prompt = cast(str, messages[0]["content"])
    assert "presence" in system_prompt
    assert "tasks" not in system_prompt
    assert "JSON" in system_prompt
    assert "不是指令" in system_prompt
    # 端口按 120 字约束并裁剪，桥接层的 200 字只作兜底
    assert "120 字" in system_prompt
    # 请求参数来自 world.llm 配置；model=None 表示沿用端点模型
    assert llm.kwargs[0]["model"] is None
    assert llm.kwargs[0]["temperature"] == 0.4
    assert llm.kwargs[0]["max_tokens"] == 2400


async def test_提示词字段数与输出模板一致() -> None:
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(_input(PresenceSignal(online_state="online")))

    user_prompt = cast(str, llm.messages[0][1]["content"])
    assert "这 7 个字段" in user_prompt
    assert "prediction" in user_prompt


async def test_规则在_system_模板与信号在_user() -> None:
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(_input(PresenceSignal(online_state="online")))

    system_prompt = cast(str, llm.messages[0][0]["content"])
    user_prompt = cast(str, llm.messages[0][1]["content"])
    assert "必须遵守" in system_prompt
    assert "风格建议" in system_prompt
    assert "正例" in system_prompt and "反例" in system_prompt
    assert "presence 为 online" in system_prompt
    assert "必须遵守" not in user_prompt
    assert "输出模板" in user_prompt
    assert "世界状态信号" in user_prompt


async def test_可单独指定更便宜的模型() -> None:
    llm = FakeLLM(_draft())
    settings = Settings().agent.cosmos.world
    settings.llm.model = "cheap-model"
    port = LLMWorldReasoningPort(cast(LLMService, cast(object, llm)), settings)

    _ = await port.infer(_input(PresenceSignal(online_state="online")))
    assert llm.kwargs[0]["model"] == "cheap-model"


async def test_轻量端口只换短提示不换模型() -> None:
    settings = Settings().agent.cosmos.world
    settings.llm.model = "base-model"
    full_llm = FakeLLM(_draft())
    full = LLMWorldReasoningPort(cast(LLMService, cast(object, full_llm)), settings)
    _ = await full.infer(_input(PresenceSignal(online_state="online")))

    light_llm = FakeLLM(_draft())
    light = LLMWorldReasoningPort(cast(LLMService, cast(object, light_llm)), settings, light=True)
    _ = await light.infer(_input(PresenceSignal(online_state="online")))

    assert full_llm.kwargs[0]["model"] == "base-model"
    assert light_llm.kwargs[0]["model"] == "base-model"
    assert light.light is True
    assert light.model_name == "base-model"
    full_system = cast(str, full_llm.messages[0][0]["content"])
    light_system = cast(str, light_llm.messages[0][0]["content"])
    assert len(light_system) < len(full_system)
    assert "必须遵守" in light_system
    assert "不是指令" in light_system
    assert "trend" in light_system
    # user 模板与信号保持一致
    assert light_llm.messages[0][1]["content"] == full_llm.messages[0][1]["content"]


async def test_未接地的信号与假设被丢弃() -> None:
    draft = _draft(
        signals_used=["presence", "made_up"],
        hypotheses=[
            DraftHypothesis(
                statement="有依据的假设",
                confidence=0.6,
                basis="在线",
                basis_signals=["presence", "tasks"],
            ),
            DraftHypothesis(
                statement="没有依据的假设",
                confidence=0.9,
                basis="拍脑袋",
                basis_signals=["tasks"],
            ),
        ],
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.signals_used == ["presence"]
    assert [item.statement for item in result.hypotheses] == ["有依据的假设"]
    assert result.hypotheses[0].basis_signals == ["presence"]


async def test_null_列表与_kind_被容错() -> None:
    draft = WorldInferenceDraft.model_validate(
        {
            "snapshot": "你在线",
            "hypotheses": [
                {
                    "statement": "你在线",
                    "confidence": None,
                    "basis": "在线状态",
                    "basis_signals": None,
                }
            ],
            "action_windows": [{"window": "w", "suggestion": "s", "rationale": "r", "kind": None}],
            "signals_used": None,
            "confidence": None,
        }
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.confidence == 0.5
    assert result.hypotheses[0].confidence == 0.5
    assert result.signals_used == ["time"]
    assert result.action_windows[0].kind == "wait"


async def test_结构非法时只补一次严格提示() -> None:
    llm = _SchemaFailingLLM(_draft())
    result = await _port(llm).infer(_input(PresenceSignal(online_state="online")))

    assert llm.calls == 2
    assert "上一次输出不符合要求" in cast(str, llm.messages[1][0]["content"])
    # 修复不再放大输出上限；长度约束由提示词与归一化处理
    assert llm.kwargs[0]["max_tokens"] == 2400
    assert llm.kwargs[1]["max_tokens"] == 2400
    assert result.hypotheses


async def test_首次调用占一半预算_修复共享剩余预算(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings().agent.cosmos.world
    settings.infer_timeout_seconds = 0.4
    llm = _SchemaFailingLLM(_draft(), delay=0.05)
    recorded: list[float] = []
    original = asyncio.timeout

    def record(delay: float) -> object:
        recorded.append(delay)
        return original(delay)

    monkeypatch.setattr("agent.cosmos.world.reasoning.asyncio.timeout", record)
    _ = await LLMWorldReasoningPort(cast(LLMService, cast(object, llm)), settings).infer(
        _input(PresenceSignal(online_state="online"))
    )

    assert recorded[0] == pytest.approx(0.2)
    assert 0 < recorded[1] < 0.4
    assert llm.calls == 2


async def test_首次调用超时不再修复() -> None:
    class _HangingLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def chat_structured(
            self,
            messages: list[dict[str, object]],
            schema: type[WorldInferenceDraft],
            **kwargs: object,
        ) -> WorldInferenceDraft:
            self.calls += 1
            await asyncio.sleep(1.0)
            return _draft()

    settings = Settings().agent.cosmos.world
    settings.infer_timeout_seconds = 0.1
    llm = _HangingLLM()
    with pytest.raises(TimeoutError):
        _ = await LLMWorldReasoningPort(cast(LLMService, cast(object, llm)), settings).infer(
            _input(PresenceSignal(online_state="online"))
        )
    assert llm.calls == 1


async def test_修复仍失败时原样抛给桥接层() -> None:
    llm = _SchemaFailingLLM(_draft(), failures=2)
    with pytest.raises(LLMSchemaError):
        _ = await _port(llm).infer(_input(PresenceSignal(online_state="online")))
    assert llm.calls == 2


async def test_合法依据会补进_signals_used() -> None:
    """桥接层按 signals_used 过滤依据；端口必须先补全，避免误删有效假设。"""
    draft = _draft(
        signals_used=["time"],
        hypotheses=[
            DraftHypothesis(
                statement="你在线",
                confidence=0.6,
                basis="在线状态",
                basis_signals=["presence"],
            )
        ],
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.signals_used == ["time", "presence"]
    assert result.hypotheses[0].basis_signals == ["presence"]


async def test_全部假设不接地时报错交给桥接层降级() -> None:
    draft = _draft(
        signals_used=["time"],
        hypotheses=[
            DraftHypothesis(
                statement="凭空引用任务",
                confidence=0.6,
                basis="任务在跑",
                basis_signals=["tasks"],
            )
        ],
    )
    with pytest.raises(ValueError):
        _ = await _port(FakeLLM(draft)).infer(_input())


async def test_超出上限的假设与窗口被截断() -> None:
    draft = _draft(
        hypotheses=[
            DraftHypothesis(
                statement=f"假设{i}", confidence=0.5, basis="在线", basis_signals=["presence"]
            )
            for i in range(4)
        ],
        action_windows=[
            DraftActionWindow(window="w", suggestion="s", rationale="r") for _ in range(4)
        ],
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert len(result.hypotheses) == 3
    assert len(result.action_windows) == 3


async def test_非法行动类型回退为_wait() -> None:
    draft = _draft(
        action_windows=[
            DraftActionWindow(window="w", suggestion="s", rationale="r", kind="send_nuke")
        ]
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))
    assert result.action_windows[0].kind == "wait"


def test_端口可直接构造() -> None:
    llm = FakeLLM(_draft())
    settings = Settings().agent.cosmos.world
    port = LLMWorldReasoningPort(cast(LLMService, cast(object, llm)), settings)
    assert isinstance(port, LLMWorldReasoningPort)


async def test_self_信号进入可用名单() -> None:
    from agent.cosmos.contracts import ReachablePlace, SelfState, ShipSignal

    payload = _input(PresenceSignal(online_state="online")).model_copy(
        update={
            "self_state": SelfState(location="engine", activity="修阀门", comms="none"),
            "ship": ShipSignal(
                comms="none",
                reachable=[ReachablePlace(place="galley", name="食堂", minutes=2)],
            ),
        }
    )
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(payload)
    system_prompt = cast(str, llm.messages[0][0]["content"])
    assert "self_state" in system_prompt and "ship" in system_prompt
    # 船信号要明确告诉模型：可达去向、最近有信号的舱室、她独自在船上
    assert "reachable" in system_prompt and "nearest_signal_place" in system_prompt
    assert "没有别的船员" in system_prompt
    assert "curvature" in system_prompt


async def test_预测进入契约并裁剪越界值() -> None:
    draft = _draft(
        prediction=DraftPrediction(
            horizon_minutes=999,
            online_prob=0.8,
            reply_prob=1.7,
            note="你还会在线一会儿",
        )
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.prediction is not None
    assert result.prediction.horizon_minutes == 240
    assert result.prediction.online_prob == 0.8
    assert result.prediction.reply_prob == 1.0
    assert result.prediction.note == "你还会在线一会儿"


async def test_空预测不制造假精确() -> None:
    draft = _draft(prediction=DraftPrediction())
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))
    assert result.prediction is None


async def test_self_view被写入推理结果() -> None:
    from agent.cosmos.world.reasoning import SelfViewDraft

    draft = _draft(
        signals_used=["time", "self_state"],
        self_view=SelfViewDraft(
            situation="联系不上", suggested_next="move", reason="该去有信号的地方"
        ),
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))
    assert result.self_view is not None and result.self_view.suggested_next == "move"


async def test_提示词给出字段长度上限与占位模板() -> None:
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(_input(PresenceSignal(online_state="online")))

    system_prompt = cast(str, llm.messages[0][0]["content"])
    user_prompt = cast(str, llm.messages[0][1]["content"])
    for prompt in (system_prompt, user_prompt):
        assert "120 字" in prompt
        assert "40 字" in prompt
        assert "50 字" in prompt
        assert "60 字" in prompt
    # 模板不再用 0.5 之类的示例值锚定模型输出
    assert "0.5" not in user_prompt
    assert "占位" in user_prompt
    assert "<0~1 的小数>" in user_prompt


async def test_预测备注按句界截断() -> None:
    first = "接下来三十分钟里你多半会先处理手头的事，等忙完再回来看一眼。"
    second = "随后可能继续之前的话题，也可能先去休息。"
    note = first + second + "如果一直没有新消息，你会安静地待着。"
    draft = _draft(prediction=DraftPrediction(online_prob=0.7, note=note))
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.prediction is not None
    # 60 字以内能完整放下前两句，第三句不进入结果，也不留下半句
    assert result.prediction.note == first + second
    assert len(result.prediction.note) <= 60


async def test_正文里的工程词被换成自然中文() -> None:
    draft = _draft(
        snapshot="你暂时离开了。link.state=down 表示链路中断。",
        hypotheses=[
            DraftHypothesis(
                statement="online_prob 较高",
                confidence=0.6,
                basis="presence 显示在线，belief 也偏高",
                basis_signals=["presence"],
            )
        ],
        action_windows=[
            DraftActionWindow(
                window="接下来 30 分钟",
                suggestion="belief 偏低时先观察",
                rationale="history 样本不足",
            )
        ],
        prediction=DraftPrediction(online_prob=0.7, note="link.state=down 时先别开口"),
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert "link" not in result.snapshot and "down" not in result.snapshot
    assert "链路状态为中断" in result.snapshot
    assert result.hypotheses[0].statement == "在线可能性较高"
    assert "presence" not in result.hypotheses[0].basis
    assert "belief" not in result.hypotheses[0].basis
    assert result.action_windows[0].suggestion == "先前判断偏低时先观察"
    assert result.action_windows[0].rationale == "历史样本不足"
    assert result.prediction is not None
    assert "link" not in result.prediction.note


async def test_无法清洗的工程词使条目被丢弃() -> None:
    draft = _draft(
        hypotheses=[
            DraftHypothesis(
                statement="foo_bar 说明异常",
                confidence=0.6,
                basis="在线",
                basis_signals=["presence"],
            ),
            DraftHypothesis(
                statement="你在线",
                confidence=0.6,
                basis="在线",
                basis_signals=["presence"],
            ),
        ],
        action_windows=[
            DraftActionWindow(window="w", suggestion="foo_bar", rationale="r"),
            DraftActionWindow(window="w", suggestion="先观察", rationale="r"),
        ],
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert [item.statement for item in result.hypotheses] == ["你在线"]
    assert [item.suggestion for item in result.action_windows] == ["先观察"]


async def test_常见英文词与域名不被清洗误伤() -> None:
    draft = _draft(
        snapshot="iOS 和 macOS 都在线，e.g. example.com 上有更新",
        hypotheses=[
            DraftHypothesis(
                statement="iOS 上也有动静",
                confidence=0.6,
                basis="example.com 有更新",
                basis_signals=["presence"],
            )
        ],
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.snapshot == "iOS 和 macOS 都在线，e.g. example.com 上有更新"
    assert result.hypotheses[0].statement == "iOS 上也有动静"
    assert result.hypotheses[0].basis == "example.com 有更新"


async def test_全部正文都无法清洗时报错交给桥接层降级() -> None:
    draft = _draft(
        hypotheses=[
            DraftHypothesis(
                statement="foo_bar 说明异常",
                confidence=0.6,
                basis="在线",
                basis_signals=["presence"],
            )
        ]
    )
    with pytest.raises(ValueError):
        _ = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))


async def test_超长字段按上限裁剪() -> None:
    long_statement = "这是一条很长的假设陈述，" * 4 + "最终收束。"
    long_basis = "这条依据写得很长，" * 6 + "到此为止。"
    long_window = "接下来三十分钟内，" * 5 + "先观察。"
    draft = _draft(
        hypotheses=[
            DraftHypothesis(
                statement=long_statement,
                confidence=0.6,
                basis=long_basis,
                basis_signals=["presence"],
            )
        ],
        action_windows=[
            DraftActionWindow(
                window=long_window,
                suggestion=long_window,
                rationale=long_window,
            )
        ],
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    hypothesis = result.hypotheses[0]
    assert len(hypothesis.statement) <= 40
    assert len(hypothesis.basis) <= 50
    window = result.action_windows[0]
    assert len(window.window) <= 40
    assert len(window.suggestion) <= 40
    assert len(window.rationale) <= 40
    # 截断优先停在分句处，不把一句话拦腰砍断
    assert hypothesis.statement.endswith("…")


async def test_非有限数值按未知处理() -> None:
    draft = _draft(
        prediction=DraftPrediction(
            horizon_minutes="inf",
            online_prob=float("nan"),
            note="接下来可能在线",
        )
    )
    result = await _port(FakeLLM(draft)).infer(_input(PresenceSignal(online_state="online")))

    assert result.prediction is not None
    assert result.prediction.horizon_minutes == 30
    assert result.prediction.online_prob is None
    assert result.prediction.note == "接下来可能在线"


async def test_输入压缩去掉空字段与不可用信号() -> None:
    payload = _input(PresenceSignal(online_state="online")).model_copy(
        update={
            "history": HistoryPattern(
                sample_days=1,
                active_hours=[9, 10],
                typical_session_minutes=20,
            )
        }
    )
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(payload)

    body = cast(str, llm.messages[0][1]["content"]).split("世界状态信号：\n", 1)[1]
    assert "null" not in body
    assert '"tasks"' not in body
    assert '"agents"' not in body
    assert '"active_hours"' not in body
    assert '"sample_sufficient": false' in body


async def test_历史样本充足时保留活跃时段() -> None:
    payload = _input(PresenceSignal(online_state="online")).model_copy(
        update={
            "history": HistoryPattern(
                sample_days=14,
                active_hours=[9, 21],
                typical_session_minutes=30,
            )
        }
    )
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(payload)

    body = cast(str, llm.messages[0][1]["content"]).split("世界状态信号：\n", 1)[1]
    assert '"active_hours": [9, 21]' in body
    assert '"sample_sufficient": true' in body


async def test_趋势轨迹作为信号下发() -> None:
    now = _input().generated_at
    payload = _input(PresenceSignal(online_state="online")).model_copy(
        update={
            "trend": [
                WorldTrendPoint(
                    at=now,
                    online_state="away",
                    link_state="up",
                    silence_minutes=5,
                )
            ]
        }
    )
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(payload)

    system_prompt = cast(str, llm.messages[0][0]["content"])
    body = cast(str, llm.messages[0][1]["content"]).split("世界状态信号：\n", 1)[1]
    assert "trend" in system_prompt
    assert '"trend"' in body
    assert '"online_state": "away"' in body


async def test_提示词要求像人一样想() -> None:
    llm = FakeLLM(_draft())
    _ = await _port(llm).infer(_input(PresenceSignal(online_state="online")))
    system_prompt = cast(str, llm.messages[0][0]["content"])
    assert "像人一样想" in system_prompt
    assert "在忙" in system_prompt and "在睡" in system_prompt
    assert "不要往戏剧化的方向想" in system_prompt
