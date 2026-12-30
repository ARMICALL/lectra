"""Unit tests for cleaned student-facing lecture result & detail keyboards."""

from __future__ import annotations

from lectra.bot.keyboards import (
    build_chat_exit_keyboard,
    build_result_keyboard,
    parse_artifact_callback,
    parse_export_callback,
    parse_retry_llm_callback,
    parse_study_callback,
)
from lectra.bot.menu_keyboards import build_job_detail_keyboard, parse_menu_callback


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
            elif (r := parse_retry_llm_callback(cb)) is not None:
                assert r == expected_job_id
            elif (m := parse_menu_callback(cb)) is not None:
                assert m.action in {"home", "history", "sum", "job"}
            else:
                raise AssertionError(f"Unroutable callback_data: {cb}")
    return callbacks


def test_result_keyboard_has_pdf_no_raw_md_and_webapp_deeplink():
    kb_en = build_result_keyboard(
        job_id=9999999,
        detected_lang="en",
        has_llm_artifacts=True,
        webapp_url="https://study.example.com",
    )
    cbs = _assert_every_cb_routable(kb_en, 9999999)
    texts = [btn.text for row in kb_en.inline_keyboard for btn in row]

    # Prominent PDF button + Mini App deep-link
    assert kb_en.inline_keyboard[0][0].web_app.url == "https://study.example.com?job=9999999"
    assert any("جزوه PDF" in t for t in texts)
    assert "a:9999999:kp:pdf" in cbs
    assert "a:9999999:fa:pdf" in cbs
    assert "a:9999999:ex:pdf" in cbs
    assert "a:9999999:si:pdf" in cbs
    assert "export:docx:9999999" in cbs
    assert "export:anki:9999999" in cbs
    assert "study:quiz:9999999" in cbs
    assert "study:cheat:9999999" in cbs
    assert "study:chat:9999999" in cbs

    # No raw Markdown or duplicate low-value buttons
    assert not any(":md" in cb for cb in cbs)
    assert "a:9999999:ts:txt" not in cbs
    assert not any("MD" in t for t in texts)


def test_hides_translation_button_for_persian_lecture():
    kb_fa = build_result_keyboard(job_id=42, detected_lang="fa", has_llm_artifacts=True)
    cbs = _assert_every_cb_routable(kb_fa, 42)
    assert not any(":fa:" in cb for cb in cbs)
    assert "a:42:kp:pdf" in cbs


def test_llm_unavailable_keyboard_still_offers_pdf_word_qa_and_retry():
    kb_raw = build_result_keyboard(job_id=42, detected_lang="fa", has_llm_artifacts=False)
    cbs = _assert_every_cb_routable(kb_raw, 42)
    assert "a:42:tr:pdf" in cbs
    assert "export:docx:42" in cbs
    assert "export:anki:42" in cbs
    assert "study:chat:42" in cbs
    assert "a:42:tr:txt" in cbs
    assert "a:42:ts:srt" in cbs
    assert "r:42:llm" in cbs
    assert not any(":kp:" in cb for cb in cbs)
    assert not any(":si:" in cb for cb in cbs)


def test_job_detail_keyboard_matches_clean_layout_and_is_routable():
    kb_det = build_job_detail_keyboard(
        job_id=77,
        page=1,
        detected_lang="en",
        has_llm=True,
        webapp_url="https://study.example.com",
    )
    cbs = _assert_every_cb_routable(kb_det, 77)
    assert "a:77:kp:pdf" in cbs
    assert "export:docx:77" in cbs
    assert "study:chat:77" in cbs
    assert not any(":md" in cb for cb in cbs)
    assert "بازگشت / پایان پرسش" in build_chat_exit_keyboard().inline_keyboard[0][0].text
