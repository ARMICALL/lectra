"""Integration tests for Lectra Study Hub FastAPI REST endpoints and security headers."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from lectra.config import Settings
from lectra.db.repository import Repository, compute_l2_cache_key
from lectra.llm.providers import MockLLMProvider
from lectra.llm.router import LLMRouter
from lectra.security.rate_limit import UserCooldownLimiter
from lectra.webapp.app import create_app

BOT_TOKEN = "777888:MINIAPP_TEST_SECRET"


def _auth_header(user_id: int, first_name: str = "سارا") -> dict[str, str]:
    params = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": first_name, "username": f"u{user_id}"}),
    }
    data_check = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data": urlencode(params)}


@pytest.mark.asyncio
async def test_webapp_api_auth_isolation_search_artifacts_and_chat(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(101, "alice", "سارا", default_quota=5)
        await repo.upsert_user(202, "bob", "بابک", default_quota=5)
        tid = await repo.save_transcript(
            audio_sha256="sha_mini_1",
            scope_owner_id=101,
            canonical_url_hash=None,
            source_domain="upload",
            title="هوش مصنوعی پیشرفته",
            duration_sec=600.0,
            detected_lang="fa",
            lang_confidence=0.97,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="توضیح کامل درباره الگوریتم جستجوی دودویی و یادگیری عمیق",
            segments_json='[{"id":0,"paragraph_id":0,"start_sec":0.0,"end_sec":10.0,"lang":"fa","text":"توضیح کامل درباره الگوریتم جستجوی دودویی"}]',
            word_count=9,
            processing_ms=100,
        )
        t_row = await repo.get_transcript(tid)
        key = compute_l2_cache_key(t_row["transcript_sha256"], "v1", "key_points", "fa")
        await repo.save_artifact(
            cache_key=key,
            transcript_id=tid,
            task_mode="key_points",
            prompt_version="v1",
            target_lang="fa",
            provider="mock",
            model_id="mock-1",
            content_md="# خلاصه",
            content_json='{"title_fa":"هوش مصنوعی پیشرفته","executive_summary_fa":"خلاصه تست","sections":[]}',
        )
        jid = await repo.create_job(101, 101, "upload", "telegram_upload", None, "ai.mp3")
        await repo.update_job_state(jid, "COMPLETED", transcript_id=tid)

        router = LLMRouter([MockLLMProvider()])
        spy_quiz = AsyncMock(wraps=router.generate_quiz)
        spy_cheat = AsyncMock(wraps=router.generate_cheat_sheet)
        spy_anki = AsyncMock(wraps=router.generate_anki_cards)
        router.generate_quiz = spy_quiz
        router.generate_cheat_sheet = spy_cheat
        router.generate_anki_cards = spy_anki

        qa_clock = [0.0]
        limiter = UserCooldownLimiter(cooldown_sec=5.0, clock=lambda: qa_clock[0])
        cfg = Settings(
            telegram_bot_token=BOT_TOKEN,
            database_path=tmp_path / "lectra.db",
            fonts_dir=Path(__file__).resolve().parents[2] / "assets" / "fonts",
        )
        app = create_app(cfg, repo=repo, llm_router=router, qa_cooldown=limiter)

        with TestClient(app) as client:
            # Public health + static RTL page + bundled font + security headers
            r_health = client.get("/api/health")
            assert r_health.status_code == 200 and r_health.json() == {"status": "ok"}
            assert r_health.headers["x-content-type-options"] == "nosniff"
            assert r_health.headers["referrer-policy"] == "no-referrer"
            assert "frame-ancestors https://web.telegram.org" in r_health.headers["content-security-policy"]
            assert "x-frame-options" not in r_health.headers

            assert 'dir="rtl"' in client.get("/").text
            assert client.get("/fonts/Vazirmatn-Regular.ttf").status_code == 200

            # Unauthenticated API rejected with 401
            assert client.get("/api/me").status_code == 401

            # /api/me
            me = client.get("/api/me", headers=_auth_header(101)).json()
            assert me["first_name"] == "سارا"
            assert me["completed_lectures"] == 1
            assert me["quota"]["limit"] == 5

            # Library listing + FTS5 search
            lib = client.get("/api/lectures", headers=_auth_header(101)).json()
            assert lib["total"] == 1 and lib["items"][0]["job_id"] == jid
            assert lib["items"][0]["has_quiz"] is False

            found = client.get("/api/lectures?q=دودویی", headers=_auth_header(101)).json()
            assert len(found["items"]) == 1 and found["items"][0]["job_id"] == jid
            assert client.get("/api/lectures?q=دودویی", headers=_auth_header(202)).json()["items"] == []

            # Cross-user isolation -> 404 everywhere
            assert client.get(f"/api/lectures/{jid}", headers=_auth_header(202)).status_code == 404
            assert client.post(f"/api/lectures/{jid}/artifacts/quiz", headers=_auth_header(202)).status_code == 404
            assert (
                client.post(
                    f"/api/lectures/{jid}/chat",
                    headers=_auth_header(202),
                    json={"question": "سلام"},
                ).status_code
                == 404
            )

            # Invalid artifact kind -> 422
            assert client.post(f"/api/lectures/{jid}/artifacts/pdf", headers=_auth_header(101)).status_code == 422

            # Artifact generation miss -> cached hit (zero extra LLM calls)
            for kind, spy in (("quiz", spy_quiz), ("cheat_sheet", spy_cheat), ("anki", spy_anki)):
                r1 = client.post(f"/api/lectures/{jid}/artifacts/{kind}", headers=_auth_header(101))
                assert r1.status_code == 200 and r1.json()["cached"] is False
                assert spy.await_count == 1
                r2 = client.post(f"/api/lectures/{jid}/artifacts/{kind}", headers=_auth_header(101))
                assert r2.status_code == 200 and r2.json()["cached"] is True
                assert spy.await_count == 1

            # Lecture detail & library flags reflect cached artifacts
            detail = client.get(f"/api/lectures/{jid}", headers=_auth_header(101)).json()
            assert detail["artifacts"]["quiz"] is not None
            assert detail["artifacts"]["cheat_sheet"] is not None
            assert detail["artifacts"]["anki"] is not None
            lib_after = client.get("/api/lectures", headers=_auth_header(101)).json()
            assert lib_after["items"][0]["has_quiz"] is True
            assert lib_after["items"][0]["has_cheat_sheet"] is True
            assert lib_after["items"][0]["has_anki"] is True

            # Chat endpoint + 429 cooldown
            c1 = client.post(
                f"/api/lectures/{jid}/chat",
                headers=_auth_header(101),
                json={"question": "جستجوی دودویی چیست؟", "history": []},
            )
            assert c1.status_code == 200 and c1.json()["covered_in_lecture"] is True
            qa_clock[0] = 1.0
            c2 = client.post(
                f"/api/lectures/{jid}/chat",
                headers=_auth_header(101),
                json={"question": "سوال سریع دوم"},
            )
            assert c2.status_code == 429
    finally:
        await repo.close()
