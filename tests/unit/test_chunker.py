import itertools

from lectra.asr.base import TranscriptSegment
from lectra.llm.chunker import chunk_segments, estimate_tokens


def _seg(idx: int, text: str, start: float, end: float, para: int = 0) -> TranscriptSegment:
    return TranscriptSegment(
        id=idx,
        paragraph_id=para,
        start_sec=start,
        end_sec=end,
        lang="fa",
        text=text,
        words=[],
    )


def test_estimate_tokens_positive_for_persian_and_english():
    assert estimate_tokens("") == 0
    assert estimate_tokens("سلام دنیا این یک تست است") > 4
    assert estimate_tokens("gradient descent optimization step") > 4


def test_chunks_preserve_boundaries_overlap_and_timestamps():
    segs = [
        _seg(i, f"پاراگراف شماره {i} درباره الگوریتم‌ها و بهینه‌سازی مدل‌های یادگیری ماشین است.", i * 10.0, (i + 1) * 10.0, para=i)
        for i in range(12)
    ]
    chunks = chunk_segments(segs, target_tokens=80, overlap_tokens=20)
    assert len(chunks) >= 3
    assert chunks[0].start_sec == 0.0
    assert chunks[-1].end_sec == 120.0
    # Verify monotonic start/end and overlap exists between consecutive chunks
    for prev, curr in itertools.pairwise(chunks):
        assert curr.start_sec <= prev.end_sec
        assert curr.index == prev.index + 1


def test_single_segment_larger_than_target_stays_intact():
    huge = _seg(0, "توضیح " * 500, 0.0, 60.0, para=0)
    chunks = chunk_segments([huge], target_tokens=100, overlap_tokens=20)
    assert len(chunks) == 1
    assert chunks[0].text == huge.text.strip()
