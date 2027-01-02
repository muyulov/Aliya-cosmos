from agent.aliya.turn.context import TurnContext


def test_crisis_context_carries_guide() -> None:
    """危机回合的上下文要标状态与优先级，但不替她写台词。"""
    text = TurnContext(user_text="我不想活了", crisis=True).context_text()
    assert "危险信号" in text
    assert "先回应这个人本身" in text
    # 不出现具体话术脚本
    assert "问她" not in text


def test_normal_context_has_no_crisis_guide() -> None:
    """普通回合不出现危机指引，避免模型平白收紧语气。"""
    text = TurnContext(user_text="在吗").context_text()
    assert "危险信号" not in text
