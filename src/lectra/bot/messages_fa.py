"""Persian RTL user-facing copy and typed error message mapping."""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from lectra.export.formatter import RLM, format_duration_fa

WELCOME_MSG = (
    f"{RLM}سلام! به <b>Lectra</b> خوش آمدید 🎓\n\n"
    f"{RLM}لینک کلاس یا ویدئوی آموزشی (<b>کلاس دانشگاه/BBB، آپارات، لینک مستقیم رسانه یا HLS/m3u8</b>) "
    f"را بفرستید یا فایل صوتی/ویدئویی خود را همین‌جا ارسال یا فوروارد کنید.\n\n"
    f"{RLM}خروجی‌ها:\n"
    f"{RLM}• متن کامل (<code>TXT</code>)\n"
    f"{RLM}• ترجمه فارسی برای جلسات غیرفارسی\n"
    f"{RLM}• خلاصه اجرایی، جزوه PDF، فایل Word، آزمون تستی، فلش‌کارت تعاملی، مرور سریع لمسی و پرسش‌وپاسخ\n\n"
    f"{RLM}دستورها: /quota (سهمیه هفتگی) · /cancel (لغو عملیات فعال) · /help (راهنما)"
)

HELP_MSG = (
    f"{RLM}📖 <b>راهنمای استفاده از Lectra</b>\n\n"
    f"{RLM}۱) لینک یک جلسه ضبط‌شده (مثلاً BigBlueButton، آپارات یا لینک مستقیم رسانه) را ارسال کنید.\n"
    f"{RLM}۲) اگر لینک دانشگاهی (مثل سیما/LMS) نیاز به ورود دارد، <b>هرگز رمز عبور خود را ارسال نکنید</b>؛ "
    f"کافی است فایل صوتی/ویدئویی ضبط‌شده را مستقیماً برای ربات بفرستید یا فوروارد کنید.\n"
    f"{RLM}۳) سقف هر جلسه: حداکثر <b>۲.۵ ساعت</b> و <b>۲۰۰ مگابایت</b>.\n"
    f"{RLM}۴) در حالت استاندارد تلگرام، آپلود مستقیم تا ۲۰ مگابایت پشتیبانی می‌شود "
    f"(با فشرده‌سازی صوت روی 32–48kbps حدود ۸۰ دقیقه در ۲۰ مگابایت جا می‌شود)."
)

STAGE_LABELS = {
    "QUEUED": f"{RLM}⏳ در صف پردازش…",
    "RESOLVING": f"{RLM}🔍 در حال بررسی لینک و دریافت صوت…",
    "NORMALIZING": f"{RLM}🎚 در حال استخراج و استانداردسازی صوت (16kHz مونو)…",
    "TRANSCRIBING": f"{RLM}🎙 در حال تبدیل گفتار به متن…",
    "PROCESSING_LLM": f"{RLM}🧠 در حال ترجمه، خلاصه‌سازی و تهیه نکات امتحانی/SI…",
    "COMPLETED": f"{RLM}✅ آماده است!",
    "FAILED": f"{RLM}❌ پردازش ناموفق بود.",
    "CANCELLED": f"{RLM}🚫 عملیات لغو شد.",
}

ERROR_MESSAGES_FA: dict[str, str] = {
    "LMS_AUTH_REQUIRED": (
        f"{RLM}🔐 این لینک نیاز به ورود به سامانه دانشگاهی (مثل سیما/LMS) دارد یا فرمت آن عمومی نیست.\n"
        f"{RLM}برای امنیت حساب شما، ربات هیچ‌گاه رمز عبور یا کوکی شما را دریافت نمی‌کند.\n"
        f"{RLM}💡 لطفاً فایل صوتی یا ویدئوی ضبط‌شده کلاس را مستقیماً همین‌جا آپلود یا فوروارد کنید."
    ),
    "APARAT_EXTRACTOR_BROKEN": (
        f"{RLM}⚠️ دریافت خودکار از آپارات به‌دلیل تغییرات موقت صفحه انجام نشد.\n"
        f"{RLM}💡 لطفاً فایل صوتی/ویدئویی را دانلود کرده و همین‌جا ارسال کنید تا پردازش شود."
    ),
    "YOUTUBE_UNSUPPORTED": (
        f"{RLM}ℹ️ لینک‌های یوتیوب پشتیبانی نمی‌شوند.\n"
        f"{RLM}💡 لطفاً فایل صوتی یا ویدئویی جلسه را مستقیماً همین‌جا ارسال یا فوروارد کنید تا پردازش شود."
    ),
    "SSRF_BLOCKED": f"{RLM}⛔ لینک ارسالی نامعتبر یا غیرعمومی است. فقط لینک‌های مستقیم اینترنتی http/https مجاز هستند.",
    "INVALID_URL": f"{RLM}⚠️ ساختار لینک ارسالی معتبر نیست. لطفاً لینک کامل http:// یا https:// را بفرستید.",
    "LIVE_STREAM_UNSUPPORTED": f"{RLM}📡 پخش زنده پشتیبانی نمی‌شود؛ لطفاً پس از اتمام و ضبط کلاس، لینک یا فایل آن را ارسال کنید.",
    "TOO_LONG": f"{RLM}⏱ مدت زمان این فایل بیشتر از سقف مجاز (۲.۵ ساعت) است. لطفاً آن را به بخش‌های کوتاه‌تر تقسیم کنید.",
    "TOO_LARGE_URL": f"{RLM}📦 حجم فایل بیشتر از سقف مجاز (۲۰۰ مگابایت) است. لطفاً نسخه صوتی یا کم‌حجم‌تر را ارسال کنید.",
    "TOO_LARGE_PUBLIC_API": (
        f"{RLM}📦 حجم فایل آپلودشده بیش از ۲۰ مگابایت است (محدودیت API عمومی تلگرام).\n"
        f"{RLM}💡 می‌توانید صوت را با کیفیت 32–48kbps (MP3/OGG) ارسال کنید یا لینک مستقیم آن را بفرستید."
    ),
    "INVALID_MEDIA": f"{RLM}⚠️ فایل ارسالی صوت یا ویدئوی معتبر نیست. فرمت‌های مجاز: mp3, m4a, ogg, wav, mp4, webm, flac.",
    "QUOTA_EXCEEDED": f"{RLM}📊 سهمیه هفتگی رایگان شما تکمیل شده است. لطفاً هفته آینده دوباره تلاش کنید.",
    "RATE_LIMITED": f"{RLM}⏳ لطفاً چند ثانیه صبر کنید و دوباره امتحان کنید.",
    "ACTIVE_JOB_EXISTS": f"{RLM}⏳ یک عملیات فعال دارید. پس از اتمام یا لغو با /cancel، مورد بعدی را ارسال کنید.",
    "QUEUE_FULL": f"{RLM}🚦 صف پردازش فعلاً پر است. چند دقیقه دیگر دوباره ارسال کنید.",
    "ASR_TIMEOUT": f"{RLM}⏱ تبدیل گفتار به متن بیش از حد طول کشید و متوقف شد. سهمیه شما بازگردانده شد.",
    "ASR_FAILED": f"{RLM}⚠️ خطایی در موتور تبدیل گفتار به متن رخ داد. سهمیه شما بازگردانده شد؛ لطفاً دوباره تلاش کنید.",
    "NORMALIZE_TIMEOUT": f"{RLM}⏱ آماده‌سازی فایل صوتی بیش از حد طول کشید. سهمیه شما بازگردانده شد.",
    "SERVER_RESTARTED": f"{RLM}🔄 سرور حین پردازش راه‌اندازی مجدد شد. سهمیه شما بازگردانده شد؛ لطفاً دوباره ارسال کنید.",
    "LLM_UNAVAILABLE": (
        f"{RLM}⚠️ متن کامل (TXT) آماده شد، اما سرویس هوش مصنوعی برای خلاصه‌سازی/ترجمه "
        f"موقتاً در دسترس نبود. سهمیه شما بازگردانده شد؛ می‌توانید با دکمه زیر دوباره تلاش کنید."
    ),
    "FETCH_TIMEOUT": f"{RLM}⏱ زمان دریافت فایل از لینک به پایان رسید. سهمیه شما بازگردانده شد.",
    "FETCH_FAILED": f"{RLM}⚠️ دریافت فایل از لینک ناموفق بود. لطفاً مطمئن شوید لینک عمومی است یا فایل را مستقیم آپلود کنید.",
}


PROGRESS_WAIT_NOTICE = (
    f"{RLM}⏳ ممکن است این فرایند چند دقیقه طول بکشد و درصد در مقاطعی مکث کند؛ "
    f"لطفاً منتظر بمانید. از صبر شما ممنونیم."
)
_ACTIVE_PROGRESS_STATES = frozenset(
    {"QUEUED", "RESOLVING", "NORMALIZING", "TRANSCRIBING", "PROCESSING_LLM"}
)


def render_progress_text(state: str, pct: float = 0.0, detail: str = "") -> str:
    label = STAGE_LABELS.get(state, STAGE_LABELS["QUEUED"])
    text = label
    if state in {"TRANSCRIBING", "RESOLVING", "NORMALIZING"} and pct > 0:
        pct_i = max(0, min(100, round(pct)))
        filled = pct_i // 10
        bar = "▓" * filled + "░" * (10 - filled)
        extra = f"\n{RLM}<code>[{bar}] {pct_i}%</code>"
        if detail == "waiting_shared":
            extra += f"\n{RLM}♻️ در حال اتصال به پردازش هم‌زمان همین کلاس…"
        text = label + extra
    if state in _ACTIVE_PROGRESS_STATES:
        text += f"\n{PROGRESS_WAIT_NOTICE}"
    return text


def format_error_fa(error_code: str | None) -> str:
    return ERROR_MESSAGES_FA.get(
        error_code or "FETCH_FAILED",
        f"{RLM}⚠️ خطای غیرمنتظره‌ای رخ داد. لطفاً کمی بعد دوباره تلاش کنید.",
    )


# --- Interactive Menu UI Copy & Formatters ---

MENU_HOME_TEXT = (
    f"{RLM}🏠 <b>منوی اصلی Lectra</b>\n\n"
    f"{RLM}دستیار هوشمند تبدیل کلاس‌ها و ویدئوهای آموزشی به متن، ترجمه فارسی و جزوه تحلیلی 🎓\n\n"
    f"{RLM}از دکمه‌های زیر استفاده کنید یا مستقیماً <b>لینک</b> (BBB، آپارات، رسانه مستقیم) "
    f"یا <b>فایل صوتی/ویدئویی</b> بفرستید.\n"
    f"{RLM}📚 <i>تمام جزوه‌ها همیشه در «تاریخچه جزوه‌ها» محفوظ می‌مانند.</i>"
)

MENU_NEW_TEXT = (
    f"{RLM}🎙 <b>پردازش جدید</b>\n\n"
    f"{RLM}نوع ورودی کلاس یا ویدئوی خود را انتخاب کنید تا راهنمای دقیق و سقف مجاز را ببینید:"
)

MENU_NEW_GUIDANCE: dict[str, str] = {
    "bbb": (
        f"{RLM}🎓 <b>لینک کلاس دانشگاه (BigBlueButton / LMS)</b>\n\n"
        f"{RLM}• لینک جلسه ضبط‌شده را مستقیماً در همین چت ارسال کنید.\n"
        f"{RLM}• سقف پردازش: حداکثر <b>۲.۵ ساعت</b> و <b>۲۰۰ مگابایت</b>.\n"
        f"{RLM}• 🔐 اگر سامانه دانشگاه (مثل سیما/LMS) نیاز به ورود دارد، <b>هرگز رمز عبور یا کوکی خود را ارسال نکنید</b>؛ "
        f"کافی است فایل صوتی/ویدئویی ضبط‌شده را آپلود یا فوروارد کنید."
    ),
    "video": (
        f"{RLM}🎬 <b>لینک آپارات / رسانه مستقیم</b>\n\n"
        f"{RLM}• لینک کامل <code>https://</code> ویدئو یا کلاس ضبط‌شده (یا HLS/m3u8) را همین‌جا بفرستید.\n"
        f"{RLM}• پخش زنده پشتیبانی نمی‌شود؛ فقط جلسات ضبط‌شده.\n"
        f"{RLM}• سقف پردازش: حداکثر <b>۲.۵ ساعت</b> و <b>۲۰۰ مگابایت</b>."
    ),
    "upload": (
        f"{RLM}🎧 <b>ارسال ویس، صوت یا ویدئو</b>\n\n"
        f"{RLM}• فایل را همین‌جا آپلود یا از چت دیگر فوروارد کنید.\n"
        f"{RLM}• فرمت‌های مجاز: <code>mp3, m4a, ogg, wav, mp4, webm, flac</code>\n"
        f"{RLM}• سقف آپلود مستقیم در حالت استاندارد تلگرام: <b>۲۰ مگابایت</b> "
        f"(با فشرده‌سازی 32–48kbps حدود ۸۰ دقیقه جا می‌شود).\n"
        f"{RLM}• سقف مدت: حداکثر <b>۲.۵ ساعت</b>."
    ),
}

MENU_GUIDE_STEPS: dict[int, str] = {
    1: (
        f"{RLM}📖 <b>راهنمای استفاده — پلتفرم‌های پشتیبانی‌شده (۱/۳)</b>\n\n"
        f"{RLM}• <b>BigBlueButton (BBB):</b> جلسات ضبط‌شده دانشگاهی عمومی.\n"
        f"{RLM}• <b>آپارات:</b> استخراج خودکار صوت بدون نیاز به دانلود ویدئو.\n"
        f"{RLM}• <b>لینک مستقیم رسانه:</b> فایل‌های عمومی صوتی/ویدئویی و HLS/m3u8.\n"
        f"{RLM}• <b>ارسال فایل یا ویس:</b> بهترین راهکار برای کلاس‌های دارای ورود دانشگاهی (سیما/LMS).\n\n"
        f"{RLM}💡 نیازی نیست همیشه منو را باز کنید؛ لینک یا فایل را هر زمان خواستید مستقیم بفرستید."
    ),
    2: (
        f"{RLM}📖 <b>راهنمای استفاده — نکات کلاس‌های ۱ تا ۲ ساعته (۲/۳)</b>\n\n"
        f"{RLM}• حداکثر مدت مجاز هر جلسه <b>۲.۵ ساعت</b> است؛ برای جلسات طولانی‌تر آن‌ها را به دو بخش تقسیم کنید.\n"
        f"{RLM}• اگر فایل حجیم‌تر از ۲۰ مگابایت دارید، صوت را با کیفیت <code>32–48kbps</code> (MP3/OGG) ارسال کنید.\n"
        f"{RLM}• کلاس‌های عمومی تکراری از <b>کش هوشمند</b> استفاده می‌کنند و بسیار سریع‌تر آماده می‌شوند.\n"
        f"{RLM}• در صورت خطای سرور یا هوش مصنوعی، سهمیه هفتگی شما <b>خودکار بازگردانده</b> می‌شود."
    ),
    3: (
        f"{RLM}📖 <b>راهنمای استفاده — خروجی‌ها و فایل‌ها (۳/۳)</b>\n\n"
        f"{RLM}• <b>خلاصه اجرایی و نکات کلیدی:</b> مستقیماً داخل چت به‌صورت منظم نمایش داده می‌شود.\n"
        f"{RLM}• <b>متن کامل:</b> قابل دریافت با فرمت <code>TXT</code>.\n"
        f"{RLM}• <b>ترجمه فارسی:</b> برای کلاس‌های غیرفارسی (مثلاً انگلیسی) همراه با اصطلاحات تخصصی.\n"
        f"{RLM}• <b>جزوه PDF، فایل Word، نکات امتحانی و جزوه SI:</b> آماده مطالعه و ویرایش.\n"
        f"{RLM}• <b>ابزارهای فعال مطالعه:</b> آزمون تستی، تقلب‌نامه، فلش‌کارت تعاملی، مرور سریع لمسی و سوال از جزوه."
    ),
}

MENU_ABOUT_TEXT = (
    f"{RLM}ℹ️ <b>درباره Lectra</b>\n\n"
    f"{RLM}<b>Lectra</b> یک ربات تلگرامی سبک و سریع برای دانشجویان است که جلسات ضبط‌شده را "
    f"به متن دقیق، ترجمه فارسی، نکات امتحانی و جزوه SI تبدیل می‌کند.\n\n"
    f"{RLM}🔐 <b>حریم خصوصی و امنیت:</b>\n"
    f"{RLM}• فایل‌های صوتی و موقت بلافاصله پس از تبدیل گفتار به متن <b>به‌صورت خودکار حذف</b> می‌شوند.\n"
    f"{RLM}• هیچ رمز عبور یا کوکی سامانه دانشگاهی دریافت یا ذخیره نمی‌شود.\n"
    f"{RLM}• آپلودهای مستقیم شما فقط برای حساب خودتان در دسترس هستند.\n"
    f"{RLM}• تمام لینک‌ها پیش از دریافت از نظر امنیتی (SSRF) بررسی می‌شوند."
)


def render_quota_bar(used: int, limit: int, width: int = 5) -> str:
    """Renders a compact emoji quota bar showing consumed vs remaining units."""
    safe_width = max(1, width)
    if limit <= 0:
        return "⬜" * safe_width
    ratio = max(0.0, min(1.0, used / limit))
    filled = round(ratio * safe_width)
    if used > 0 and filled == 0:
        filled = 1
    return "🟩" * filled + "⬜" * (safe_width - filled)


def format_short_date(iso_ts: str | None) -> str:
    """Formats an ISO-8601 timestamp into YYYY/MM/DD or returns '—' if invalid."""
    if not iso_ts:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.strftime("%Y/%m/%d")
    except ValueError:
        return "—"


def safe_job_title(
    raw_title: str | None,
    fallback_label: str | None,
    job_id: int,
    max_len: int = 40,
) -> str:
    """Sanitizes control chars and truncates a lecture title for buttons or display."""
    candidate = (raw_title or "").strip() or (fallback_label or "").strip()
    if not candidate:
        return f"جلسه #{job_id}"
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in candidate)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return f"جلسه #{job_id}"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


def render_quota_text(stats: dict[str, Any], reset_label: str) -> str:
    limit = int(stats["weekly_quota_limit"])
    used = int(stats["weekly_used"])
    remaining = int(stats["remaining"])
    active = int(stats["active_jobs"])
    completed = int(stats["completed_jobs"])
    bar = render_quota_bar(used, limit, width=5)
    safe_reset = html.escape(reset_label, quote=True)
    return (
        f"{RLM}📊 <b>سهمیه و آمار من</b>\n\n"
        f"{RLM}{bar}  <b>{used} / {limit}</b> مصرف‌شده\n"
        f"{RLM}• باقی‌مانده این هفته: <b>{remaining}</b> جلسه\n"
        f"{RLM}• زمان بازنشانی سهمیه: <b>{safe_reset}</b>\n\n"
        f"{RLM}• پردازش‌های فعال: <b>{active}</b>\n"
        f"{RLM}• مجموع جزوه‌های تکمیل‌شده: <b>{completed}</b>\n\n"
        f"{RLM}💡 اگر پردازش به‌دلیل خطای سامانه یا هوش مصنوعی ناموفق شود، سهمیه خودکار برگردانده می‌شود."
    )


def render_history_text(
    items: list[dict[str, Any]],
    page: int,
    total_pages: int,
    total_count: int,
) -> str:
    if total_count == 0 or not items:
        return (
            f"{RLM}📚 <b>تاریخچه جزوه‌ها</b>\n\n"
            f"{RLM}هنوز جزوه تکمیل‌شده‌ای ندارید.\n"
            f"{RLM}یک لینک کلاس یا فایل صوتی ارسال کنید تا این‌جا ذخیره شود!"
        )
    lines = [
        f"{RLM}📚 <b>تاریخچه جزوه‌ها</b>  <code>({page + 1}/{total_pages})</code>\n",
        f"{RLM}مجموع: <b>{total_count}</b> جلسه تکمیل‌شده. برای مشاهده یا دانلود روی هر مورد بزنید:\n",
    ]
    start_num = page * 5 + 1
    for offset, item in enumerate(items):
        job_id = int(item["id"])
        title = html.escape(
            safe_job_title(item.get("title"), item.get("source_label"), job_id, max_len=48),
            quote=True,
        )
        date_str = format_short_date(item.get("finished_at") or item.get("created_at"))
        dur_str = (
            format_duration_fa(float(item["duration_sec"]))
            if item.get("duration_sec") is not None
            else "—"
        )
        lines.append(f"{RLM}{start_num + offset}. <b>{title}</b>\n{RLM}    📅 {date_str} · ⏱ {dur_str}")
    return "\n".join(lines)


def render_job_detail_text(detail: dict[str, Any]) -> str:
    job_id = int(detail["id"])
    title = html.escape(
        safe_job_title(detail.get("title"), detail.get("source_label"), job_id, max_len=120),
        quote=True,
    )
    date_str = format_short_date(detail.get("finished_at") or detail.get("created_at"))
    dur_str = (
        format_duration_fa(float(detail["duration_sec"]))
        if detail.get("duration_sec") is not None
        else "—"
    )
    lang = html.escape(str(detail.get("detected_lang") or "—"), quote=True)
    source_type = "آپلود مستقیم" if detail.get("source_type") == "upload" else "لینک"
    words = int(detail["word_count"]) if detail.get("word_count") is not None else 0
    llm_status = "آماده ✅" if detail.get("has_llm") else "موجود نیست (قابل تلاش مجدد)"
    return (
        f"{RLM}🗂 <b>جزئیات جزوه #{job_id}</b>\n\n"
        f"{RLM}<b>{title}</b>\n\n"
        f"{RLM}• نوع ورودی: {source_type}\n"
        f"{RLM}• تاریخ تکمیل: {date_str}\n"
        f"{RLM}• مدت زمان: {dur_str}\n"
        f"{RLM}• زبان شناسایی‌شده: <code>{lang}</code>\n"
        f"{RLM}• تعداد کلمات: <b>{words}</b>\n"
        f"{RLM}• خلاصه و جزوه هوشمند: {llm_status}"
    )


# --- Interactive Study Features Copy & Formatters ---

STUDY_PREPARING_QUIZ = f"{RLM}⏳ در حال آماده‌سازی آزمون ۵ سوالی از این جلسه…"
STUDY_PREPARING_CHEAT = f"{RLM}⏳ در حال آماده‌سازی تقلب‌نامه شب امتحان…"
STUDY_PREPARING_ANSWER = f"{RLM}⏳ در حال بررسی متن جلسه و نوشتن پاسخ…"
STUDY_QUIZ_HEADER = f"{RLM}📝 <b>آزمون تعاملی از این جلسه</b>\n{RLM}روی گزینه صحیح هر سوال بزنید تا توضیح کوتاه آن نمایش داده شود:"
STUDY_QUIZ_DONE = f"{RLM}✅ آزمون آماده است! موفق باشید 🎯"
STUDY_CHAT_EXIT_OK = f"{RLM}✅ از حالت پرسش‌وپاسخ خارج شدید. هر زمان خواستید می‌توانید لینک یا فایل جدید بفرستید."
STUDY_CHAT_RATE_LIMITED = f"{RLM}⏳ لطفاً چند ثانیه صبر کنید و سپس سوال بعدی خود را بپرسید."
STUDY_NO_TRANSCRIPT = f"{RLM}⚠️ متن این جلسه برای پردازش در دسترس نیست."
STUDY_LLM_ERROR = (
    f"{RLM}⚠️ سرویس هوش مصنوعی موقتاً در دسترس نبود. لطفاً چند لحظه بعد دوباره تلاش کنید."
)


def render_study_chat_intro(title: str) -> str:
    safe_title = html.escape(title, quote=True)
    return (
        f"{RLM}💬 <b>گفت‌وگو با جلسه: {safe_title}</b>\n\n"
        f"{RLM}سوال خود را درباره همین جلسه به‌صورت متنی بنویسید؛ "
        f"پاسخ‌ها فقط بر اساس متن همین کلاس ارائه می‌شوند.\n"
        f"{RLM}• این نشست تا <b>۳۰ دقیقه</b> فعال است (با حافظه ۳ سوال اخیر).\n"
        f"{RLM}• ارسال لینک، فایل یا دستورهای <code>/menu</code> بدون مزاحمت مثل همیشه کار می‌کند.\n"
        f"{RLM}• برای پایان دادن، دکمه <b>«بازگشت / پایان پرسش»</b> را بزنید:"
    )


def format_cheat_sheet_html(data: dict[str, Any]) -> str:
    title = html.escape(str(data.get("title_fa") or "تقلب‌نامه شب امتحان"), quote=True)
    lines = [f"{RLM}⚡ <b>{title}</b>"]

    defs = [str(x).strip() for x in (data.get("key_definitions") or []) if str(x).strip()]
    if defs:
        lines.append(f"\n{RLM}📌 <b>تعاریف کلیدی</b>")
        for item in defs:
            lines.append(f"{RLM}• {html.escape(item, quote=True)}")

    formulas = [str(x).strip() for x in (data.get("formulas") or []) if str(x).strip()]
    if formulas:
        lines.append(f"\n{RLM}📐 <b>فرمول‌ها و قواعد مهم</b>")
        for item in formulas:
            lines.append(f"{RLM}• <code>{html.escape(item, quote=True)}</code>")

    traps = [str(x).strip() for x in (data.get("exam_traps") or []) if str(x).strip()]
    if traps:
        lines.append(f"\n{RLM}⚠️ <b>دام‌های امتحانی</b>")
        for item in traps:
            lines.append(f"{RLM}• {html.escape(item, quote=True)}")

    comps = data.get("comparisons") or []
    if comps:
        lines.append(f"\n{RLM}⚖️ <b>مقایسه‌های مهم</b>")
        for comp in comps:
            if not isinstance(comp, dict):
                continue
            topic = html.escape(str(comp.get("topic") or "").strip(), quote=True)
            pts = [str(p).strip() for p in (comp.get("points") or []) if str(p).strip()]
            if topic:
                lines.append(f"{RLM}<b>{topic}:</b>")
            for p in pts:
                lines.append(f"{RLM}  – {html.escape(p, quote=True)}")

    return "\n".join(lines)


def format_lecture_answer_html(data: dict[str, Any]) -> str:
    covered = bool(data.get("covered_in_lecture", True))
    answer = html.escape(str(data.get("answer_fa") or "").strip(), quote=True)
    timestamps = [
        html.escape(str(ts).strip(), quote=True)
        for ts in (data.get("related_timestamps") or [])
        if str(ts).strip()
    ]
    lines: list[str] = []
    if not covered:
        lines.append(f"{RLM}ℹ️ <b>این موضوع در متن جلسه پوشش داده نشده است.</b>")
    if answer:
        lines.append(f"{RLM}{answer}")
    if timestamps:
        lines.append(f"\n{RLM}⏱ زمان‌های مرتبط: <code>{' · '.join(timestamps[:5])}</code>")
    return "\n".join(lines) or f"{RLM}پاسخی یافت نشد."


# --- Global Search & Additional Exports Copy ---

MENU_SEARCH_PROMPT = (
    f"{RLM}🔍 <b>جستجو در جزوه‌ها</b>\n\n"
    f"{RLM}یک کلمه یا عبارت کلیدی بفرستید تا در تمام جلسات تکمیل‌شده شما جستجو شود.\n"
    f"{RLM}مثال: <code>جستجوی دودویی</code> یا <code>gradient descent</code>"
)
SEARCH_INVALID_QUERY = f"{RLM}⚠️ لطفاً حداقل یک کلمه کلیدی معتبر برای جستجو وارد کنید."
SEARCH_EMPTY_RESULTS = (
    f"{RLM}🔍 نتیجه‌ای برای این عبارت در جزوه‌های تکمیل‌شده شما پیدا نشد."
)

EXPORT_PREPARING_DOCX = f"{RLM}⏳ در حال ساخت فایل Word راست‌به‌چپ…"
EXPORT_DOCX_ERROR = f"{RLM}⚠️ ساخت فایل Word موقتاً ناموفق بود. می‌توانید نسخه PDF یا TXT را دریافت کنید."
EXPORT_NO_TRANSCRIPT = f"{RLM}⚠️ متن این جلسه برای خروجی در دسترس نیست."

STUDY_PREPARING_FLASHCARDS = f"{RLM}⏳ در حال آماده‌سازی فلش‌کارت‌های تعاملی این جلسه…"
STUDY_PREPARING_SPOILER = f"{RLM}⏳ در حال آماده‌سازی مرور سریع لمسی…"
SPOILER_REVIEW_EMPTY = f"{RLM}ℹ️ فعلاً سوال یا فلش‌کارتی برای مرور سریع این جلسه موجود نیست."
FLASHCARD_KNOWN_TOAST = "✅ عالی! به موارد بلدم اضافه شد"


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _clip_plain(text: str, max_len: int) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


def format_spoiler_review_chunks(
    title: str,
    pairs: list[tuple[str, str]],
    *,
    max_utf16: int = 4000,
) -> list[str]:
    """Formats Q&A pairs using native Telegram <tg-spoiler> tags, split cleanly on item boundaries."""
    safe_title = html.escape(_clip_plain(title or "جلسه آموزشی", 90), quote=True)
    header = (
        f"{RLM}👁 <b>مرور سریع لمسی: {safe_title}</b>\n"
        f"{RLM}برای دیدن پاسخ، روی قسمت تار هر سوال ضربه بزنید 👇\n"
    )
    items: list[str] = []
    for idx, (raw_q, raw_a) in enumerate(pairs, start=1):
        q_txt = _clip_plain(raw_q, 600)
        a_txt = _clip_plain(raw_a, 1400)
        if not q_txt or not a_txt:
            continue
        safe_q = html.escape(q_txt, quote=True)
        safe_a = html.escape(a_txt, quote=True)
        items.append(f"{RLM}<b>{idx}. {safe_q}</b>\n{RLM}پاسخ: <tg-spoiler>{safe_a}</tg-spoiler>")

    if not items:
        return [SPOILER_REVIEW_EMPTY]

    chunks: list[str] = []
    current = header
    for block in items:
        sep = "\n\n"
        candidate = f"{current}{sep}{block}" if current else block
        if current and _utf16_len(candidate) > max_utf16:
            chunks.append(current)
            current = f"{RLM}👁 <b>مرور سریع (ادامه)</b>\n\n{block}"
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def render_flashcard_text(
    title: str,
    front: str,
    back: str,
    index: int,
    total: int,
    *,
    revealed: bool,
    known_count: int,
    is_known: bool,
) -> str:
    safe_title = html.escape(_clip_plain(title or "جلسه آموزشی", 70), quote=True)
    safe_front = html.escape((front or "").strip(), quote=True)
    known_badge = " · ✅ بلدم" if is_known else ""
    lines = [
        f"{RLM}🗂 <b>فلش‌کارت تعاملی</b> · <code>{index + 1} / {total}</code>{known_badge}",
        f"{RLM}📘 <i>{safe_title}</i>",
        f"{RLM}📊 پیشرفت: <b>{known_count}</b> از <b>{total}</b> کارت",
        "",
        f"{RLM}<b>سوال:</b>\n{RLM}{safe_front}",
    ]
    if revealed:
        safe_back = html.escape((back or "").strip(), quote=True)
        lines.extend(["", f"{RLM}<b>پاسخ:</b>\n{RLM}{safe_back}"])
    else:
        lines.extend(["", f"{RLM}<i>برای دیدن پاسخ، دکمه «نمایش پاسخ» را بزنید.</i>"])
    return "\n".join(lines)


def render_flashcard_done_text(title: str, total: int) -> str:
    safe_title = html.escape(_clip_plain(title or "جلسه آموزشی", 70), quote=True)
    return (
        f"{RLM}🎉 <b>آفرین! تمام فلش‌کارت‌ها را مرور کردید</b>\n\n"
        f"{RLM}📘 <i>{safe_title}</i>\n"
        f"{RLM}✅ <b>{total}</b> از <b>{total}</b> کارت با موفقیت به‌عنوان «بلدم» ثبت شد.\n\n"
        f"{RLM}می‌توانید مرور را دوباره شروع کنید یا از «مرور سریع لمسی» استفاده کنید."
    )


def format_search_results_html(query: str, results: list[dict[str, Any]]) -> str:
    safe_q = html.escape(query.strip()[:80], quote=True)
    if not results:
        return f"{SEARCH_EMPTY_RESULTS}\n{RLM}عبارت: <code>{safe_q}</code>"

    lines = [
        f"{RLM}🔍 <b>نتایج جستجو برای «{safe_q}»</b> ({len(results)} مورد):\n"
    ]
    for idx, row in enumerate(results, start=1):
        job_id = int(row["job_id"])
        title = html.escape(
            safe_job_title(row.get("title"), row.get("source_label"), job_id, max_len=48),
            quote=True,
        )
        date_str = format_short_date(row.get("finished_at") or row.get("created_at"))
        raw_snip = str(row.get("snippet_text") or "").strip()
        # Escape FIRST, then convert internal FTS5 sentinel markers into safe <b> tags.
        safe_snip = html.escape(raw_snip, quote=True)
        safe_snip = safe_snip.replace("\x01", "<b>").replace("\x02", "</b>")
        lines.append(f"{RLM}{idx}. <b>{title}</b> · 📅 {date_str}")
        if safe_snip:
            lines.append(f"{RLM}    … {safe_snip} …")
    return "\n".join(lines)


# --- Clean Chat / Single-Message Hub Copy ---

CLEAN_CHAT_MODE_LABELS: dict[str, str] = {
    "smart": "خودکار هوشمند",
    "auto_1m": "حذف بعد از ۱ دقیقه",
    "auto_5m": "حذف بعد از ۵ دقیقه",
    "manual": "دستی",
}
CHAT_CLEANED_TOAST = "🧹 چت پاک‌سازی شد (جزوه‌ها در تاریخچه محفوظ‌اند)"
CHAT_MODE_UPDATED_TOAST = "✅ حالت چت خلوت ذخیره شد"
CHAT_CLOSE_DENIED = "دسترسی مجاز نیست."
SAVED_IN_HISTORY_HINT = "📚 در «تاریخچه جزوه‌ها» ذخیره شده است."


def render_chat_settings_text(current_mode: str) -> str:
    label = html.escape(CLEAN_CHAT_MODE_LABELS.get(current_mode, "خودکار هوشمند"), quote=True)
    return (
        f"{RLM}⚙️ <b>تنظیمات — حالت چت خلوت</b>\n\n"
        f"{RLM}حالت فعلی: <b>{label}</b>\n\n"
        f"{RLM}• <b>خودکار هوشمند:</b> با باز کردن جزوه جدید یا ارسال فایل بعدی، خروجی‌های موقت قبلی پاک می‌شوند.\n"
        f"{RLM}• <b>حذف بعد از ۱ / ۵ دقیقه:</b> فایل‌های PDF/Word، مرور سریع و پاسخ‌ها پس از زمان تعیین‌شده خودکار از چت حذف می‌شوند.\n"
        f"{RLM}• <b>دستی:</b> پیام‌ها فقط با دکمه «✖️ بستن از چت» یا «🧹 پاک‌سازی چت» حذف می‌شوند.\n\n"
        f"{RLM}📚 <i>هیچ‌کدام از این حالت‌ها جزوه‌های ذخیره‌شده در تاریخچه را حذف نمی‌کنند.</i>"
    )


USAGE_ADMIN_ONLY_MSG = f"{RLM}⛔ دسترسی به آمار مصرف کلی فقط برای مدیر ربات مجاز است."


def render_usage_report_html(report: dict[str, Any], *, scope_label: str = "کل سیستم") -> str:
    safe_scope = html.escape(scope_label, quote=True)
    lectures = int(report.get("lectures") or 0)
    calls = int(report.get("total_calls") or 0)
    total_in = int(report.get("total_in") or 0)
    total_out = int(report.get("total_out") or 0)
    avg_in = int(report.get("avg_in_per_lecture") or 0)
    avg_out = int(report.get("avg_out_per_lecture") or 0)
    total_cost = float(report.get("total_cost_usd") or 0.0)
    avg_cost = float(report.get("avg_cost_per_lecture") or 0.0)

    lines = [
        f"{RLM}📈 <b>گزارش مصرف توکن و هزینه ({safe_scope})</b>\n",
        f"{RLM}• تعداد جلسات دارای تحلیل: <b>{lectures}</b> ({calls} فراخوانی)",
        f"{RLM}• میانگین ورودی/خروجی به ازای هر جلسه: <b>{avg_in:,}</b> / <b>{avg_out:,}</b> توکن",
        f"{RLM}• مجموع توکن: <b>{total_in:,}</b> ورودی · <b>{total_out:,}</b> خروجی",
        f"{RLM}• هزینه تخمینی: <b>${total_cost:.5f}</b> (میانگین جلسه: <b>${avg_cost:.5f}</b>)",
    ]
    rows = report.get("by_provider") or []
    if rows:
        lines.append(f"\n{RLM}<b>تفکیک ارائه‌دهنده / مدل:</b>")
        for r in rows[:10]:
            p = html.escape(str(r.get("provider") or "—"), quote=True)
            m = html.escape(str(r.get("model_id") or "—"), quote=True)
            c = int(r.get("calls") or 0)
            i_tok = int(r.get("in_tok") or 0)
            o_tok = int(r.get("out_tok") or 0)
            cost = float(r.get("cost_usd") or 0.0)
            lines.append(
                f"{RLM}• <code>{p}/{m}</code> — {c}× | {i_tok:,}→{o_tok:,} | ${cost:.5f}"
            )
    else:
        lines.append(f"\n{RLM}<i>هنوز مصرفی ثبت نشده است.</i>")
    return "\n".join(lines)
