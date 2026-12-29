from pathlib import Path

import pytest

from lectra.db.repository import Repository, compute_l2_cache_key


@pytest.mark.asyncio
async def test_wal_mode_and_foreign_keys_enabled(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        journal_mode = await repo.fetch_scalar("PRAGMA journal_mode;")
        fk = await repo.fetch_scalar("PRAGMA foreign_keys;")
        assert str(journal_mode).lower() == "wal"
        assert int(fk) == 1
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_quota_reserve_limit_and_refund(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1001, "ali", "Ali", default_quota=3)
        for _ in range(3):
            ok, remaining = await repo.try_reserve_quota(1001)
            assert ok is True
        ok, remaining = await repo.try_reserve_quota(1001)
        assert ok is False
        assert remaining == 0

        await repo.refund_quota(1001)
        ok, remaining = await repo.try_reserve_quota(1001)
        assert ok is True
        assert remaining == 0
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_l1_privacy_scoping_public_vs_private(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "u1", "U1")
        await repo.upsert_user(2, "u2", "U2")

        # Private upload by user 1 must NOT be visible to user 2
        priv_id = await repo.save_transcript(
            audio_sha256="sha_priv",
            scope_owner_id=1,
            canonical_url_hash=None,
            source_domain="upload",
            title="private.mp3",
            duration_sec=120.0,
            detected_lang="fa",
            lang_confidence=0.95,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="متن خصوصی",
            segments_json="[]",
            word_count=2,
            processing_ms=500,
        )
        assert await repo.find_transcript_by_audio("sha_priv", "en-fa.tzf", owner_id=1) is not None
        assert await repo.find_transcript_by_audio("sha_priv", "en-fa.tzf", owner_id=2) is None
        assert priv_id > 0

        # Public canonical URL transcript IS shared globally
        pub_id = await repo.save_transcript(
            audio_sha256="sha_pub",
            scope_owner_id=None,
            canonical_url_hash="url_hash_yt_123",
            source_domain="youtube.com",
            title="CS101",
            duration_sec=600.0,
            detected_lang="en",
            lang_confidence=0.99,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="Hello world",
            segments_json="[]",
            word_count=2,
            processing_ms=1000,
        )
        hit = await repo.find_transcript_by_url_hash("url_hash_yt_123", "en-fa.tzf")
        assert hit is not None and hit["id"] == pub_id
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_l2_artifact_cache_and_crash_recovery(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "u1", "U1")
        tid = await repo.save_transcript(
            audio_sha256="sha_a",
            scope_owner_id=None,
            canonical_url_hash="uh",
            source_domain="aparat.com",
            title="Lesson",
            duration_sec=100.0,
            detected_lang="fa",
            lang_confidence=0.9,
            asr_backend="tinyasr-cli",
            asr_model="en-fa.tzf",
            plain_text="سلام دنیا",
            segments_json="[]",
            word_count=2,
            processing_ms=100,
        )
        t = await repo.get_transcript(tid)
        key = compute_l2_cache_key(t["transcript_sha256"], "v1.0.0", "key_points", "fa")
        assert key == compute_l2_cache_key(t["transcript_sha256"], "v1.0.0", "key_points", "fa")
        assert key != compute_l2_cache_key(t["transcript_sha256"], "v1.0.1", "key_points", "fa")

        await repo.save_artifact(
            cache_key=key,
            transcript_id=tid,
            task_mode="key_points",
            prompt_version="v1.0.0",
            target_lang="fa",
            provider="mock",
            model_id="mock-1",
            content_md="# نکات",
            content_json='{"title_fa": "درس"}',
            input_tokens=10,
            output_tokens=20,
            latency_ms=5,
        )
        art = await repo.find_artifact(key)
        assert art is not None and art["content_md"] == "# نکات"

        # Crash recovery marks stale running jobs as FAILED and returns them
        job_id = await repo.create_job(
            user_id=1,
            chat_id=1,
            source_type="url",
            source_domain="aparat.com",
            canonical_url_hash="uh",
            source_label="aparat.com/v/abc",
            quota_charged=True,
        )
        await repo.update_job_state(job_id, "TRANSCRIBING")
        recovered = await repo.recover_stale_jobs()
        assert len(recovered) == 1 and recovered[0]["id"] == job_id
        job_after = await repo.get_job(job_id)
        assert job_after["state"] == "FAILED"
        assert job_after["error_code"] == "SERVER_RESTARTED"
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_dashboard_stats_history_pagination_and_ownership(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(10, "alice", "Alice", default_quota=4)
        await repo.upsert_user(20, "bob", "Bob", default_quota=4)
        ok, _ = await repo.try_reserve_quota(10)
        assert ok is True

        # 6 completed jobs + 1 active job + 1 failed job for Alice
        alice_job_ids: list[int] = []
        for idx in range(6):
            tid = await repo.save_transcript(
                audio_sha256=f"sha_alice_{idx}",
                scope_owner_id=10,
                canonical_url_hash=None,
                source_domain="upload",
                title=f"Alice Lecture {idx}",
                duration_sec=60.0 * (idx + 1),
                detected_lang="en" if idx % 2 == 0 else "fa",
                lang_confidence=0.95,
                asr_backend="tinyasr-cli",
                asr_model="en-fa.tzf",
                plain_text=f"text {idx}",
                segments_json="[]",
                word_count=10,
                processing_ms=50,
            )
            if idx == 5:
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
                    content_md="# kp",
                    content_json="{}",
                )
            jid = await repo.create_job(10, 10, "upload", "telegram_upload", None, f"a{idx}.mp3")
            await repo.update_job_state(jid, "COMPLETED", transcript_id=tid)
            alice_job_ids.append(jid)

        active_id = await repo.create_job(10, 10, "url", "aparat.com", "act", "aparat.com/v/1")
        await repo.update_job_state(active_id, "TRANSCRIBING")
        fail_id = await repo.create_job(10, 10, "url", "aparat.com", "fl", "aparat.com/v/2")
        await repo.update_job_state(fail_id, "FAILED", error_code="FETCH_FAILED")

        stats = await repo.get_user_dashboard_stats(10)
        assert stats is not None
        assert stats["weekly_quota_limit"] == 4
        assert stats["weekly_used"] == 1
        assert stats["remaining"] == 3
        assert stats["active_jobs"] == 1
        assert stats["completed_jobs"] == 6
        assert stats["failed_jobs"] == 1

        page0, total = await repo.list_user_completed_jobs(10, limit=5, offset=0)
        assert total == 6 and len(page0) == 5
        assert page0[0]["id"] == alice_job_ids[-1]
        assert bool(page0[0]["has_llm"]) is True

        page1, total1 = await repo.list_user_completed_jobs(10, limit=5, offset=5)
        assert total1 == 6 and len(page1) == 1

        # Cross-user ownership enforced in SQL
        assert await repo.get_user_job_detail(20, alice_job_ids[0]) is None
        owned = await repo.get_user_job_detail(10, alice_job_ids[-1])
        assert owned is not None and bool(owned["has_llm"]) is True
    finally:
        await repo.close()
