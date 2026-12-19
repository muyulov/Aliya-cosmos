from datetime import UTC, datetime, timedelta
from random import Random

from agent.aliya.initiative import Initiative, PreferenceGate, TimeSignals
from agent.cosmos.contracts import ReadablePresence
from core.config.settings import AgentAliyaInitiativeSettings


def now() -> datetime:
    return datetime.now(UTC)


def test_default_is_wait() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings())
    decision = gate.long_gap(now=now(), last_user_at=now())
    assert decision.should_speak is False
    assert decision.reason == "default_wait"


def test_speaks_after_long_gap() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings())
    decision = gate.long_gap(now=now(), last_user_at=now() - timedelta(hours=3))
    assert decision.should_speak is True
    assert decision.reason == "long_gap"


def test_link_down_blocks() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings())
    decision = gate.allows(now=now(), presence=None, link="down")
    assert decision.should_speak is False
    assert decision.reason == "link_down"


def test_presence_away_blocks() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings())
    decision = gate.allows(
        now=now(),
        presence=ReadablePresence(summary="对方在忙", tone="away"),
        link="up",
    )
    assert decision.should_speak is False
    assert decision.reason == "presence"


def test_min_gap_blocks() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings())
    gate.record_proactive(now())
    decision = gate.allows(now=now(), presence=None, link="up")
    assert decision.should_speak is False
    assert decision.reason == "min_gap"


def test_unanswered_proactive_backs_off_exponentially() -> None:
    """连续两次没被回应：间隔放大到 4 倍，而不是停在 2 倍。"""
    gate = Initiative(AgentAliyaInitiativeSettings(min_gap_seconds=100, jitter=0))
    start = now()
    gate.record_proactive(start)
    gate.record_proactive(start + timedelta(seconds=101))
    gate.record_proactive(start + timedelta(seconds=202))

    for elapsed in (302, 402, 502):
        decision = gate.allows(
            now=start + timedelta(seconds=elapsed), presence=None, link="up"
        )
        assert decision.should_speak is False
        assert decision.reason == "min_gap"

    decision = gate.allows(now=start + timedelta(seconds=602), presence=None, link="up")
    assert decision.should_speak is True


def test_backoff_stops_at_configured_multiplier() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(min_gap_seconds=100, backoff_max=3, jitter=0))
    start = now()
    gate.record_proactive(start)
    for _ in range(4):
        gate.record_proactive(start + timedelta(seconds=1))

    early = gate.allows(now=start + timedelta(seconds=290), presence=None, link="up")
    assert early.should_speak is False
    late = gate.allows(now=start + timedelta(seconds=310), presence=None, link="up")
    assert late.should_speak is True


def test_rejected_cooldown_blocks_then_releases() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(reject_cooldown_seconds=60, jitter=0))
    start = now()
    gate.record_rejected(start)

    blocked = gate.allows(
        now=start + timedelta(seconds=59), presence=None, link="up"
    )
    assert blocked.should_speak is False
    assert blocked.reason == "cooldown_rejected"

    released = gate.allows(
        now=start + timedelta(seconds=61), presence=None, link="up"
    )
    assert released.should_speak is True


def test_silence_does_not_shorten_existing_cooldown() -> None:
    gate = Initiative(
        AgentAliyaInitiativeSettings(
            reject_cooldown_seconds=3600, silence_cooldown_seconds=60, jitter=0
        )
    )
    start = now()
    gate.record_rejected(start)
    gate.record_silence(start)

    decision = gate.allows(
        now=start + timedelta(minutes=2), presence=None, link="up"
    )
    assert decision.should_speak is False
    assert decision.reason == "cooldown_rejected"


def test_silence_cools_down_next_tick() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(silence_cooldown_seconds=900, jitter=0))
    start = now()
    gate.record_silence(start)

    assert gate.allows(now=start + timedelta(minutes=14), presence=None, link="up").reason == (
        "cooldown_silence"
    )
    assert gate.allows(now=start + timedelta(minutes=16), presence=None, link="up").should_speak


def test_user_reply_clears_cooldown() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(reject_cooldown_seconds=3600, jitter=0))
    start = now()
    gate.record_rejected(start)
    gate.record_user_reply()

    decision = gate.allows(
        now=start + timedelta(seconds=1), presence=None, link="up"
    )
    assert decision.should_speak is True


def test_state_remembers_unanswered_and_reason() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(min_gap_seconds=0))
    start = now()
    gate.record_proactive(start, reason="失眠且对方超过 2 小时没来")
    gate.record_proactive(start + timedelta(seconds=1), reason="深夜刷信息")

    state = gate.state()
    assert state.unanswered == 2
    assert state.last_reason == "深夜刷信息"
    assert state.last_at == start + timedelta(seconds=1)


def test_interval_jitter_stays_within_bounds() -> None:
    """抖动只改变等待长短，不越过配置给出的上下界。"""
    settings = AgentAliyaInitiativeSettings(min_gap_seconds=100, jitter=0.25)
    start = now()
    for seed in range(20):
        gate = Initiative(settings, rng=Random(seed))
        gate.record_proactive(start)
        early = gate.allows(now=start + timedelta(seconds=74), presence=None, link="up")
        latest = gate.allows(now=start + timedelta(seconds=126), presence=None, link="up")
        assert early.should_speak is False
        assert latest.should_speak is True


def test_intervals_are_not_fixed() -> None:
    """同样的配置与起点，不同随机源应给出不同的等待。"""
    settings = AgentAliyaInitiativeSettings(min_gap_seconds=100, jitter=0.25)
    start = now()
    deadlines: set[datetime] = set()
    for seed in range(8):
        gate = Initiative(settings, rng=Random(seed))
        gate.record_proactive(start)
        deadline = gate._next_allowed_at  # pyright: ignore[reportPrivateUsage]
        assert deadline is not None
        deadlines.add(deadline)
    assert len(deadlines) > 1


def test_interval_jitter_never_shorter_than_min_gap() -> None:
    """主动间隔只向上抖：通道最小间隔与它同值，向下抖会被判太频繁。"""
    settings = AgentAliyaInitiativeSettings(min_gap_seconds=100, jitter=0.5)
    start = now()
    for seed in range(20):
        gate = Initiative(settings, rng=Random(seed))
        gate.record_proactive(start)
        early = gate.allows(now=start + timedelta(seconds=99), presence=None, link="up")
        latest = gate.allows(now=start + timedelta(seconds=151), presence=None, link="up")
        assert early.reason == "min_gap"
        assert latest.should_speak is True


def test_unanswered_counts_first_message() -> None:
    """「找过几次」要包含第一条，不能永远少一。"""
    gate = Initiative(AgentAliyaInitiativeSettings(min_gap_seconds=0, jitter=0))
    start = now()
    gate.record_proactive(start)
    assert gate.state().unanswered == 1
    gate.record_proactive(start + timedelta(seconds=1))
    assert gate.state().unanswered == 2


def test_expired_cooldown_does_not_block_silence() -> None:
    gate = Initiative(
        AgentAliyaInitiativeSettings(
            reject_cooldown_seconds=0,
            silence_cooldown_seconds=900,
            jitter=0,
        )
    )
    start = now()
    gate.record_rejected(start)
    gate.record_silence(start + timedelta(seconds=1))
    decision = gate.allows(now=start + timedelta(minutes=14), presence=None, link="up")
    assert decision.reason == "cooldown_silence"


def test_jitter_can_be_disabled() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(min_gap_seconds=100, jitter=0))
    start = now()
    gate.record_proactive(start)
    blocked = gate.allows(now=start + timedelta(seconds=99), presence=None, link="up")
    released = gate.allows(now=start + timedelta(seconds=101), presence=None, link="up")
    assert blocked.reason == "min_gap"
    assert released.should_speak is True


def test_user_reply_resets_unanswered_gap() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(min_gap_seconds=100, jitter=0))
    start = now()
    gate.record_proactive(start)
    gate.record_proactive(start + timedelta(seconds=101))
    gate.record_proactive(start + timedelta(seconds=202))
    gate.record_user_reply()
    gate.record_proactive(start + timedelta(seconds=303))
    decision = gate.allows(now=start + timedelta(seconds=404), presence=None, link="up")
    assert decision.should_speak is True


def test_can_ignore_link_and_presence_hints() -> None:
    gate = Initiative(
        AgentAliyaInitiativeSettings(
            respect_link_state=False,
            respect_presence_hint=False,
        )
    )
    current = now()
    allowed = gate.allows(
        now=current,
        presence=ReadablePresence(summary="对方在忙", tone="away"),
        link="down",
    )
    assert allowed.should_speak is True
    decision = gate.long_gap(now=current, last_user_at=current - timedelta(hours=3))
    assert decision.reason == "long_gap"


def test_default_action_can_speak() -> None:
    gate = Initiative(AgentAliyaInitiativeSettings(default_action="speak"))
    decision = gate.long_gap(now=now(), last_user_at=now())
    assert decision.should_speak is True
    assert decision.reason == "default_speak"


def test_preference_gate_matches_open_topic_after_six_hours() -> None:
    gate = PreferenceGate(["有未收尾的话题且间隔超过 6 小时"])
    current = now()
    decision = gate.match(
        TimeSignals(
            now=current,
            last_user_at=current - timedelta(hours=7),
            open_topics=("上次没说完的排障",),
        )
    )
    assert decision.matched is True
    assert decision.reason == "open_topic"


def test_preference_gate_rejects_short_open_topic_gap() -> None:
    gate = PreferenceGate(["有未收尾的话题且间隔超过 6 小时"])
    current = now()
    decision = gate.match(
        TimeSignals(
            now=current,
            last_user_at=current - timedelta(hours=1),
            open_topics=("上次没说完的排障",),
        )
    )
    assert decision.matched is False
    assert decision.reason == "no_prefer_when"


def test_preference_gate_insomnia_uses_world_or_night() -> None:
    gate = PreferenceGate(["失眠且对方超过 2 小时没来"])
    current = now().replace(hour=14, minute=0, second=0, microsecond=0)
    decision = gate.match(
        TimeSignals(
            now=current,
            last_user_at=current - timedelta(hours=3),
            world="她可能失眠",
        )
    )
    assert decision.matched is True
    assert decision.reason == "insomnia"

    no_signal = gate.match(
        TimeSignals(
            now=current,
            last_user_at=current - timedelta(hours=3),
            world="她在工作",
        )
    )
    assert no_signal.matched is False

    night = gate.match(
        TimeSignals(
            now=current.replace(hour=23, minute=30),
            last_user_at=current - timedelta(hours=3),
        )
    )
    assert night.matched is True
    assert night.reason == "insomnia"


def test_preference_gate_repair_requires_recent_context() -> None:
    gate = PreferenceGate(["刚修好某样东西，想被夸"])
    current = now()
    fresh = gate.match(
        TimeSignals(
            now=current,
            world="刚修好引擎",
            world_at=current - timedelta(minutes=10),
        )
    )
    assert fresh.matched is True
    assert fresh.reason == "repair"

    stale = gate.match(
        TimeSignals(
            now=current,
            world="刚修好引擎",
            world_at=current - timedelta(hours=3),
        )
    )
    assert stale.matched is False


def test_preference_gate_late_night_and_lexical_fallback() -> None:
    current = now().replace(hour=23, minute=30, second=0, microsecond=0)
    late = PreferenceGate(["深夜刷信息刷到想说话"])
    assert late.match(TimeSignals(now=current)).matched is True

    lexical = PreferenceGate(["外面下雨了"])
    decision = lexical.match(TimeSignals(now=current.replace(hour=14), world="外面在下雨"))
    assert decision.matched is True
    assert decision.reason == "lexical"


def test_preference_gate_material_uses_latest_open_topic() -> None:
    gate = PreferenceGate(["有未收尾的话题且间隔超过 6 小时"])
    current = now()
    decision = gate.match(
        TimeSignals(
            now=current,
            last_user_at=current - timedelta(hours=7),
            open_topics=("上次没说完的排障", "她答应要讲的旧事"),
        )
    )
    assert decision.matched is True
    assert decision.material == "她答应要讲的旧事"


def test_preference_gate_material_picks_repair_line() -> None:
    gate = PreferenceGate(["刚修好某样东西，想被夸"])
    current = now()
    decision = gate.match(
        TimeSignals(
            now=current,
            world="刚修好引擎\n舱压已经稳定",
            world_at=current - timedelta(minutes=10),
        )
    )
    assert decision.reason == "repair"
    assert decision.material == "刚修好引擎"


def test_preference_gate_lexical_material_is_hit_line() -> None:
    current = now().replace(hour=14, minute=0, second=0, microsecond=0)
    decision = PreferenceGate(["外面下雨了"]).match(
        TimeSignals(now=current, world="外面在下雨\n她没带伞")
    )
    assert decision.reason == "lexical"
    assert "下雨" in decision.material


def test_lexical_rejects_fragment_matches() -> None:
    """只共享一个二元组不算命中：避免「面下」这种碎片把无关上下文认成理由。"""
    current = now().replace(hour=14, minute=0, second=0, microsecond=0)
    decision = PreferenceGate(["外面下雨了"]).match(
        TimeSignals(now=current, world="面下垫着报纸")
    )
    assert decision.matched is False


def test_lexical_requires_half_coverage() -> None:
    current = now().replace(hour=14, minute=0, second=0, microsecond=0)
    decision = PreferenceGate(["今天好累"]).match(
        TimeSignals(now=current, world="今天天气不错")
    )
    assert decision.matched is False


def test_material_strips_world_hint_decoration() -> None:
    """世界推理的前缀与置信度不该出现在给她的「具体由头」里。"""
    gate = PreferenceGate(["刚修好某样东西，想被夸"])
    current = now()
    decision = gate.match(
        TimeSignals(
            now=current,
            world="可能（只是猜测）：刚修好引擎（70%）",
            world_at=current - timedelta(minutes=5),
        )
    )
    assert decision.material == "刚修好引擎"


def test_material_strips_every_confidence_tag() -> None:
    """多假设挤在一行时，中间的置信度也不能漏给模型。"""
    gate = PreferenceGate(["刚修好某样东西，想被夸"])
    current = now()
    decision = gate.match(
        TimeSignals(
            now=current,
            world="可能（只是猜测）：刚修好引擎（70%）；舱压已经稳定（60%）",
            world_at=current - timedelta(minutes=5),
        )
    )
    assert "70%" not in decision.material
    assert "60%" not in decision.material


def test_preference_gate_rotates_away_from_last_condition() -> None:
    """两个动机同时成立时，换一个和上次不同的理由开头。"""
    gate = PreferenceGate(
        ["失眠且间隔超过 2 小时", "有未收尾的话题且间隔超过 6 小时"]
    )
    current = now().replace(hour=23, minute=30)
    signals = TimeSignals(
        now=current,
        last_user_at=current - timedelta(hours=7),
        open_topics=("没说完的排障",),
    )

    first = gate.match(signals)
    assert first.reason == "insomnia"

    second = gate.match(signals, avoid=first.condition)
    assert second.reason == "open_topic"
    assert second.material == "没说完的排障"


def test_preference_gate_reports_no_conditions() -> None:
    decision = PreferenceGate([]).match(TimeSignals(now=now()))
    assert decision.matched is False
    assert decision.reason == "no_conditions"
