"""Unit and integration tests for Quiz, Cheat Sheet, and Chat-with-Lecture features."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message
from pydantic import ValidationError

from lectra.bot.keyboards import (
    build_chat_exit_keyboard,
    build_result_keyboard,
    build_study_back_keyboard,
    parse_study_callback,
)
from lectra.bot.menu_keyboards import build_job_detail_keyboard
from lectra.bot.messages_fa import (
    format_cheat_sheet_html,
    format_lecture_answer_html,
    format_spoiler_review_chunks,
)
from lectra.bot.study_handlers import (
    build_qa_context,
    handle_flashcard_callback,
    handle_study_callback,
    handle_study_question,
    is_active_study_question,
)
from lectra.bot.study_sessions import FlashcardProgressStore, StudySessionStore
from lectra.db.repository import Repository, compute_l2_cache_key
from lectra.export.formatter import split_html_message, utf16_len
from lectra.llm.chunker import estimate_tokens
from lectra.llm.providers import MockLLMProvider
from lectra.llm.router import LLMAllProvidersFailedError, LLMRouter
from lectra.llm.schemas import AnkiCard, AnkiDeckOutput, QuizOutput, QuizQuestionOutput
from lectra.security.rate_limit import UserCooldownLimiter


def _all_buttons(markup):
    return [btn for row in markup.inline_keyboard for btn in row]


def _make_callback(user_id: int, data: str, chat_id: int = 999) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    msg = MagicMock(spec=Message)
    msg.message_id = 77
    msg.chat = MagicMock()
    msg.chat.id = chat_id
    msg.edit_text = AsyncMock()
    msg.answer = AsyncMock()
    status_msg = MagicMock(spec=Message)
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()
    msg.answer.return_value = status_msg
    cb.message = msg
    return cb


def _make_message(user_id: int, text: str | None) -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.text = text
    status_msg = MagicMock(spec=Message)
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=status_msg)
    return msg


async def _seed_user_and_job(
    repo: Repository,
    user_id: int,
    *,
    scope_owner_id: int | None,
    audio_sha: str,
    title: str = "Algorithms 101",
    url_hash: str | None = "pub_hash",
) -> tuple[int, int]:
    await repo.upsert_user(user_id, f"u{user_id}", f"User{user_id}")
    tid = await repo.save_transcript(
        audio_sha256=audio_sha,
        scope_owner_id=scope_owner_id,
        canonical_url_hash=url_hash,
        source_domain="youtube.com" if scope_owner_id is None else "upload",
        title=title,
        duration_sec=300.0,
        detected_lang="en",
        lang_confidence=0.98,
        asr_backend="tinyasr-cli",
        asr_model="en-fa.tzf",
        plain_text="Binary search runs in O(log n) time on sorted arrays.",
        segments_json='[{"id":0,"paragraph_id":0,"start_sec":0.0,"end_sec":12.0,"lang":"en","text":"Binary search runs in O(log n) time on sorted arrays."}]',
        word_count=10,
        processing_ms=100,
    )
    jid = await repo.create_job(
        user_id=user_id,
        chat_id=user_id,
        source_type="url" if scope_owner_id is None else "upload",
        source_domain="youtube.com" if scope_owner_id is None else "telegram_upload",
        canonical_url_hash=url_hash,
        source_label=title,
    )
    await repo.update_job_state(jid, "COMPLETED", transcript_id=tid)
    return jid, tid


def test_study_callbacks_under_64_bytes_and_strict_parsing():
    for kb in (
        build_result_keyboard(999999999, "en", True),
        build_job_detail_keyboard(999999999, 12, "en", True),
        build_chat_exit_keyboard(),
        build_study_back_keyboard(999999999, 12),
    ):
        for btn in _all_buttons(kb):
            assert btn.callback_data is not None
            assert len(btn.callback_data.encode("utf-8")) <= 64

    assert parse_study_callback("study:quiz:42").action == "quiz"
    assert parse_study_callback("study:cheat:42").job_id == 42
    assert parse_study_callback("study:chat:42").action == "chat"
    assert parse_study_callback("study:chat_exit").action == "chat_exit"

    for bad in (
        None,
        "",
        "study:",
        "study:quiz:-1",
        "study:quiz:abc",
        "study:unknown:1",
        "study:quiz:1:2",
        "study:" + "a" * 70,
    ):
        assert parse_study_callback(bad) is None


def test_quiz_schema_clamps_telegram_poll_limits_and_rejects_invalid():
    q = QuizQuestionOutput(
        question="س" * 400 + "\nمتن",
        options=["گ" * 150, "گزینه ۲", "گزینه ۳", "گزینه ۴"],
        correct_option_id=2,
        explanation="ت" * 300,
    )
    assert len(q.question) <= 255
    assert "\n" not in q.question
    assert all(len(opt) <= 95 for opt in q.options)
    assert len(q.explanation) <= 190

    with pytest.raises(ValidationError):
        QuizQuestionOutput(question="Valid?", options=["A", "B", "C"], correct_option_id=0)
    with pytest.raises(ValidationError):
        QuizQuestionOutput(
            question="Valid?",
            options=["A", "B", "C", "D"],
            correct_option_id=4,
        )
    with pytest.raises(ValidationError):
        QuizOutput(questions=[])


def test_cheat_sheet_and_answer_html_escaping_and_chunking():
    evil = '<script>alert(1)</script> & "x"'
    cheat_html = format_cheat_sheet_html(
        {
            "title_fa": evil,
            "key_definitions": [evil] * 120,
            "formulas": ["O(n log n) < O(n^2)"],
            "exam_traps": [evil],
            "comparisons": [{"topic": evil, "points": [evil]}],
        }
    )
    assert "<script>" not in cheat_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in cheat_html
    assert "&amp;" in cheat_html

    chunks = split_html_message(cheat_html, max_utf16=4000)
    assert len(chunks) >= 2
    assert all(utf16_len(c) <= 4000 for c in chunks)

    ans_html = format_lecture_answer_html(
        {"answer_fa": evil, "covered_in_lecture": False, "related_timestamps": ["00:01:00"]}
    )
    assert "پوشش داده نشده" in ans_html
    assert "<script>" not in ans_html


@pytest.mark.asyncio
async def test_quiz_and_cheat_cache_hit_and_shared_public_reuse(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        j1, _tid = await _seed_user_and_job(repo, 1, scope_owner_id=None, audio_sha="sha_pub")
        # User 2 also has a job pointing to the same shared public transcript
        j2, _ = await _seed_user_and_job(repo, 2, scope_owner_id=None, audio_sha="sha_pub")

        router = LLMRouter([MockLLMProvider()])
        spy_quiz = AsyncMock(wraps=router.generate_quiz)
        spy_cheat = AsyncMock(wraps=router.generate_cheat_sheet)
        router.generate_quiz = spy_quiz
        router.generate_cheat_sheet = spy_cheat

        bot = MagicMock()
        bot.send_poll = AsyncMock()
        sessions = StudySessionStore()

        # First quiz request -> LLM called once, 5 native quiz polls sent
        cb1 = _make_callback(1, f"study:quiz:{j1}", chat_id=1)
        await handle_study_callback(cb1, bot, repo, router, sessions)
        assert spy_quiz.await_count == 1
        assert bot.send_poll.await_count == 5
        for call in bot.send_poll.await_args_list:
            kw = call.kwargs
            assert kw["type"] == "quiz"
            assert kw["is_anonymous"] is False
            assert len(kw["question"]) <= 255
            assert len(kw["options"]) == 4
            assert all(len(o) <= 95 for o in kw["options"])
            assert 0 <= kw["correct_option_id"] <= 3
        cb1.answer.assert_awaited_once()

        # User 2 hitting same public transcript -> ZERO extra LLM calls!
        cb2 = _make_callback(2, f"study:quiz:{j2}", chat_id=2)
        await handle_study_callback(cb2, bot, repo, router, sessions)
        assert spy_quiz.await_count == 1
        assert bot.send_poll.await_count == 10

        # Cheat sheet cache miss then hit
        cb_cheat1 = _make_callback(1, f"study:cheat:{j1}", chat_id=1)
        await handle_study_callback(cb_cheat1, bot, repo, router, sessions)
        assert spy_cheat.await_count == 1

        cb_cheat2 = _make_callback(2, f"study:cheat:{j2}", chat_id=2)
        await handle_study_callback(cb_cheat2, bot, repo, router, sessions)
        assert spy_cheat.await_count == 1
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_study_chat_session_ttl_memory_passthrough_and_cooldown(tmp_path: Path):
    now = [100.0]
    store = StudySessionStore(ttl_sec=1800.0, max_turns=3, clock=lambda: now[0])
    store.start_session(10, job_id=1, transcript_id=1, title="Test")
    for i in range(4):
        store.add_turn(10, f"q{i}", f"a{i}")
    sess = store.get_active(10)
    assert sess is not None
    assert [t[0] for t in sess.turns] == ["q1", "q2", "q3"]

    # Plain question matches; /commands, URLs, and non-text media MUST pass through
    assert is_active_study_question(_make_message(10, "پیچیدگی زمانی چقدر است؟"), store) is True
    assert is_active_study_question(_make_message(10, "/menu"), store) is False
    assert is_active_study_question(_make_message(10, "https://aparat.com/v/abc"), store) is False
    assert is_active_study_question(_make_message(10, None), store) is False

    # TTL expiration clears session
    now[0] += 1801.0
    assert store.get_active(10) is None
    assert is_active_study_question(_make_message(10, "سلام؟"), store) is False

    # Full Q&A flow with per-user cooldown
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        jid, tid = await _seed_user_and_job(repo, 10, scope_owner_id=10, audio_sha="sha_qa", url_hash=None)
        qa_clock = [0.0]
        qa_cd = UserCooldownLimiter(cooldown_sec=5.0, clock=lambda: qa_clock[0])
        live_store = StudySessionStore(ttl_sec=1800.0, max_turns=3)
        live_store.start_session(10, jid, tid, "Algorithms")
        router = LLMRouter([MockLLMProvider()])
        spy_ans = AsyncMock(wraps=router.answer_lecture_question)
        router.answer_lecture_question = spy_ans

        m1 = _make_message(10, "جستجوی دودویی چطور کار می‌کند؟")
        await handle_study_question(m1, repo, router, live_store, qa_cd)
        assert spy_ans.await_count == 1
        assert len(live_store.get_active(10).turns) == 1

        # Immediate second question triggers cooldown without calling LLM
        qa_clock[0] = 1.0
        m2 = _make_message(10, "سوال دوم سریع")
        await handle_study_question(m2, repo, router, live_store, qa_cd)
        assert spy_ans.await_count == 1
        assert "صبر کنید" in m2.answer.await_args.args[0]

        # After exit callback, filter stops matching
        cb_exit = _make_callback(10, "study:chat_exit", chat_id=10)
        await handle_study_callback(cb_exit, MagicMock(), repo, router, live_store)
        assert live_store.get_active(10) is None
        assert is_active_study_question(_make_message(10, "بعد از خروج"), live_store) is False
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_cross_user_ownership_rejected_on_all_study_callbacks(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        jid, _ = await _seed_user_and_job(repo, 101, scope_owner_id=101, audio_sha="sha_priv", url_hash=None)
        await repo.upsert_user(202, "attacker", "Attacker")

        router = LLMRouter([MockLLMProvider()])
        router.generate_quiz = AsyncMock()
        router.generate_cheat_sheet = AsyncMock()
        bot = MagicMock()
        bot.send_poll = AsyncMock()
        sessions = StudySessionStore()

        for cb_data in (f"study:quiz:{jid}", f"study:cheat:{jid}", f"study:chat:{jid}"):
            cb = _make_callback(202, cb_data, chat_id=202)
            await handle_study_callback(cb, bot, repo, router, sessions)
            cb.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)
            cb.message.answer.assert_not_awaited()

        router.generate_quiz.assert_not_awaited()
        router.generate_cheat_sheet.assert_not_awaited()
        bot.send_poll.assert_not_awaited()
        assert sessions.get_active(202) is None
    finally:
        await repo.close()


def test_build_qa_context_caps_tokens_and_prefers_matching_excerpts():
    import json

    segs = [
        {
            "id": i,
            "paragraph_id": i,
            "start_sec": float(i * 30),
            "end_sec": float((i + 1) * 30),
            "lang": "fa",
            "text": (
                "در این بخش الگوریتم دایکسترا برای کوتاه‌ترین مسیر گراف توضیح داده می‌شود."
                if i == 25
                else f"توضیح عمومی شماره {i} درباره مباحث پایه و مقدماتی کلاس دانشگاهی. " * 4
            ),
        }
        for i in range(40)
    ]
    t_row = {
        "plain_text": " ".join(s["text"] for s in segs),
        "segments_json": json.dumps(segs, ensure_ascii=False),
        "detected_lang": "fa",
        "lang_confidence": 0.95,
        "duration_sec": 1200.0,
        "word_count": 1000,
        "asr_backend": "groq-whisper",
        "asr_model": "whisper-large-v3-turbo",
        "processing_ms": 10,
    }
    kp_json = {"executive_summary_fa": "مرور گراف‌ها و مسیرهای کوتاه.", "sections": []}
    ctx = build_qa_context(t_row, kp_json, "الگوریتم دایکسترا چطور کار می‌کند؟", max_tokens=500)
    assert estimate_tokens(ctx.text) <= 550
    assert "مرور گراف‌ها" in ctx.text
    assert "دایکسترا" in ctx.text


@pytest.mark.asyncio
async def test_study_chat_llm_error_keeps_exit_button_and_exit_returns_home(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        jid, tid = await _seed_user_and_job(
            repo, 77, scope_owner_id=77, audio_sha="sha_err", url_hash=None
        )
        store = StudySessionStore()
        store.start_session(77, jid, tid, "Test")
        router = LLMRouter([])  # No providers -> triggers LLMAllProvidersFailedError
        cd = UserCooldownLimiter(cooldown_sec=0.0)

        msg = _make_message(77, "سوالی درباره جلسه")
        await handle_study_question(msg, repo, router, store, cd)
        status_msg = msg.answer.return_value
        status_msg.edit_text.assert_awaited_once()
        assert status_msg.edit_text.await_args.kwargs["reply_markup"] is not None

        cb_exit = _make_callback(77, "study:chat_exit", chat_id=77)
        await handle_study_callback(cb_exit, MagicMock(), repo, router, store)
        assert store.get_active(77) is None
        sent_kb = cb_exit.message.answer.await_args.kwargs["reply_markup"]
        assert any(
            btn.callback_data == "menu:new"
            for row in sent_kb.inline_keyboard
            for btn in row
        )
    finally:
        await repo.close()


def test_llm_all_providers_error_imported_cleanly():
    assert issubclass(LLMAllProvidersFailedError, RuntimeError)


def test_spoiler_review_html_escaping_and_balanced_chunking():
    evil = '<script>alert(1)</script> & "x"'
    pairs = [(f"سوال {i}: {evil}", f"پاسخ {i}: {evil} " + "توضیح " * 80) for i in range(15)]
    chunks = format_spoiler_review_chunks(evil, pairs, max_utf16=4000)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert utf16_len(chunk) <= 4000
        assert "<script>" not in chunk
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in chunk
        assert chunk.count("<tg-spoiler>") == chunk.count("</tg-spoiler>")
        assert chunk.count("<tg-spoiler>") >= 1


@pytest.mark.asyncio
async def test_spoiler_review_reuses_cached_flashcards_and_exam_points_without_llm(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        j1, tid1 = await _seed_user_and_job(repo, 10, scope_owner_id=10, audio_sha="s1", url_hash=None)
        j2, tid2 = await _seed_user_and_job(repo, 10, scope_owner_id=10, audio_sha="s2", url_hash=None)
        await repo.upsert_user(20, "other", "Other")

        deck = AnkiDeckOutput(
            title_fa="تست",
            cards=[
                AnkiCard(front="سوال ۱ <tag>", back="پاسخ ۱ & توضیح"),
                AnkiCard(front="سوال ۲", back="پاسخ ۲"),
            ],
        )
        await repo.save_study_artifact(tid1, "anki", deck.model_dump_json())

        t2 = await repo.get_transcript(tid2)
        ck = compute_l2_cache_key(t2["transcript_sha256"], "v1", "exam_points", "fa")
        await repo.save_artifact(
            cache_key=ck,
            transcript_id=tid2,
            task_mode="exam_points",
            prompt_version="v1",
            target_lang="fa",
            provider="mock",
            model_id="mock-1",
            content_md="# امتحان",
            content_json='{"title_fa":"Exam","high_yield_questions":[{"question":"پیچیدگی BFS؟","answer_hint":"O(V+E)"}]}',
        )

        router = LLMRouter([MockLLMProvider()])
        spy_fc = AsyncMock(wraps=router.generate_anki_cards)
        router.generate_anki_cards = spy_fc
        sessions = StudySessionStore()

        # 1) Cached flashcards -> zero LLM call + spoiler tags
        cb1 = _make_callback(10, f"study:spoiler:{j1}", chat_id=10)
        await handle_study_callback(cb1, MagicMock(), repo, router, sessions)
        assert spy_fc.await_count == 0
        sent1 = cb1.message.answer.await_args.args[0]
        assert "<tg-spoiler>پاسخ ۱ &amp; توضیح</tg-spoiler>" in sent1
        assert "&lt;tag&gt;" in sent1

        # 2) Cached exam_points fallback -> zero LLM call
        cb2 = _make_callback(10, f"study:spoiler:{j2}", chat_id=10)
        await handle_study_callback(cb2, MagicMock(), repo, router, sessions)
        assert spy_fc.await_count == 0
        sent2 = cb2.message.answer.await_args.args[0]
        assert "<tg-spoiler>O(V+E)</tg-spoiler>" in sent2

        # 3) Cross-user denied
        cb_bad = _make_callback(20, f"study:spoiler:{j1}", chat_id=20)
        await handle_study_callback(cb_bad, MagicMock(), repo, router, sessions)
        cb_bad.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)
        cb_bad.message.answer.assert_not_awaited()
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_in_chat_flashcard_deck_navigation_reveal_and_per_user_progress(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        j1, tid = await _seed_user_and_job(repo, 1, scope_owner_id=None, audio_sha="fc_pub")
        j2, _ = await _seed_user_and_job(repo, 2, scope_owner_id=None, audio_sha="fc_pub")
        await repo.upsert_user(3, "intruder", "Intruder")

        deck = AnkiDeckOutput(
            title_fa="گراف‌ها",
            cards=[
                AnkiCard(front="BFS چیست؟", back="جستجوی سطح‌اول"),
                AnkiCard(front="DFS چیست؟", back="جستجوی عمق‌اول"),
            ],
        )
        await repo.save_study_artifact(tid, "anki", deck.model_dump_json())

        router = LLMRouter([MockLLMProvider()])
        progress = FlashcardProgressStore()

        # Open card 1/2 (front only, edited in place inside the single panel)
        cb_open = _make_callback(1, f"fc:open:{j1}", chat_id=1)
        await handle_flashcard_callback(cb_open, repo, router, progress)
        open_txt = cb_open.message.edit_text.await_args.args[0]
        assert "1 / 2" in open_txt
        assert "BFS چیست؟" in open_txt
        assert "جستجوی سطح‌اول" not in open_txt

        # Reveal answer in place
        cb_show = _make_callback(1, f"fc:show:{j1}:0", chat_id=1)
        cb_show.message.edit_text = AsyncMock()
        await handle_flashcard_callback(cb_show, repo, router, progress)
        show_txt = cb_show.message.edit_text.await_args.args[0]
        assert "جستجوی سطح‌اول" in show_txt

        # Mark card 0 known -> advances to card 1/2 (index 1)
        cb_know0 = _make_callback(1, f"fc:know:{j1}:0", chat_id=1)
        cb_know0.message.edit_text = AsyncMock()
        await handle_flashcard_callback(cb_know0, repo, router, progress)
        assert "2 / 2" in cb_know0.message.edit_text.await_args.args[0]
        assert progress.get_known(1, j1) == {0}
        # User 2 progress is strictly isolated
        assert progress.get_known(2, j2) == set()

        # Out-of-bounds index clamps cleanly
        cb_nav = _make_callback(1, f"fc:nav:{j1}:99", chat_id=1)
        cb_nav.message.edit_text = AsyncMock()
        await handle_flashcard_callback(cb_nav, repo, router, progress)
        assert "DFS چیست؟" in cb_nav.message.edit_text.await_args.args[0]

        # Mark card 1 known -> completion view
        cb_know1 = _make_callback(1, f"fc:know:{j1}:1", chat_id=1)
        cb_know1.message.edit_text = AsyncMock()
        await handle_flashcard_callback(cb_know1, repo, router, progress)
        assert "آفرین" in cb_know1.message.edit_text.await_args.args[0]

        # Reset clears progress back to 1/2
        cb_reset = _make_callback(1, f"fc:reset:{j1}", chat_id=1)
        cb_reset.message.edit_text = AsyncMock()
        await handle_flashcard_callback(cb_reset, repo, router, progress)
        assert progress.get_known(1, j1) == set()
        assert "1 / 2" in cb_reset.message.edit_text.await_args.args[0]

        # Cross-user rejected on fc:* callbacks
        cb_bad = _make_callback(3, f"fc:show:{j1}:0", chat_id=3)
        cb_bad.message.edit_text = AsyncMock()
        await handle_flashcard_callback(cb_bad, repo, router, progress)
        cb_bad.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)
        cb_bad.message.edit_text.assert_not_awaited()
    finally:
        await repo.close()
