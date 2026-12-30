"""Unit tests for Admin Control Hub, super-admin bypass, and per-user quota overrides."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from lectra.bot.handlers.admin import (
    build_admin_hub_keyboard,
    build_admin_sub_keyboard,
    build_admin_user_keyboard,
    cmd_admin,
    cmd_setlimit,
    cmd_user,
    handle_admin_callback,
    parse_admin_callback,
)
from lectra.bot.handlers.ingest import _check_pre_quota_gates, _reserve_quota_or_notify
from lectra.bot.keyboards import HOME_BUTTON_TEXT
from lectra.bot.menu_keyboards import build_main_menu_keyboard
from lectra.bot.middlewares import UserContextMiddleware
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.security.rate_limit import UserCooldownLimiter

SUPER_ADMIN_ID = 5242528945


def _make_msg(user_id: int, text: str = "") -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.from_user.username = f"u{user_id}"
    msg.from_user.first_name = f"User{user_id}"
    msg.chat = MagicMock()
    msg.chat.id = user_id
    msg.text = text
    msg.answer = AsyncMock()
    return msg


def _make_cb(user_id: int, data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock()
    cb.from_user.id = user_id
    cb.answer = AsyncMock()
    msg = MagicMock(spec=Message)
    msg.message_id = 99
    msg.chat = MagicMock()
    msg.chat.id = user_id
    msg.edit_text = AsyncMock()
    cb.message = msg
    return cb


def test_admin_ids_parsing_default_and_keyboards():
    default_cfg = Settings(_env_file=None)
    assert SUPER_ADMIN_ID in default_cfg.admin_user_id_set
    assert default_cfg.is_admin(SUPER_ADMIN_ID) is True
    assert default_cfg.is_admin(123) is False
    assert default_cfg.is_admin(None) is False

    custom = Settings(_env_file=None, admin_user_ids=" 111 , bogus, 222 , , -5 ")
    assert custom.admin_user_id_set == frozenset({111, 222})

    # Admin button visible ONLY when is_admin=True
    pub_cbs = [b.callback_data for r in build_main_menu_keyboard().inline_keyboard for b in r]
    adm_cbs = [b.callback_data for r in build_main_menu_keyboard(is_admin=True).inline_keyboard for b in r]
    assert "adm:home" not in pub_cbs
    assert "adm:home" in adm_cbs

    for kb in (
        build_admin_hub_keyboard(),
        build_admin_sub_keyboard("adm:users"),
        build_admin_user_keyboard(123456789, is_blocked=False),
        build_admin_user_keyboard(123456789, is_blocked=True),
    ):
        assert len(kb.inline_keyboard[-1]) == 1
        assert kb.inline_keyboard[-1][0].text == HOME_BUTTON_TEXT
        assert kb.inline_keyboard[-1][0].callback_data == "menu:home"
        for row in kb.inline_keyboard:
            for btn in row:
                assert btn.callback_data is not None
                assert len(btn.callback_data.encode("utf-8")) <= 64
                if btn.callback_data != "menu:home":
                    assert parse_admin_callback(btn.callback_data) is not None


@pytest.mark.asyncio
async def test_admin_bypass_non_admin_rejection_and_quota_overrides(tmp_path: Path):
    repo = Repository(tmp_path / "lectra.db")
    await repo.init()
    try:
        cfg = Settings(_env_file=None, admin_user_ids=str(SUPER_ADMIN_ID))
        await repo.upsert_user(SUPER_ADMIN_ID, "owner", "Owner", default_quota=1)
        await repo.upsert_user(200, "student", "Student", default_quota=1)

        # 1) Admin completely bypasses active-job gate, cooldown, and quota!
        j_adm = await repo.create_job(SUPER_ADMIN_ID, SUPER_ADMIN_ID, "url", "a.ir", None, "a.ir/1")
        await repo.update_job_state(j_adm, "TRANSCRIBING")
        cd = UserCooldownLimiter(cooldown_sec=60.0)
        cd.check_and_mark(SUPER_ADMIN_ID)
        m_adm = _make_msg(SUPER_ADMIN_ID)
        assert await _check_pre_quota_gates(m_adm, repo, cd, cfg) is True
        allowed_adm, charged_adm = await _reserve_quota_or_notify(m_adm, repo, cfg)
        assert allowed_adm is True and charged_adm is False

        # 2) Non-admin rejected on ALL admin commands & callbacks
        m_bad_adm = _make_msg(200, "/admin")
        await cmd_admin(m_bad_adm, repo, cfg)
        assert "دسترسی مجاز نیست" in m_bad_adm.answer.await_args.args[0]

        m_bad_lim = _make_msg(200, "/setlimit 200 unlimited")
        await cmd_setlimit(m_bad_lim, repo, cfg)
        assert "دسترسی مجاز نیست" in m_bad_lim.answer.await_args.args[0]

        m_bad_usr = _make_msg(200, "/user 200")
        await cmd_user(m_bad_usr, repo, cfg)
        assert "دسترسی مجاز نیست" in m_bad_usr.answer.await_args.args[0]

        cb_bad = _make_cb(200, "adm:users")
        await handle_admin_callback(cb_bad, repo, cfg)
        cb_bad.answer.assert_awaited_once_with("دسترسی مجاز نیست.", show_alert=True)

        # 3) Per-user daily limit override: set daily=1 -> 1st allowed, 2nd blocked!
        await cmd_setlimit(_make_msg(SUPER_ADMIN_ID, "/setlimit 200 1"), repo, cfg)
        ok1, rem1 = await repo.try_reserve_quota(200)
        assert ok1 is True and rem1 == 0
        await repo.create_job(200, 200, "url", "b.ir", None, "b.ir/1", quota_charged=True)
        ok2, _ = await repo.try_reserve_quota(200)
        assert ok2 is False

        # Unlimited override -> allowed immediately!
        await cmd_setlimit(_make_msg(SUPER_ADMIN_ID, "/setlimit 200 unlimited"), repo, cfg)
        ok_unl, _ = await repo.try_reserve_quota(200)
        assert ok_unl is True

        # Reset override -> falls back to default weekly quota
        await cmd_setlimit(_make_msg(SUPER_ADMIN_ID, "/setlimit 200 reset"), repo, cfg)
        assert (await repo.get_user_quota_override(200))["daily_limit_override"] is None

        # Blocking stops non-admin in middleware & try_reserve_quota, never blocks admin!
        await repo.set_user_blocked(200, True)
        ok_blk, _ = await repo.try_reserve_quota(200)
        assert ok_blk is False
        mw = UserContextMiddleware(repo, default_quota=3, admin_ids=cfg.admin_user_id_set)
        handler = AsyncMock(return_value="ok")
        assert await mw(handler, _make_msg(200, "/start"), {}) is None
        handler.assert_not_awaited()
        await repo.set_user_blocked(SUPER_ADMIN_ID, True)
        assert await mw(handler, _make_msg(SUPER_ADMIN_ID, "/admin"), {}) == "ok"
        handler.assert_awaited_once()

        # 4) Usage & audit queries
        await repo.record_llm_usage(
            task_mode="key_points",
            provider="avalai",
            model_id="gpt-6-luna",
            input_tokens=1500,
            output_tokens=400,
            est_cost_usd=0.00023,
            user_id=200,
            job_id=j_adm,
            transcript_id=None,
        )
        cb_users = _make_cb(SUPER_ADMIN_ID, "adm:users")
        await handle_admin_callback(cb_users, repo, cfg)
        assert "کاربران اخیر" in cb_users.message.edit_text.await_args.args[0]

        cb_jobs = _make_cb(SUPER_ADMIN_ID, "adm:jobs")
        await handle_admin_callback(cb_jobs, repo, cfg)
        assert "a.ir/1" in cb_jobs.message.edit_text.await_args.args[0]

        cb_usage = _make_cb(SUPER_ADMIN_ID, "adm:usage")
        await handle_admin_callback(cb_usage, repo, cfg)
        usage_txt = cb_usage.message.edit_text.await_args.args[0]
        assert "1,500" in usage_txt
        assert "avalai/gpt-6-luna" in usage_txt

        # Admin refuses blocking self/admin
        cb_self_blk = _make_cb(SUPER_ADMIN_ID, f"adm:blk:{SUPER_ADMIN_ID}:1")
        await handle_admin_callback(cb_self_blk, repo, cfg)
        cb_self_blk.answer.assert_awaited_once_with("امکان مسدود کردن ادمین وجود ندارد.", show_alert=True)
    finally:
        await repo.close()
