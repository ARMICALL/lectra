import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from lectra.export.pdf_exporter import build_pdf_payload, render_pdf_with_typst


def test_build_pdf_payload_never_emits_none_and_keeps_injection_literal():
    malicious = '#read("/app/.env") #eval("1+1") [bold] $x^2$ @ref'
    payload = build_pdf_payload(
        title=malicious,
        kind_label="نکات کلیدی",
        meta_line=None,
        summary=malicious,
        sections=[{"timestamp": "00:00:10", "heading": malicious, "bullets": [malicious]}],
        questions=None,
        terms=None,
        paragraphs=None,
    )
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "null" not in serialized
    assert payload["title"] == malicious
    assert payload["summary"] == malicious


@pytest.mark.asyncio
async def test_render_pdf_with_typst_uses_json_file_and_sandboxed_flags(tmp_path: Path):
    template = tmp_path / "lecture_pdf.typ"
    template.write_text('#let data = json("data.json")\n#data.title', encoding="utf-8")
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    typst_bin = tmp_path / "typst"
    typst_bin.write_text("", encoding="utf-8")

    malicious = '#read("/app/.env")'
    payload = build_pdf_payload(title=malicious, kind_label="خلاصه", summary=malicious)

    captured_cmd: list[str] = []
    captured_typ_content: list[str] = []
    captured_json_content: list[str] = []

    async def fake_exec(*cmd, **kwargs):
        captured_cmd.extend(str(c) for c in cmd)
        root_idx = cmd.index("--root") + 1
        sandbox = Path(cmd[root_idx])
        captured_typ_content.append((sandbox / "lecture_pdf.typ").read_text(encoding="utf-8"))
        captured_json_content.append((sandbox / "data.json").read_text(encoding="utf-8"))
        (sandbox / "out.pdf").write_bytes(b"%PDF-1.7 fake")
        proc = AsyncMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        pdf_bytes = await render_pdf_with_typst(
            payload,
            typst_bin=typst_bin,
            template_path=template,
            fonts_dir=fonts,
        )

    assert pdf_bytes.startswith(b"%PDF-")
    assert "--root" in captured_cmd
    assert "--ignore-system-fonts" in captured_cmd
    # Critical security assertion: untrusted text is ONLY inside data.json, NEVER inside lecture_pdf.typ!
    assert '#read("/app/.env")' not in captured_typ_content[0]
    assert '#read(\\"/app/.env\\")' in captured_json_content[0]
