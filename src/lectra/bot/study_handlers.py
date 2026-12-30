"""Interactive study handlers: native quiz polls, exam cheat sheet, and lecture Q&A."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from lectra.asr.base import TranscriptResult, TranscriptSegment
from lectra.bot.chat_cleaner import (
    ARTIFACT_ROLES,
    clear_by_role,
    track_message,
)
from lectra.bot.keyboards import (
    append_close_button,
    build_chat_exit_keyboard,
    build_close_keyboard,
    build_flashcard_keyboard,
    build_study_back_keyboard,
    parse_flashcard_callback,
    parse_study_callback,
)
from lectra.bot.menu_keyboards import build_main_menu_keyboard
from lectra.bot.messages_fa import (
    FLASHCARD_KNOWN_TOAST,
    MENU_HOME_TEXT,
    STUDY_CHAT_EXIT_OK,
    STUDY_CHAT_RATE_LIMITED,
    STUDY_LLM_ERROR,
    STUDY_NO_TRANSCRIPT,
    STUDY_PREPARING_ANSWER,
    STUDY_PREPARING_CHEAT,
    STUDY_PREPARING_FLASHCARDS,
    STUDY_PREPARING_QUIZ,
    STUDY_PREPARING_SPOILER,
    STUDY_QUIZ_DONE,
    STUDY_QUIZ_HEADER,
    format_cheat_sheet_html,
    format_lecture_answer_html,
    format_spoiler_review_chunks,
    render_flashcard_done_text,
    render_flashcard_text,
    render_study_chat_intro,
    safe_job_title,
)
from lectra.bot.study_sessions import FlashcardProgressStore, StudySessionStore
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.formatter import split_html_message
from lectra.llm.chunker import estimate_tokens
from lectra.llm.context import build_study_source_transcript
from lectra.llm.router import LLMAllProvidersFailedError, LLMRouter
from lectra.llm.schemas import AnkiDeckOutput, CheatSheetOutput, QuizOutput
from lectra.llm.telemetry import estimate_cost_usd
from lectra.security.rate_limit import UserCooldownLimiter

logger = logging.getLogger(__name__)
router = Router(name="study")
_DEFAULT_FLASHCARD_PROGRESS = FlashcardProgressStore()

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)


def _norm_token_set(text: str) -> set[str]:
    norm = (text or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").lower()
    return set(_WORD_RE.findall(norm))


def build_qa_context(
    t_row: dict,
    kp_json: dict | None,
    question: str,
    *,
    max_tokens: int = 2200,
) -> TranscriptResult:
    """Builds a compact, grounded Q&A context (summary + top keyword-matched excerpts)."""
    full_tr = _row_to_transcript_result(t_row)
    if estimate_tokens(full_tr.text) <= max_tokens:
        return full_tr

    summary_parts: list[str] = []
    if isinstance(kp_json, dict):
        exec_sum = str(kp_json.get("executive_summary_fa") or "").strip()
        if exec_sum:
            summary_parts.append(f"خلاصه جلسه: {exec_sum}")
        for sec in (kp_json.get("sections") or [])[:10]:
            if isinstance(sec, dict):
                h = str(sec.get("heading") or "").strip()
                ts = str(sec.get("timestamp") or "").strip()
                bullets = "؛ ".join(str(b).strip() for b in (sec.get("bullets") or [])[:4] if str(b).strip())
                if h or bullets:
                    prefix = f"[{ts}] " if ts else ""
                    summary_parts.append(f"{prefix}{h}: {bullets}")

    selected_segs: list[TranscriptSegment] = []
    used_tokens = 0
    if summary_parts:
        sum_text = "\n".join(summary_parts)
        sum_tokens = estimate_tokens(sum_text)
        # Keep summary budget capped so matching transcript excerpts always fit too.
        if sum_tokens > max_tokens // 2:
            char_cap = (max_tokens // 2) * 3
            sum_text = sum_text[:char_cap].rstrip()
            sum_tokens = estimate_tokens(sum_text)
        selected_segs.append(
            TranscriptSegment(
                id=0,
                paragraph_id=0,
                start_sec=0.0,
                end_sec=0.0,
                lang=full_tr.detected_lang,
                text=sum_text,
                words=[],
            )
        )
        used_tokens += sum_tokens

    segs = full_tr.segments
    q_tokens = _norm_token_set(question)
    if segs:
        scored: list[tuple[int, int]] = []
        for idx, seg in enumerate(segs):
            if not seg.text.strip():
                continue
            overlap = len(q_tokens & _norm_token_set(seg.text)) if q_tokens else 0
            scored.append((overlap, idx))
        scored.sort(key=lambda pair: (-pair[0], pair[1]))

        chosen_indices: set[int] = set()
        for _score, idx in scored:
            for n_idx in (idx - 1, idx, idx + 1):
                if 0 <= n_idx < len(segs) and n_idx not in chosen_indices:
                    cand_tok = estimate_tokens(segs[n_idx].text) + 6
                    if used_tokens + cand_tok > max_tokens:
                        break
                    chosen_indices.add(n_idx)
                    used_tokens += cand_tok
            if used_tokens >= max_tokens - 40:
                break

        for idx in sorted(chosen_indices):
            selected_segs.append(segs[idx])

    combined_text = "\n\n".join(s.text for s in selected_segs if s.text.strip())
    return TranscriptResult(
        text=combined_text or full_tr.text[: max_tokens * 3],
        segments=selected_segs,
        detected_lang=full_tr.detected_lang,
        lang_confidence=full_tr.lang_confidence,
        duration_sec=full_tr.duration_sec,
        word_count=len(combined_text.split()),
        asr_backend=full_tr.asr_backend,
        asr_model=full_tr.asr_model,
        processing_ms=full_tr.processing_ms,
    )


def is_active_study_question(
    message: Message, study_sessions: StudySessionStore
) -> bool:
    """True only for plain non-command, non-URL text while the user has an active Q&A session."""
    if message.from_user is None or not message.text:
        return False
    text = message.text.strip()
    if not text or text.startswith("/") or _URL_RE.search(text):
        return False
    return study_sessions.get_active(message.from_user.id) is not None


def _row_to_transcript_result(row: dict) -> TranscriptResult:
    raw_segs = json.loads(row.get("segments_json") or "[]")
    segments = [
        TranscriptSegment(
            id=int(s.get("id", idx)),
            paragraph_id=int(s.get("paragraph_id", 0)),
            start_sec=float(s.get("start_sec", 0.0)),
            end_sec=float(s.get("end_sec", 0.0)),
            lang=str(s.get("lang") or row.get("detected_lang") or "fa"),
            text=str(s.get("text") or ""),
            words=[],
        )
        for idx, s in enumerate(raw_segs)
    ]
    return TranscriptResult(
        text=str(row.get("plain_text") or ""),
        segments=segments,
        detected_lang=str(row.get("detected_lang") or "fa"),
        lang_confidence=float(row.get("lang_confidence") or 1.0),
        duration_sec=float(row.get("duration_sec") or 0.0),
        word_count=int(row.get("word_count") or 0),
        asr_backend=str(row.get("asr_backend") or "cached"),
        asr_model=str(row.get("asr_model") or "cached"),
        processing_ms=int(row.get("processing_ms") or 0),
    )


async def _load_owned_transcript(
    repo: Repository, user_id: int, job_id: int
) -> tuple[dict, dict] | None:
    job = await repo.get_job(job_id)
    if job is None or int(job["user_id"]) != user_id:
        return None
    tid = job.get("transcript_id")
    if tid is None:
        return job, {}
    t_row = await repo.get_transcript(int(tid))
    if t_row is None:
        return job, {}
    return job, t_row


async def _safe_answer(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    with contextlib.suppress(TelegramBadRequest):
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=show_alert)


@router.callback_query(lambda c: parse_study_callback(c.data) is not None)
async def handle_study_callback(
    callback: CallbackQuery,
    bot: Bot,
    repo: Repository,
    llm_router: LLMRouter,
    study_sessions: StudySessionStore,
    settings: Settings | None = None,
) -> None:
    route = parse_study_callback(callback.data)
    if route is None or callback.from_user is None:
        await _safe_answer(callback)
        return

    user_id = int(callback.from_user.id)

    if route.action == "chat_exit":
        study_sessions.end_session(user_id)
        await _safe_answer(callback)
        if isinstance(callback.message, Message):
            webapp_url = settings.safe_webapp_url if settings is not None else ""
            await callback.message.answer(
                f"{STUDY_CHAT_EXIT_OK}\n\n{MENU_HOME_TEXT}",
                parse_mode="HTML",
                reply_markup=build_main_menu_keyboard(webapp_url=webapp_url),
                disable_web_page_preview=True,
            )
        return

    job_id = route.job_id
    if job_id is None or not isinstance(callback.message, Message):
        await _safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
        return

    owned = await _load_owned_transcript(repo, user_id, job_id)
    if owned is None:
        await _safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
        return
    job, t_row = owned
    if not t_row:
        await _safe_answer(callback, "متن جلسه موجود نیست.", show_alert=True)
        await callback.message.answer(STUDY_NO_TRANSCRIPT, parse_mode="HTML")
        return

    await _safe_answer(callback)
    transcript_id = int(t_row["id"])
    chat_id = callback.message.chat.id
    if isinstance(getattr(callback.message, "message_id", None), int):
        await track_message(repo, user_id, chat_id, callback.message.message_id, "panel")

    if route.action == "chat":
        title = safe_job_title(t_row.get("title"), job.get("source_label"), job_id, max_len=80)
        study_sessions.start_session(user_id, job_id, transcript_id, title)
        await _edit_panel_or_answer(
            callback.message,
            render_study_chat_intro(title),
            build_chat_exit_keyboard(),
        )
        return

    if route.action == "quiz":
        await _handle_quiz(
            bot, callback.message, chat_id, user_id, job_id, transcript_id, t_row, repo, llm_router
        )
        return

    if route.action == "cheat":
        await _handle_cheat_sheet(
            callback.message, chat_id, user_id, job_id, transcript_id, t_row, repo, llm_router, bot=bot
        )
        return

    if route.action == "spoiler":
        title = safe_job_title(t_row.get("title"), job.get("source_label"), job_id, max_len=80)
        await _handle_spoiler_review(
            callback.message, chat_id, user_id, job_id, transcript_id, title, t_row, repo, llm_router, bot=bot
        )


async def _load_or_generate_flashcards(
    msg: Message,
    transcript_id: int,
    t_row: dict,
    repo: Repository,
    llm_router: LLMRouter,
    preparing_text: str,
) -> AnkiDeckOutput | None:
    cached = await repo.get_study_artifact(transcript_id, "anki")
    deck: AnkiDeckOutput | None = None
    if cached is not None:
        try:
            deck = AnkiDeckOutput.model_validate_json(str(cached["content_json"]))
        except Exception:  # noqa: BLE001 - regenerate cleanly if stale schema
            deck = None
    if deck is not None and deck.cards:
        return deck

    status_msg = await msg.answer(preparing_text, parse_mode="HTML")
    try:
        kp_art = await repo.get_artifact_for_transcript(transcript_id, "key_points")
        ex_art = await repo.get_artifact_for_transcript(transcript_id, "exam_points")
        kp_json = (
            json.loads(str(kp_art["content_json"]))
            if (kp_art and kp_art.get("content_json"))
            else None
        )
        ex_json = (
            json.loads(str(ex_art["content_json"]))
            if (ex_art and ex_art.get("content_json"))
            else None
        )
        tr = build_study_source_transcript(
            t_row, key_points=kp_json, exam_points=ex_json, max_tokens=1800
        )
        deck, meta = await llm_router.generate_anki_cards(tr)
        await repo.save_study_artifact(transcript_id, "anki", deck.model_dump_json())
        await repo.record_llm_usage(
            task_mode="flashcards",
            provider=meta.provider,
            model_id=meta.model_id,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            est_cost_usd=estimate_cost_usd(
                meta.provider, meta.model_id, meta.input_tokens, meta.output_tokens
            ),
            latency_ms=meta.latency_ms,
            transcript_id=transcript_id,
        )
    except LLMAllProvidersFailedError:
        await status_msg.edit_text(STUDY_LLM_ERROR, parse_mode="HTML")
        return None
    except Exception:
        logger.exception("Flashcard generation failed for transcript %s", transcript_id)
        await status_msg.edit_text(STUDY_LLM_ERROR, parse_mode="HTML")
        return None
    with contextlib.suppress(TelegramBadRequest):
        await status_msg.delete()
    return deck


async def _edit_panel_or_answer(msg: Message, text: str, reply_markup) -> None:
    try:
        await msg.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        await msg.answer(text, parse_mode="HTML", reply_markup=reply_markup)


async def _handle_spoiler_review(
    msg: Message,
    chat_id: int,
    user_id: int,
    job_id: int,
    transcript_id: int,
    title: str,
    t_row: dict,
    repo: Repository,
    llm_router: LLMRouter,
    *,
    bot: Bot | None = None,
) -> None:
    pairs: list[tuple[str, str]] = []
    # 1) Prefer already-cached flashcards (zero extra LLM call).
    cached_fc = await repo.get_study_artifact(transcript_id, "anki")
    if cached_fc is not None:
        try:
            deck = AnkiDeckOutput.model_validate_json(str(cached_fc["content_json"]))
            pairs = [(c.front, c.back) for c in deck.cards if c.front.strip() and c.back.strip()]
        except Exception:  # noqa: BLE001
            pairs = []

    # 2) Otherwise reuse cached exam_points high-yield questions (zero extra LLM call).
    if not pairs:
        ex_art = await repo.get_artifact_for_transcript(transcript_id, "exam_points")
        if ex_art and ex_art.get("content_json"):
            try:
                ex_json = json.loads(str(ex_art["content_json"]))
                for q in ex_json.get("high_yield_questions") or []:
                    if not isinstance(q, dict):
                        continue
                    q_txt = str(q.get("question") or "").strip()
                    a_txt = str(q.get("answer_hint") or "").strip()
                    if q_txt and a_txt:
                        pairs.append((q_txt, a_txt))
            except (json.JSONDecodeError, TypeError):
                pairs = []

    # 3) Otherwise generate & cache flashcards once so both Spoiler Review and Deck are instant.
    if not pairs:
        deck = await _load_or_generate_flashcards(
            msg, transcript_id, t_row, repo, llm_router, STUDY_PREPARING_SPOILER
        )
        if deck is None:
            return
        pairs = [(c.front, c.back) for c in deck.cards if c.front.strip() and c.back.strip()]

    mode = await repo.get_clean_chat_mode(user_id)
    if bot is not None and mode == "smart":
        await clear_by_role(bot, repo, user_id, chat_id, ARTIFACT_ROLES)

    chunks = format_spoiler_review_chunks(title, pairs, max_utf16=4000)
    last_kb = append_close_button(build_study_back_keyboard(job_id, page=0))
    close_kb = build_close_keyboard()
    for idx, chunk in enumerate(chunks):
        sent = await msg.answer(
            chunk,
            parse_mode="HTML",
            reply_markup=last_kb if idx == len(chunks) - 1 else close_kb,
        )
        if sent is not None and isinstance(getattr(sent, "message_id", None), int):
            await track_message(
                repo, user_id, chat_id, sent.message_id, "artifact", mode=mode, apply_auto_timer=True
            )


def _next_unknown_index(current: int, total: int, known: set[int]) -> int | None:
    if len(known) >= total:
        return None
    for offset in range(1, total + 1):
        cand = (current + offset) % total
        if cand not in known:
            return cand
    return None


async def _edit_flashcard_message(
    msg: Message,
    text: str,
    reply_markup,
) -> None:
    try:
        await msg.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        await msg.answer(text, parse_mode="HTML", reply_markup=reply_markup)


@router.callback_query(lambda c: parse_flashcard_callback(c.data) is not None)
async def handle_flashcard_callback(
    callback: CallbackQuery,
    repo: Repository,
    llm_router: LLMRouter,
    flashcard_progress: FlashcardProgressStore | None = None,
) -> None:
    route = parse_flashcard_callback(callback.data)
    if route is None or callback.from_user is None or not isinstance(callback.message, Message):
        await _safe_answer(callback)
        return

    user_id = int(callback.from_user.id)
    owned = await _load_owned_transcript(repo, user_id, route.job_id)
    if owned is None:
        await _safe_answer(callback, "دسترسی مجاز نیست.", show_alert=True)
        return
    job, t_row = owned
    if not t_row:
        await _safe_answer(callback, "متن جلسه موجود نیست.", show_alert=True)
        await callback.message.answer(STUDY_NO_TRANSCRIPT, parse_mode="HTML")
        return

    progress = flashcard_progress or _DEFAULT_FLASHCARD_PROGRESS
    transcript_id = int(t_row["id"])
    title = safe_job_title(t_row.get("title"), job.get("source_label"), route.job_id, max_len=70)

    if route.action == "open":
        await _safe_answer(callback)
        deck = await _load_or_generate_flashcards(
            callback.message,
            transcript_id,
            t_row,
            repo,
            llm_router,
            STUDY_PREPARING_FLASHCARDS,
        )
        if deck is None or not deck.cards:
            return
        known = progress.get_known(user_id, route.job_id)
        total = len(deck.cards)
        idx = 0
        text = render_flashcard_text(
            title,
            deck.cards[idx].front,
            deck.cards[idx].back,
            idx,
            total,
            revealed=False,
            known_count=len(known & set(range(total))),
            is_known=idx in known,
        )
        kb = build_flashcard_keyboard(
            route.job_id, idx, total, revealed=False, is_known=idx in known
        )
        await _edit_flashcard_message(callback.message, text, kb)
        if isinstance(getattr(callback.message, "message_id", None), int):
            await track_message(
                repo, user_id, callback.message.chat.id, callback.message.message_id, "panel"
            )
        return

    # Load deck for in-place navigation / reveal / mastery updates
    deck = await _load_or_generate_flashcards(
        callback.message,
        transcript_id,
        t_row,
        repo,
        llm_router,
        STUDY_PREPARING_FLASHCARDS,
    )
    if deck is None or not deck.cards:
        await _safe_answer(callback)
        return
    total = len(deck.cards)

    if route.action == "reset":
        progress.reset(user_id, route.job_id)
        await _safe_answer(callback)
        idx = 0
        text = render_flashcard_text(
            title,
            deck.cards[idx].front,
            deck.cards[idx].back,
            idx,
            total,
            revealed=False,
            known_count=0,
            is_known=False,
        )
        kb = build_flashcard_keyboard(route.job_id, idx, total, revealed=False, is_known=False)
        await _edit_flashcard_message(callback.message, text, kb)
        return

    idx = max(0, min(total - 1, route.index))

    if route.action == "know":
        known = progress.mark_known(user_id, route.job_id, idx) & set(range(total))
        await _safe_answer(callback, FLASHCARD_KNOWN_TOAST)
        next_idx = _next_unknown_index(idx, total, known)
        if next_idx is None:
            text = render_flashcard_done_text(title, total)
            kb = build_flashcard_keyboard(
                route.job_id, idx, total, revealed=False, is_known=True, all_done=True
            )
        else:
            text = render_flashcard_text(
                title,
                deck.cards[next_idx].front,
                deck.cards[next_idx].back,
                next_idx,
                total,
                revealed=False,
                known_count=len(known),
                is_known=False,
            )
            kb = build_flashcard_keyboard(
                route.job_id, next_idx, total, revealed=False, is_known=False
            )
        await _edit_flashcard_message(callback.message, text, kb)
        return

    await _safe_answer(callback)
    known = progress.get_known(user_id, route.job_id) & set(range(total))
    revealed = route.action == "show"
    text = render_flashcard_text(
        title,
        deck.cards[idx].front,
        deck.cards[idx].back,
        idx,
        total,
        revealed=revealed,
        known_count=len(known),
        is_known=idx in known,
    )
    kb = build_flashcard_keyboard(
        route.job_id, idx, total, revealed=revealed, is_known=idx in known
    )
    await _edit_flashcard_message(callback.message, text, kb)


async def _handle_quiz(
    bot: Bot,
    msg: Message,
    chat_id: int,
    user_id: int,
    job_id: int,
    transcript_id: int,
    t_row: dict,
    repo: Repository,
    llm_router: LLMRouter,
) -> None:
    cached = await repo.get_study_artifact(transcript_id, "quiz")
    quiz: QuizOutput | None = None
    if cached is not None:
        try:
            quiz = QuizOutput.model_validate_json(str(cached["content_json"]))
        except Exception:  # noqa: BLE001 - regenerate cleanly if stale schema
            quiz = None

    status_msg: Message | None = None
    if quiz is None:
        status_msg = await msg.answer(STUDY_PREPARING_QUIZ, parse_mode="HTML")
        try:
            kp_art = await repo.get_artifact_for_transcript(transcript_id, "key_points")
            ex_art = await repo.get_artifact_for_transcript(transcript_id, "exam_points")
            kp_json = json.loads(str(kp_art["content_json"])) if (kp_art and kp_art.get("content_json")) else None
            ex_json = json.loads(str(ex_art["content_json"])) if (ex_art and ex_art.get("content_json")) else None
            tr = build_study_source_transcript(
                t_row, key_points=kp_json, exam_points=ex_json, max_tokens=1800
            )
            quiz, meta = await llm_router.generate_quiz(tr)
            await repo.save_study_artifact(transcript_id, "quiz", quiz.model_dump_json())
            await repo.record_llm_usage(
                task_mode="quiz",
                provider=meta.provider,
                model_id=meta.model_id,
                input_tokens=meta.input_tokens,
                output_tokens=meta.output_tokens,
                est_cost_usd=estimate_cost_usd(
                    meta.provider, meta.model_id, meta.input_tokens, meta.output_tokens
                ),
                latency_ms=meta.latency_ms,
                user_id=user_id,
                job_id=job_id,
                transcript_id=transcript_id,
            )
        except LLMAllProvidersFailedError:
            await status_msg.edit_text(STUDY_LLM_ERROR, parse_mode="HTML")
            return
        with contextlib.suppress(TelegramBadRequest):
            await status_msg.delete()

    mode = await repo.get_clean_chat_mode(user_id)
    if mode == "smart":
        await clear_by_role(bot, repo, user_id, chat_id, ARTIFACT_ROLES)

    header_msg = await msg.answer(
        STUDY_QUIZ_HEADER, parse_mode="HTML", reply_markup=build_close_keyboard()
    )
    if header_msg is not None and isinstance(getattr(header_msg, "message_id", None), int):
        await track_message(
            repo, user_id, chat_id, header_msg.message_id, "artifact", mode=mode, apply_auto_timer=True
        )
    for idx, q in enumerate(quiz.questions):
        try:
            poll_msg = await bot.send_poll(
                chat_id=chat_id,
                question=q.question,
                options=q.options,
                type="quiz",
                correct_option_id=q.correct_option_id,
                explanation=q.explanation or None,
                is_anonymous=False,
            )
            if poll_msg is not None and isinstance(getattr(poll_msg, "message_id", None), int):
                await track_message(
                    repo,
                    user_id,
                    chat_id,
                    poll_msg.message_id,
                    "artifact",
                    mode=mode,
                    apply_auto_timer=True,
                )
        except TelegramAPIError as exc:
            logger.warning("send_poll failed for job %s q=%d: %s", job_id, idx, exc)
        if idx + 1 < len(quiz.questions):
            await asyncio.sleep(0.25)

    done_msg = await msg.answer(
        STUDY_QUIZ_DONE,
        parse_mode="HTML",
        reply_markup=build_study_back_keyboard(job_id, page=0),
    )
    if done_msg is not None and isinstance(getattr(done_msg, "message_id", None), int):
        await track_message(repo, user_id, chat_id, done_msg.message_id, "panel")


async def _handle_cheat_sheet(
    msg: Message,
    chat_id: int,
    user_id: int,
    job_id: int,
    transcript_id: int,
    t_row: dict,
    repo: Repository,
    llm_router: LLMRouter,
    *,
    bot: Bot | None = None,
) -> None:
    cached = await repo.get_study_artifact(transcript_id, "cheat_sheet")
    cheat: CheatSheetOutput | None = None
    if cached is not None:
        try:
            cheat = CheatSheetOutput.model_validate_json(str(cached["content_json"]))
        except Exception:  # noqa: BLE001 - regenerate cleanly if stale schema
            cheat = None

    status_msg: Message | None = None
    if cheat is None:
        status_msg = await msg.answer(STUDY_PREPARING_CHEAT, parse_mode="HTML")
        try:
            kp_art = await repo.get_artifact_for_transcript(transcript_id, "key_points")
            ex_art = await repo.get_artifact_for_transcript(transcript_id, "exam_points")
            kp_json = json.loads(str(kp_art["content_json"])) if (kp_art and kp_art.get("content_json")) else None
            ex_json = json.loads(str(ex_art["content_json"])) if (ex_art and ex_art.get("content_json")) else None
            tr = build_study_source_transcript(
                t_row, key_points=kp_json, exam_points=ex_json, max_tokens=1800
            )
            cheat, meta = await llm_router.generate_cheat_sheet(tr)
            await repo.save_study_artifact(transcript_id, "cheat_sheet", cheat.model_dump_json())
            await repo.record_llm_usage(
                task_mode="cheat_sheet",
                provider=meta.provider,
                model_id=meta.model_id,
                input_tokens=meta.input_tokens,
                output_tokens=meta.output_tokens,
                est_cost_usd=estimate_cost_usd(
                    meta.provider, meta.model_id, meta.input_tokens, meta.output_tokens
                ),
                latency_ms=meta.latency_ms,
                user_id=user_id,
                job_id=job_id,
                transcript_id=transcript_id,
            )
        except LLMAllProvidersFailedError:
            await status_msg.edit_text(STUDY_LLM_ERROR, parse_mode="HTML")
            return
        with contextlib.suppress(TelegramBadRequest):
            await status_msg.delete()

    rendered = format_cheat_sheet_html(cheat.model_dump())
    chunks = split_html_message(rendered, max_utf16=4000)
    kb = build_study_back_keyboard(job_id, page=0)
    if len(chunks) == 1:
        await _edit_panel_or_answer(msg, chunks[0], kb)
        if isinstance(getattr(msg, "message_id", None), int):
            await track_message(repo, user_id, chat_id, msg.message_id, "panel")
        return

    mode = await repo.get_clean_chat_mode(user_id)
    if bot is not None and mode == "smart":
        await clear_by_role(bot, repo, user_id, chat_id, ARTIFACT_ROLES)
    close_kb = build_close_keyboard()
    for idx, chunk in enumerate(chunks):
        if idx == 0:
            await _edit_panel_or_answer(msg, chunk, kb)
            continue
        sent = await msg.answer(chunk, parse_mode="HTML", reply_markup=close_kb)
        if sent is not None and isinstance(getattr(sent, "message_id", None), int):
            await track_message(
                repo, user_id, chat_id, sent.message_id, "artifact", mode=mode, apply_auto_timer=True
            )


@router.message(
    lambda m, study_sessions: is_active_study_question(m, study_sessions)
)
async def handle_study_question(
    message: Message,
    repo: Repository,
    llm_router: LLMRouter,
    study_sessions: StudySessionStore,
    qa_cooldown: UserCooldownLimiter,
    settings: Settings | None = None,
) -> None:
    if message.from_user is None or not message.text:
        return
    user_id = int(message.from_user.id)
    session = study_sessions.get_active(user_id)
    if session is None:
        return

    if not (settings is not None and settings.is_admin(user_id)):
        wait = qa_cooldown.check_and_mark(user_id)
        if wait > 0:
            await message.answer(
                STUDY_CHAT_RATE_LIMITED,
                parse_mode="HTML",
                reply_markup=build_chat_exit_keyboard(),
            )
            return

    owned = await _load_owned_transcript(repo, user_id, session.job_id)
    if owned is None or not owned[1]:
        study_sessions.end_session(user_id)
        await message.answer(STUDY_NO_TRANSCRIPT, parse_mode="HTML")
        return

    _job, t_row = owned
    question = message.text.strip()
    status_msg = await message.answer(STUDY_PREPARING_ANSWER, parse_mode="HTML")
    kp_art = await repo.get_artifact_for_transcript(int(t_row["id"]), "key_points")
    kp_json = None
    if kp_art and kp_art.get("content_json"):
        try:
            kp_json = json.loads(str(kp_art["content_json"]))
        except json.JSONDecodeError:
            kp_json = None
    try:
        tr = build_qa_context(t_row, kp_json, question, max_tokens=2200)
        ans, meta = await llm_router.answer_lecture_question(
            tr, question, list(session.turns)
        )
        await repo.record_llm_usage(
            task_mode="qa",
            provider=meta.provider,
            model_id=meta.model_id,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            est_cost_usd=estimate_cost_usd(
                meta.provider, meta.model_id, meta.input_tokens, meta.output_tokens
            ),
            latency_ms=meta.latency_ms,
            user_id=user_id,
            job_id=session.job_id,
            transcript_id=int(t_row["id"]),
        )
    except LLMAllProvidersFailedError:
        await status_msg.edit_text(
            STUDY_LLM_ERROR,
            parse_mode="HTML",
            reply_markup=build_chat_exit_keyboard(),
        )
        return

    study_sessions.add_turn(user_id, question, ans.answer_fa)
    rendered = format_lecture_answer_html(ans.model_dump())
    chunks = split_html_message(rendered, max_utf16=4000)
    with contextlib.suppress(TelegramBadRequest):
        await status_msg.delete()
    chat_id = message.chat.id if hasattr(message, "chat") and message.chat is not None else user_id
    mode = await repo.get_clean_chat_mode(user_id)
    last_kb = append_close_button(build_chat_exit_keyboard())
    close_kb = build_close_keyboard()
    for idx, chunk in enumerate(chunks):
        sent = await message.answer(
            chunk,
            parse_mode="HTML",
            reply_markup=last_kb if idx == len(chunks) - 1 else close_kb,
        )
        if sent is not None and isinstance(getattr(sent, "message_id", None), int):
            await track_message(
                repo, user_id, chat_id, sent.message_id, "qa", mode=mode, apply_auto_timer=True
            )
