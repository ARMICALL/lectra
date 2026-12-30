"""Unit tests for LLM token/cost telemetry, end-of-job log format, and /usage access control."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from lectra.bot.menu_handlers import cmd_usage
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.llm.telemetry import (
    estimate_cost_usd,
    format_job_usage_log,
    parse_pricing_overrides,
)


def _make_msg(user_id: int) -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.chat = MagicMock()
    msg.chat.id = user_id
    msg.answer = AsyncMock()
    return msg


def test_pricing_estimation_and_overrides():
    # Free tier defaults to $0
    assert estimate_cost_usd("freemodel", "deepseek-v4.1-flash-1017", 10000, 2000) == 0.0
    assert estimate_cost_usd("gemini", "gemini-2.5-flash", 10000, 2000) == 0.0
    assert estimate_cost_usd("groq", "openai/gpt-oss-120b", 10000, 2000) == 0.0

    # Paid safety net estimate
    avalai_cost = estimate_cost_usd("avalai", "gpt-6-luna", 1_000_000, 1_000_000)
    assert avalai_cost == pytest.approx(0.375)

    # Valid override & graceful invalid JSON handling
    overrides = parse_pricing_overrides('{"avalai:gpt-6-luna": [0.10, 0.40], "bad": "nope"}')
    assert estimate_cost_usd("avalai", "gpt-6-luna", 1_000_000, 1_000_000, overrides) == pytest.approx(0.50)
    assert parse_pricing_overrides("{broken json") == {}

    line = format_job_usage_log(42, "avalai", "gpt-6-luna", 1200, 300, 0.00018)
    assert line == "job=42 provider=avalai model=gpt-6-luna in_tok=1200 out_tok=300 est_cost_usd=0.000180"


@pytest.mark.asyncio
async def test_usage_persistence_aggregation_and_command_access(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        await repo.upsert_user(1, "admin", "Admin")
        await repo.upsert_user(2, "student", "Student")

        await repo.record_llm_usage(
            task_mode="key_points",
            provider="freemodel",
            model_id="deepseek-v4.1-flash-1017",
            input_tokens=4000,
            output_tokens=1000,
            est_cost_usd=0.0,
            user_id=1,
            job_id=10,
            transcript_id=100,
        )
        await repo.record_llm_usage(
            task_mode="exam_points",
            provider="avalai",
            model_id="gpt-6-luna",
            input_tokens=2000,
            output_tokens=500,
            est_cost_usd=0.0003,
            user_id=2,
            job_id=11,
            transcript_id=101,
        )

        j10 = await repo.get_job_usage_totals(10)
        assert j10["in_tok"] == 4000
        assert j10["out_tok"] == 1000
        assert j10["provider"] == "freemodel"

        global_rep = await repo.get_usage_report(user_id=None)
        assert global_rep["lectures"] == 2
        assert global_rep["total_in"] == 6000
        assert global_rep["total_out"] == 1500
        assert global_rep["avg_in_per_lecture"] == 3000
        assert global_rep["avg_out_per_lecture"] == 750
        assert len(global_rep["by_provider"]) == 2

        # When ADMIN_USER_IDS is set, admin gets global stats and non-admin is denied.
        cfg_admin = Settings(_env_file=None, admin_user_ids="1")
        m_admin = _make_msg(1)
        await cmd_usage(m_admin, repo, settings=cfg_admin)
        admin_text = m_admin.answer.await_args.args[0]
        assert "کل سیستم" in admin_text
        assert "6,000" in admin_text

        m_student = _make_msg(2)
        await cmd_usage(m_student, repo, settings=cfg_admin)
        assert "فقط برای مدیر" in m_student.answer.await_args.args[0]

        # When ADMIN_USER_IDS is empty, non-admin sees ONLY their own usage.
        cfg_open = Settings(_env_file=None, admin_user_ids="")
        m_self = _make_msg(2)
        await cmd_usage(m_self, repo, settings=cfg_open)
        self_text = m_self.answer.await_args.args[0]
        assert "حساب شما" in self_text
        assert "2,000" in self_text
        assert "4,000" not in self_text
    finally:
        await repo.close()
