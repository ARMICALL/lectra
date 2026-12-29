from lectra.bot.keyboards import (
    build_result_keyboard,
    parse_artifact_callback,
    parse_export_callback,
    parse_study_callback,
)


def test_all_callback_data_under_64_bytes_and_roundtrips():
    kb_en = build_result_keyboard(job_id=9999999, detected_lang="en", has_llm_artifacts=True)
    buttons = [btn for row in kb_en.inline_keyboard for btn in row]
    assert len(buttons) >= 12
    has_translation = False
    study_actions: set[str] = set()
    export_fmts: set[str] = set()
    for btn in buttons:
        raw = btn.callback_data.encode("utf-8")
        assert len(raw) <= 64, f"callback_data too long ({len(raw)}B): {btn.callback_data}"
        parsed = parse_artifact_callback(btn.callback_data)
        if parsed is not None:
            job_id, kind, _fmt = parsed
            assert job_id == 9999999
            if kind == "fa":
                has_translation = True
        elif (s_parsed := parse_study_callback(btn.callback_data)) is not None:
            assert s_parsed.job_id == 9999999
            study_actions.add(s_parsed.action)
        else:
            e_parsed = parse_export_callback(btn.callback_data)
            assert e_parsed is not None, f"Unrecognized callback: {btn.callback_data}"
            assert e_parsed.job_id == 9999999
            export_fmts.add(e_parsed.fmt)
    assert has_translation is True
    assert study_actions == {"quiz", "cheat", "chat"}
    assert export_fmts == {"docx", "anki"}


def test_hides_translation_button_for_persian_lecture():
    kb_fa = build_result_keyboard(job_id=42, detected_lang="fa", has_llm_artifacts=True)
    callbacks = [btn.callback_data for row in kb_fa.inline_keyboard for btn in row]
    assert not any(":fa:" in cb for cb in callbacks)


def test_hides_llm_buttons_when_llm_unavailable():
    kb_raw = build_result_keyboard(job_id=42, detected_lang="fa", has_llm_artifacts=False)
    callbacks = [btn.callback_data for row in kb_raw.inline_keyboard for btn in row]
    assert any(":tr:" in cb for cb in callbacks)
    assert any(":ts:" in cb for cb in callbacks)
    assert not any(":kp:" in cb for cb in callbacks)
    assert not any(":si:" in cb for cb in callbacks)
    assert any(cb == "r:42:llm" for cb in callbacks)
