from datetime import date

from src.storage.assistant_cache import build_assistant_cache_key


def test_cache_key_tracks_question_scope_date_and_model_contract() -> None:
    parts = {
        "scope": "local",
        "local_date": date(2026, 12, 2),
        "timezone": "Asia/Yekaterinburg",
        "model": "GigaChat-2",
        "prompt_version": "1",
        "tool_schema_version": "1",
    }

    def key(question: str, **changes: object) -> str:
        return build_assistant_cache_key(question, **{**parts, **changes})

    baseline = key("Итог по партии №2?")
    assert baseline == key("  Итог по партии №2?  ")
    assert key("й") == key("и\u0306")
    assert baseline != key("итог по партии №2?")
    assert baseline != key("Итог по партии №3?")
    assert baseline != key("Итог по партии №2")
    for field, value in (
        ("scope", "default-client"),
        ("local_date", date(2026, 12, 3)),
        ("timezone", "UTC"),
        ("model", "Other"),
        ("prompt_version", "2"),
        ("tool_schema_version", "2"),
    ):
        assert baseline != key("Итог по партии №2?", **{field: value})
