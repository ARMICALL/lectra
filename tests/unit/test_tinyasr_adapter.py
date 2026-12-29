import pytest

from lectra.asr.tinyasr_adapter import TinyASRError, parse_tinyasr_json


def test_parses_valid_tinyasr_json_contract():
    raw = b"""
    {
      "schema_version": "1.0",
      "ok": true,
      "engine": {
        "name": "tinyasr-cli",
        "tinyasr_rev": "c2e03f26442ab2e4b9e14c3919a85eede2f86d84",
        "asr_pack": "en-fa.tzf",
        "vad": "silero_vad.onnx",
        "para_enabled": true,
        "lid_enabled": true,
        "threads": 4
      },
      "audio": {"sample_rate": 16000, "channels": 1, "duration_sec": 12.5, "speech_sec": 10.2},
      "language": {
        "detected": "fa",
        "confidence": 0.94,
        "candidates": [{"code": "fa", "score": 0.94}, {"code": "en", "score": 0.06}]
      },
      "stats": {"processing_ms": 800, "rtf": 0.064, "word_count": 3, "segment_count": 1, "peak_rss_mb": 98.4},
      "text": "\u0633\u0644\u0627\u0645 \u062f\u0646\u06cc\u0627 Gradient",
      "segments": [
        {
          "id": 0,
          "paragraph_id": 0,
          "start_sec": 0.5,
          "end_sec": 2.4,
          "lang": "fa",
          "text": "\u0633\u0644\u0627\u0645 \u062f\u0646\u06cc\u0627 Gradient",
          "words": [
            {"text": "\u0633\u0644\u0627\u0645", "start_sec": 0.5, "end_sec": 1.0},
            {"text": "\u062f\u0646\u06cc\u0627", "start_sec": 1.1, "end_sec": 1.6},
            {"text": "Gradient", "start_sec": 1.7, "end_sec": 2.4}
          ]
        }
      ]
    }
    """
    result = parse_tinyasr_json(raw)
    assert result.detected_lang == "fa"
    assert result.duration_sec == 12.5
    assert result.word_count == 3
    assert result.segments[0].words[2].text == "Gradient"


def test_raises_typed_error_on_error_payload():
    raw = b'{"schema_version":"1.0","ok":false,"error":{"code":"INVALID_WAV_FORMAT","message":"bad wav","retryable":false}}'
    with pytest.raises(TinyASRError) as exc:
        parse_tinyasr_json(raw)
    assert exc.value.code == "INVALID_WAV_FORMAT"
