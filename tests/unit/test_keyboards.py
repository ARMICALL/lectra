"""Unit tests for cleaned mobile-native lecture result, detail, and flashcard keyboards."""

from __future__ import annotations

from lectra.bot.keyboards import (
    HOME_BUTTON_TEXT,
    build_chat_exit_keyboard,
    build_flashcard_keyboard,
    build_result_keyboard,
    build_study_back_keyboard,
    parse_artifact_callback,
    parse_export_callback,
    parse_flashcard_callback,
    parse_retry_llm_callback,
    parse_study_callback,
)
from lectra.bot.menu_keyboards import (
    build_job_detail_keyboard,
    build_summary_back_keyboard,
    parse_menu_callback,
)


def _assert_full_width_home_bottom(markup) -> None:
    last_row = markup.inline_keyboard[-1]
    assert len(last_row) == 1
    assert last_row[0].text == HOME_BUTTON_TEXT
    assert last_row[0].callback_data == "menu:home"
    # Ensure no duplicate Home buttons anywhere else in the keyboard
    home_hits = sum(
        1 for row in markup.inline_keyboard for btn in row if btn.callback_data == "menu:home"
    )
    assert home_hits == 1


def _assert_every_cb_routable(markup, expected_job_id: int) -> list[str]:
    callbacks: list[str] = []
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.web_app is not None:
                continue
            assert btn.callback_data is not None
            raw = btn.callback_data.encode("utf-8")
            assert len(raw) <= 64, f"callback_data too long ({len(raw)}B): {btn.callback_data}"
            cb = btn.callback_data
            callbacks.append(cb)
            if (a := parse_artifact_callback(cb)) is not None:
                assert a[0] == expected_job_id
            elif (e := parse_export_callback(cb)) is not None:
                assert e.job_id == expected_job_id
            elif (s := parse_study_callback(cb)) is not None:
                assert s.job_id in (expected_job_id, None)
            elif (fc := parse_flashcard_callback(cb)) is not None:
                assert fc.job_id == expected_job_id
            elif (r := parse_retry_llm_callback(cb)) is not None:
                assert r == expected_job_id
            elif (m := parse_menu_callback(cb)) is not None:
                assert m.action in {"home", "history", "sum", "job"}
            else:
                raise AssertionError(f"Unroutable callback_data: {cb}")
    return callbacks


def _assert_no_legacy_exports(cbs: list[str], texts: list[str]) -> None:
    forbidden_cb = (":md", ":srt", ":ts:", "anki", "apkg", "csv")
    forbidden_text = ("MD", "SRT", "زیرنویس", "Anki", "آنکی", "apkg", "CSV")
    for tok in forbidden_cb:
        assert not any(tok in cb.lower() for cb in cbs), f"Forbidden callback token: {tok}"
    for tok in forbidden_text:
        assert not any(tok.lower() in t.lower() for t in texts), f"Forbidden label token: {tok}"


def test_result_keyboard_has_mobile_native_study_and_no_anki_srt_md():
    kb_en = build_result_keyboard(
        job_id=9999999,
        detected_lang="en",
        has_llm_artifacts=True,
        webapp_url="https://study.example.com",
    )
    cbs = _assert_every_cb_routable(kb_en, 9999999)
    texts = [btn.text for row in kb_en.inline_keyboard for btn in row]

    assert kb_en.inline_keyboard[0][0].web_app.url == "https://study.example.com?job=9999999"
    assert any("جزوه PDF" in t for t in texts)
    assert "a:9999999:kp:pdf" in cbs
    assert "a:9999999:fa:pdf" in cbs
    assert "a:9999999:ex:pdf" in cbs
    assert "a:9999999:si:pdf" in cbs
    assert "export:docx:9999999" in cbs
    assert "fc:open:9999999" in cbs
    assert "study:spoiler:9999999" in cbs
    assert "study:quiz:9999999" in cbs
    assert "study:cheat:9999999" in cbs
    assert "study:chat:9999999" in cbs

    _assert_no_legacy_exports(cbs, texts)
    assert parse_artifact_callback("a:42:ts:srt") is None
    assert parse_artifact_callback("a:42:ts:txt") is None
    assert parse_export_callback("export:anki:42") is None


def test_hides_translation_button_for_persian_lecture():
    kb_fa = build_result_keyboard(job_id=42, detected_lang="fa", has_llm_artifacts=True)
    cbs = _assert_every_cb_routable(kb_fa, 42)
    assert not any(":fa:" in cb for cb in cbs)
    assert "a:42:kp:pdf" in cbs
    assert "fc:open:42" in cbs
    assert "study:spoiler:42" in cbs


def test_llm_unavailable_keyboard_still_offers_native_study_and_retry():
    kb_raw = build_result_keyboard(job_id=42, detected_lang="fa", has_llm_artifacts=False)
    cbs = _assert_every_cb_routable(kb_raw, 42)
    texts = [btn.text for row in kb_raw.inline_keyboard for btn in row]
    assert "a:42:tr:pdf" in cbs
    assert "export:docx:42" in cbs
    assert "fc:open:42" in cbs
    assert "study:spoiler:42" in cbs
    assert "study:chat:42" in cbs
    assert "a:42:tr:txt" in cbs
    assert "r:42:llm" in cbs
    assert not any(":kp:" in cb for cb in cbs)
    assert not any(":si:" in cb for cb in cbs)
    _assert_no_legacy_exports(cbs, texts)


def test_job_detail_and_flashcard_keyboards_are_clean_and_routable():
    kb_det = build_job_detail_keyboard(
        job_id=77,
        page=1,
        detected_lang="en",
        has_llm=True,
        webapp_url="https://study.example.com",
    )
    cbs = _assert_every_cb_routable(kb_det, 77)
    texts = [btn.text for row in kb_det.inline_keyboard for btn in row]
    assert "a:77:kp:pdf" in cbs
    assert "export:docx:77" in cbs
    assert "fc:open:77" in cbs
    assert "study:spoiler:77" in cbs
    assert "study:chat:77" in cbs
    _assert_no_legacy_exports(cbs, texts)
    assert "بازگشت / پایان پرسش" in build_chat_exit_keyboard().inline_keyboard[0][0].text

    kb_front = build_flashcard_keyboard(77, index=1, total=4, revealed=False, is_known=False)
    cbs_front = _assert_every_cb_routable(kb_front, 77)
    assert "fc:show:77:1" in cbs_front
    assert "fc:know:77:1" in cbs_front
    assert "fc:nav:77:0" in cbs_front
    assert "fc:nav:77:2" in cbs_front

    kb_back = build_flashcard_keyboard(77, index=0, total=4, revealed=True, is_known=True)
    cbs_back = _assert_every_cb_routable(kb_back, 77)
    assert "fc:hide:77:0" in cbs_back
    assert "fc:nav:77:0" not in cbs_back

    kb_done = build_flashcard_keyboard(77, index=3, total=4, revealed=False, is_known=True, all_done=True)
    cbs_done = _assert_every_cb_routable(kb_done, 77)
    assert "fc:reset:77" in cbs_done
    assert "study:spoiler:77" in cbs_done


def test_all_lecture_and_tab_keyboards_have_full_width_home_bottom_row():
    for kb in (
        build_result_keyboard(42, "en", True),
        build_result_keyboard(42, "fa", False),
        build_job_detail_keyboard(42, page=1, detected_lang="en", has_llm=True),
        build_summary_back_keyboard(42, page=1, detected_lang="en", has_llm=True),
        build_flashcard_keyboard(42, index=0, total=3, revealed=False, is_known=False),
        build_flashcard_keyboard(42, index=2, total=3, revealed=True, is_known=True, all_done=True),
        build_study_back_keyboard(42, page=0),
        build_chat_exit_keyboard(),
    ):
        _assert_full_width_home_bottom(kb)
