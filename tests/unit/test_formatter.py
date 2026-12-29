from lectra.export.formatter import (
    export_srt,
    export_timestamped_txt,
    format_html_summary,
    split_html_message,
    utf16_len,
)


def test_format_html_summary_escapes_html_and_respects_4096_utf16():
    payload = {
        "title_fa": "درس <script>alert(1)</script> & الگوریتم",
        "executive_summary_fa": "خلاصه طولانی " * 600,
        "sections": [
            {"timestamp": "00:01:00", "heading": "<b>بخش</b>", "bullets": ["نکته & مهم"] * 20}
        ],
        "technical_terms": [{"term": "Big-O", "fa": "مرتبه زمانی", "note": "تحلیل"}],
    }
    html_msg = format_html_summary(payload, detected_lang="fa", duration_sec=600.0)
    assert "<script>" not in html_msg
    assert "&lt;script&gt;" in html_msg
    assert utf16_len(html_msg) <= 4096
    assert "\u200f" in html_msg


def test_split_html_message_handles_emoji_utf16_surrogates():
    long_text = "\n".join([f"خط شماره {i} 📘 نکته درسی" for i in range(400)])
    parts = split_html_message(long_text, max_utf16=4096)
    assert len(parts) >= 2
    for part in parts:
        assert utf16_len(part) <= 4096


def test_export_srt_and_timestamped_txt():
    segments = [
        {"id": 0, "start_sec": 1.25, "end_sec": 4.5, "text": "سلام به همه دانشجویان."},
        {"id": 1, "start_sec": 3661.75, "end_sec": 3665.0, "text": "مبحث بعدی درباره گراف است."},
    ]
    srt = export_srt(segments).decode("utf-8")
    assert "00:00:01,250 --> 00:00:04,500" in srt
    assert "01:01:01,750 --> 01:01:05,000" in srt
    assert "سلام به همه دانشجویان." in srt

    ts_txt = export_timestamped_txt(segments).decode("utf-8")
    assert "[00:00:01] سلام به همه دانشجویان." in ts_txt
    assert "[01:01:01] مبحث بعدی درباره گراف است." in ts_txt
