"""FastAPI backend for Lectra Study Hub Telegram Mini App."""

from __future__ import annotations

import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.llm.context import build_study_source_transcript
from lectra.llm.router import LLMAllProvidersFailedError, LLMRouter, build_providers_from_settings
from lectra.security.rate_limit import UserCooldownLimiter, format_quota_reset_fa
from lectra.webapp.auth import InitDataAuthError, TelegramWebAppUser, verify_telegram_init_data
from lectra.webapp.helpers import (
    ChatRequest,
    clean_snippet,
    format_short_date,
    safe_json_loads,
)

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).with_name("static")
PAGE_SIZE = 10
ArtifactKind = Literal["quiz", "cheat_sheet", "anki"]

CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors https://web.telegram.org https://*.telegram.org"
)


def _require_tg_user(request: Request) -> TelegramWebAppUser:
    active_cfg: Settings = request.app.state.settings
    init_data = request.headers.get("X-Telegram-Init-Data")
    try:
        return verify_telegram_init_data(
            init_data,
            active_cfg.telegram_bot_token,
            max_age_sec=active_cfg.webapp_init_data_max_age_sec,
        )
    except InitDataAuthError as exc:
        raise HTTPException(status_code=401, detail="Unauthorized") from exc


TgUserDep = Annotated[TelegramWebAppUser, Depends(_require_tg_user)]


def create_app(
    settings: Settings | None = None,
    *,
    repo: Repository | None = None,
    llm_router: LLMRouter | None = None,
    qa_cooldown: UserCooldownLimiter | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    owns_repo = repo is None

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        active_repo = repo or Repository(cfg.database_path)
        if owns_repo:
            await active_repo.init()
        application.state.settings = cfg
        application.state.repo = active_repo
        application.state.llm_router = llm_router or LLMRouter(
            build_providers_from_settings(cfg),
            chunk_target_tokens=cfg.llm_chunk_target_tokens,
            fallback_chunk_target_tokens=cfg.llm_fallback_chunk_target_tokens,
            chunk_overlap_tokens=cfg.llm_chunk_overlap_tokens,
            max_concurrency=cfg.llm_max_concurrency,
            cooldown_sec=cfg.llm_rate_limit_cooldown_sec,
            groq_pacing_sec=cfg.llm_groq_pacing_sec,
        )
        application.state.qa_cooldown = qa_cooldown or UserCooldownLimiter(cooldown_sec=5.0)
        try:
            yield
        finally:
            if owns_repo:
                await active_repo.close()

    application = FastAPI(title="Lectra Study Hub", docs_url=None, redoc_url=None, lifespan=lifespan)

    @application.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = CSP_POLICY
        return resp

    if STATIC_DIR.is_dir():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    if cfg.fonts_dir.is_dir():
        application.mount("/fonts", StaticFiles(directory=str(cfg.fonts_dir)), name="fonts")

    async def load_owned_completed_job(
        active_repo: Repository, user_id: int, job_id: int
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        detail = await active_repo.get_user_job_detail(user_id, job_id)
        if detail is None or int(detail["user_id"]) != user_id or detail.get("state") != "COMPLETED":
            raise HTTPException(status_code=404, detail="Lecture not found")
        tid = detail.get("transcript_id")
        if tid is None:
            raise HTTPException(status_code=404, detail="Transcript not found")
        t_row = await active_repo.get_transcript(int(tid))
        if t_row is None:
            raise HTTPException(status_code=404, detail="Transcript not found")
        return detail, t_row

    @application.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    @application.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/me")
    async def get_me(
        request: Request,
        tg_user: TgUserDep,
    ) -> dict[str, Any]:
        active_repo: Repository = request.app.state.repo
        await active_repo.upsert_user(
            telegram_id=tg_user.id,
            username=tg_user.username,
            first_name=tg_user.first_name,
            default_quota=request.app.state.settings.weekly_quota_default,
        )
        stats = await active_repo.get_user_dashboard_stats(tg_user.id)
        assert stats is not None
        return {
            "first_name": tg_user.first_name,
            "quota": {
                "used": int(stats["weekly_used"]),
                "limit": int(stats["weekly_quota_limit"]),
                "remaining": int(stats["remaining"]),
                "reset_label": format_quota_reset_fa(),
            },
            "active_jobs": int(stats["active_jobs"]),
            "completed_lectures": int(stats["completed_jobs"]),
        }

    @application.get("/api/lectures")
    async def list_lectures(
        request: Request,
        tg_user: TgUserDep,
        q: str = Query(default="", max_length=120),
        page: int = Query(default=1, ge=1, le=1000),
    ) -> dict[str, Any]:
        active_repo: Repository = request.app.state.repo
        query_text = q.strip()
        if query_text:
            rows = await active_repo.search_user_lectures(tg_user.id, query_text, limit=20)
            items = [
                {
                    "job_id": int(r["job_id"]),
                    "title": str(r.get("title") or r.get("source_label") or f"جلسه #{r['job_id']}"),
                    "date": format_short_date(r.get("finished_at") or r.get("created_at")),
                    "duration_sec": float(r.get("duration_sec") or 0.0),
                    "detected_lang": str(r.get("detected_lang") or "fa"),
                    "snippet": clean_snippet(r.get("snippet_text")),
                    "has_quiz": bool(r.get("has_quiz")),
                    "has_cheat_sheet": bool(r.get("has_cheat_sheet")),
                    "has_anki": bool(r.get("has_anki")),
                }
                for r in rows
            ]
            return {"items": items, "page": 1, "total_pages": 1, "total": len(items), "query": query_text}

        offset = (page - 1) * PAGE_SIZE
        rows, total = await active_repo.list_user_completed_jobs(
            tg_user.id, limit=PAGE_SIZE, offset=offset
        )
        total_pages = max(1, math.ceil(total / PAGE_SIZE)) if total > 0 else 1
        items = [
            {
                "job_id": int(r["id"]),
                "title": str(r.get("title") or r.get("source_label") or f"جلسه #{r['id']}"),
                "date": format_short_date(r.get("finished_at") or r.get("created_at")),
                "duration_sec": float(r.get("duration_sec") or 0.0),
                "detected_lang": str(r.get("detected_lang") or "fa"),
                "snippet": "",
                "has_llm": bool(r.get("has_llm")),
                "has_quiz": bool(r.get("has_quiz")),
                "has_cheat_sheet": bool(r.get("has_cheat_sheet")),
                "has_anki": bool(r.get("has_anki")),
            }
            for r in rows
        ]
        return {
            "items": items,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "query": "",
        }

    @application.get("/api/lectures/{job_id}")
    async def get_lecture(
        job_id: int,
        request: Request,
        tg_user: TgUserDep,
    ) -> dict[str, Any]:
        active_repo: Repository = request.app.state.repo
        detail, t_row = await load_owned_completed_job(active_repo, tg_user.id, job_id)
        tid = int(t_row["id"])
        kp_art = await active_repo.get_artifact_for_transcript(tid, "key_points")
        kp_json = safe_json_loads(kp_art["content_json"]) if kp_art else None
        study_map = await active_repo.get_study_artifacts_map(tid)
        return {
            "job_id": job_id,
            "title": str((kp_json or {}).get("title_fa") or t_row.get("title") or detail.get("source_label") or f"جلسه #{job_id}"),
            "date": format_short_date(detail.get("finished_at") or detail.get("created_at")),
            "duration_sec": float(t_row.get("duration_sec") or 0.0),
            "detected_lang": str(t_row.get("detected_lang") or "fa"),
            "word_count": int(t_row.get("word_count") or 0),
            "executive_summary_fa": str((kp_json or {}).get("executive_summary_fa") or ""),
            "sections": (kp_json or {}).get("sections") or [],
            "technical_terms": (kp_json or {}).get("technical_terms") or [],
            "plain_text": str(t_row.get("plain_text") or "") if not kp_json else "",
            "artifacts": {
                "quiz": safe_json_loads(study_map.get("quiz")),
                "cheat_sheet": safe_json_loads(study_map.get("cheat_sheet")),
                "anki": safe_json_loads(study_map.get("anki")),
            },
        }

    @application.post("/api/lectures/{job_id}/artifacts/{kind}")
    async def generate_or_get_artifact(
        job_id: int,
        kind: ArtifactKind,
        request: Request,
        tg_user: TgUserDep,
    ) -> dict[str, Any]:
        active_repo: Repository = request.app.state.repo
        router: LLMRouter = request.app.state.llm_router
        _detail, t_row = await load_owned_completed_job(active_repo, tg_user.id, job_id)
        tid = int(t_row["id"])

        cached = await active_repo.get_study_artifact(tid, kind)
        if cached is not None:
            parsed = safe_json_loads(cached.get("content_json"))
            if parsed is not None:
                return {"kind": kind, "cached": True, "data": parsed}

        kp_art = await active_repo.get_artifact_for_transcript(tid, "key_points")
        ex_art = await active_repo.get_artifact_for_transcript(tid, "exam_points")
        tr = build_study_source_transcript(
            t_row,
            key_points=safe_json_loads(kp_art.get("content_json")) if kp_art else None,
            exam_points=safe_json_loads(ex_art.get("content_json")) if ex_art else None,
            max_tokens=1800,
        )
        try:
            if kind == "quiz":
                out, _meta = await router.generate_quiz(tr)
            elif kind == "cheat_sheet":
                out, _meta = await router.generate_cheat_sheet(tr)
            else:
                out, _meta = await router.generate_anki_cards(tr)
        except LLMAllProvidersFailedError as exc:
            logger.warning("Mini App artifact generation failed for kind=%s", kind)
            raise HTTPException(
                status_code=503,
                detail="سرویس هوش مصنوعی موقتاً در دسترس نیست. لطفاً کمی بعد تلاش کنید.",
            ) from exc

        await active_repo.save_study_artifact(tid, kind, out.model_dump_json())
        return {"kind": kind, "cached": False, "data": out.model_dump()}

    @application.post("/api/lectures/{job_id}/chat")
    async def chat_with_lecture(
        job_id: int,
        body: ChatRequest,
        request: Request,
        tg_user: TgUserDep,
    ) -> dict[str, Any]:
        active_repo: Repository = request.app.state.repo
        router: LLMRouter = request.app.state.llm_router
        limiter: UserCooldownLimiter = request.app.state.qa_cooldown

        _detail, t_row = await load_owned_completed_job(active_repo, tg_user.id, job_id)
        wait = limiter.check_and_mark(tg_user.id)
        if wait > 0:
            raise HTTPException(
                status_code=429,
                detail="لطفاً چند ثانیه صبر کنید و دوباره سوال بپرسید.",
            )

        history = [(t.question, t.answer) for t in body.history[-3:]]
        tid = int(t_row["id"])
        kp_art = await active_repo.get_artifact_for_transcript(tid, "key_points")
        ex_art = await active_repo.get_artifact_for_transcript(tid, "exam_points")
        tr = build_study_source_transcript(
            t_row,
            key_points=safe_json_loads(kp_art.get("content_json")) if kp_art else None,
            exam_points=safe_json_loads(ex_art.get("content_json")) if ex_art else None,
            max_tokens=1800,
        )
        try:
            ans, _meta = await router.answer_lecture_question(tr, body.question.strip(), history)
        except LLMAllProvidersFailedError as exc:
            raise HTTPException(
                status_code=503,
                detail="سرویس هوش مصنوعی موقتاً در دسترس نیست.",
            ) from exc
        return ans.model_dump()

    return application


app = create_app()
