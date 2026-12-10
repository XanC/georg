# SPDX-License-Identifier: AGPL-3.0-only
import math
from typing import Any

import pytest

from georg.core.contracts import BoundaryDetector
from georg.core.errors import ConfigError, ModuleError
from georg.core.types import (
    AudioSegment,
    SegmentLabel,
    TimeRange,
    Transcript,
    TranscriptSegment,
    TranscriptWord,
)
from georg.modules.processors.detect.llm import (
    LlmBoundaryDetector,
    build_outline,
    parse_times,
)

MIN = 60_000
S = 1_000


def build(spec: list[tuple[SegmentLabel, float]]) -> list[AudioSegment]:
    out = []
    pos = 0
    for label, minutes in spec:
        end = pos + round(minutes * MIN)
        out.append(AudioSegment(range=TimeRange(start_ms=pos, end_ms=end), label=label))
        pos = end
    return out


def words(start_s: float, end_s: float, text: str = "words") -> TranscriptSegment:
    return TranscriptSegment(
        text=text,
        range=TimeRange(start_ms=round(start_s * S), end_ms=round(end_s * S)),
        avg_logprob=math.log(0.9),
        words=(
            TranscriptWord(
                text=text,
                range=TimeRange(start_ms=round(start_s * S), end_ms=round(start_s * S) + 400),
                probability=0.9,
            ),
        ),
    )


def transcript(*segs: tuple[float, float]) -> Transcript:
    return Transcript(
        language="en",
        provider="fake",
        segments=tuple(words(a, b) for a, b in segs),
    )


class FakeLlama:
    """Replies with the queued texts in order; records every call."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def create_chat_completion(self, messages: Any, **kwargs: Any) -> Any:
        self.calls.append({"messages": messages, "kwargs": kwargs})
        text = self.replies.pop(0) if self.replies else "no answer"
        return {"choices": [{"message": {"content": text}}]}

    def close(self) -> None:
        pass


def factory(model: FakeLlama) -> Any:
    return lambda options: model


def detector(model: FakeLlama) -> LlmBoundaryDetector:
    return LlmBoundaryDetector({"context_size": 2048}, model_factory=factory(model))


def test_contract() -> None:
    det = detector(FakeLlama("32:00 50:00"))
    assert isinstance(det, BoundaryDetector)
    assert det.version.startswith("llm-")


def test_invalid_options() -> None:
    with pytest.raises(ConfigError):
        LlmBoundaryDetector({"outline_interval_ms": "x"})


def test_parse_times() -> None:
    assert parse_times("15:00 26:30") == (900_000, 1_590_000)
    assert parse_times("The sermon runs 15:00 26:30 exactly.") == (900_000, 1_590_000)
    assert parse_times("1:15:00 1:26:30") == (4_500_000, 5_190_000)
    assert parse_times("no times here") is None
    assert parse_times("26:30 15:00") is None


def test_outline() -> None:
    tr = transcript((5.0, 6.0), (65.0, 66.0))
    lines = build_outline(tr, 120_000, 30_000, 8).splitlines()
    assert lines[0].startswith("0:00 words")
    assert lines[1] == "0:30 —"
    assert lines[2].startswith("1:00 words")
    assert lines[3] == "1:30 —"


def test_detect_uses_model_answer() -> None:
    """The sermon comes from the model's times, refined to the transcript edges."""
    spec = [
        ("silence", 3),
        ("music", 6),
        ("speech", 3),
        ("music", 5),
        ("speech", 10),
        ("music", 3),
        ("speech", 18),  # sermon 30:00-48:00
        ("music", 4),
        ("speech", 10),
        ("music", 8),
    ]
    segs = build(spec)
    tr = transcript((30 * 60 + 5, 30 * 60 + 6), (47 * 60 + 55, 48 * 60))
    det = detector(FakeLlama("30:00 47:30"))
    p = det.detect(segs, 70 * MIN, tr)
    b = p.boundaries
    assert abs(b.sermon_start_ms - 30 * MIN) < 30 * S
    assert abs(b.sermon_end_ms - 48 * MIN) < 60 * S
    assert p.confidence > 0.5
    assert "model answer" in p.explanation


def test_unparseable_reply_retries_then_falls_back() -> None:
    spec = [("music", 5), ("speech", 30), ("music", 5)]
    segs = build(spec)
    tr = transcript((6 * 60, 6 * 60 + 1), (30 * 60, 30 * 60 + 1))
    model = FakeLlama("I cannot tell", "still nothing")
    det = detector(model)
    p = det.detect(segs, 42 * MIN, tr)
    assert len(model.calls) == 2
    assert "Fell back" in p.explanation
    assert p.confidence <= 0.5


def test_no_transcript_falls_back() -> None:
    segs = build([("music", 5), ("speech", 30), ("music", 5)])
    det = detector(FakeLlama("10:00 30:00"))
    p = det.detect(segs, 42 * MIN, None)
    assert "Fell back" in p.explanation


def test_implausible_length_falls_back() -> None:
    spec = [("music", 5), ("speech", 60), ("music", 5)]
    segs = build(spec)
    tr = transcript((6 * 60, 6 * 60 + 1), (64 * 60, 64 * 60 + 1))
    det = detector(FakeLlama("5:00 65:00"))  # a 60-minute "sermon"
    p = det.detect(segs, 70 * MIN, tr)
    assert "implausibly long" in p.explanation
    assert "Fell back" in p.explanation


def test_transcript_only_refinement() -> None:
    """Without classifier segments the edges come from transcript words."""
    stream = tuple((905.0 + i * 2.0, 906.0 + i * 2.0) for i in range(350))
    tr = transcript(*stream)
    det = detector(FakeLlama("15:00 26:30"))
    p = det.detect([], 3_600_000, tr)
    b = p.boundaries
    assert b.sermon_start_ms == pytest.approx(905_000, abs=2_000)
    assert b.sermon_end_ms == pytest.approx(1_604_400, abs=2_000)
    assert "transcript words only" in p.explanation


def test_release_without_model() -> None:
    det = detector(FakeLlama("1:00 2:00"))
    det.release()


def test_outline_spreads_wordless_segments() -> None:
    """A hosted transcript without word times still fills later intervals."""
    tr = Transcript(
        language="en",
        provider="fake",
        segments=(
            TranscriptSegment(
                text=" ".join(f"w{i}" for i in range(60)),
                range=TimeRange(start_ms=0, end_ms=120_000),
            ),
        ),
    )
    lines = build_outline(tr, 120_000, 30_000, 8).splitlines()
    assert lines[0].startswith("0:00 w0")
    assert lines[2].startswith("1:00 w30")
    assert lines[3] != "1:30 —"


def test_model_failure_falls_back() -> None:
    class FailingLlama:
        def create_chat_completion(self, messages: Any, **kwargs: Any) -> Any:
            raise ValueError("context too small")

        def close(self) -> None:
            pass

    segs = build([("music", 5), ("speech", 30), ("music", 5)])
    tr = transcript((6 * 60, 6 * 60 + 1))
    det = LlmBoundaryDetector({"context_size": 2048}, model_factory=lambda o: FailingLlama())
    p = det.detect(segs, 42 * MIN, tr)
    assert "Fell back" in p.explanation
    assert "model failed" in p.explanation


def test_times_outside_service_fall_back() -> None:
    segs = build([("music", 5), ("speech", 30), ("music", 5)])
    tr = transcript((6 * 60, 6 * 60 + 1))
    det = detector(FakeLlama("100:00 120:00"))
    p = det.detect(segs, 42 * MIN, tr)
    assert "outside the service" in p.explanation
    assert "Fell back" in p.explanation


def test_retryable_model_failure_propagates() -> None:
    """A retryable error (e.g. a failed model download) is not swallowed."""

    class RetryableLlama:
        def create_chat_completion(self, messages: Any, **kwargs: Any) -> Any:
            raise ModuleError("download failed", retryable=True)

        def close(self) -> None:
            pass

    segs = build([("music", 5), ("speech", 30), ("music", 5)])
    tr = transcript((6 * 60, 6 * 60 + 1))
    det = LlmBoundaryDetector({"context_size": 2048}, model_factory=lambda o: RetryableLlama())
    with pytest.raises(ModuleError):
        det.detect(segs, 42 * MIN, tr)
