# SPDX-License-Identifier: AGPL-3.0-only
"""`BoundaryDetector` that asks a local llama.cpp chat model where the sermon is.

The detector shows the model a condensed outline of the whole-service transcript — one
line every `outline_interval_ms` with the opening words of that interval — and asks it
to pick the sermon's start and end without any positional assumption. The exact edges
are then refined from classifier speech segments (or transcript words when no classifier
segments exist) in a window around the model's answer. Service boundaries come only
from classifier activity.

Sanity checks: if the model's answer is unparseable, or the refined sermon is
implausibly short or long or contains music, the sermon proposal is the longest
continuous speech run with confidence zero. That placeholder makes no positional
assumption; its explanation tells the reviewer to check the edges.
"""

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from string import Template
from typing import Any

from pydantic import Field, ValidationError

from georg.core.errors import ConfigError, ModuleError
from georg.core.types import (
    AudioSegment,
    BoundaryProposal,
    SegmentLabel,
    ServiceBoundaries,
    Transcript,
)
from georg.modules.processors.format.llama_cpp import (
    LlamaLike,
    LlamaModelOptions,
    release_shared_model,
    reserve_context,
    shared_model,
)

TYPE_NAME = "llm"
_REVISION = 2
_NO_THINK = "/no_think"
_TIMES = re.compile(r"(\d+):(\d\d)(?::(\d\d))?\s+(\d+):(\d\d)(?::(\d\d))?")
_PENALTY_MUSIC_INSIDE = 0.8


class LlmDetectorOptions(LlamaModelOptions):
    """Tunables for the outline detector; times are milliseconds."""

    context_size: int = Field(default=8192, ge=1024)
    """A whole-service outline is longer than the formatter's chunks."""
    temperature: float = 0.0
    retry_temperature: float = 0.3
    """Used for the single retry of an unparseable reply."""
    seed: int = 0
    outline_interval_ms: int = Field(default=30_000, gt=0)
    outline_words: int = Field(default=12, gt=0)
    """Opening words shown per interval."""
    max_gap_ms: int = Field(default=45_000, gt=0)
    """Speech gaps up to this long are pauses inside the sermon, not its edges."""
    back_walk_ms: int = 8 * 60_000
    """How far before the model's answer the start walk may reach."""
    forward_walk_ms: int = 15 * 60_000
    """How far after the model's answer the end walk may reach."""
    min_sermon_ms: int = 5 * 60_000
    max_sermon_ms: int = 45 * 60_000
    max_music_fraction: float = 0.05
    """More music than this inside the refined sermon means it isn't the sermon."""
    prompt_version: str = "v1"
    prompt_file: Path | None = None


_MIN = 60_000
_LONG_RECORDING_MS = 150 * _MIN
_QUIET_WINDOW_MS = 10 * _MIN
_QUIET_WINDOW_MAX_ACTIVE_FRACTION = 0.05
_START_SEARCH_BEFORE_MS = 10 * _MIN
_START_SEARCH_AFTER_MS = 40 * _MIN
_START_SPEECH_CONFIRM_MS = 5_000
_START_SPEECH_RESET_MS = 60_000
_START_MUSIC_CONFIRM_MS = 20_000
_START_MUSIC_RESET_MS = 120_000
_END_SEARCH_BEFORE_MS = 30 * _MIN
_END_SEARCH_AFTER_MS = 20 * _MIN
_END_IGNORE_SHORTER_MS = 1_000
_END_MIN_SEGMENT_MS = 5_000
_END_MUSIC_TAIL_MS = 10_000
_END_SPEECH_TAIL_MS = 2_000
_END_TRAILING_GAP_MS = 30_000
_SERMON_START_PAD_MS = 300
_SERMON_END_PAD_MS = 1_000


@dataclass(frozen=True)
class _Seg:
    start: int
    end: int
    label: SegmentLabel

    @property
    def duration(self) -> int:
        return self.end - self.start


def _fmt(ms: int) -> str:
    seconds, ms_part = divmod(max(ms, 0), 1000)
    hours, rem = divmod(seconds, 3600)
    minutes, sec = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{sec:02d}.{ms_part // 100}"


def _normalize(segments: Iterable[AudioSegment], duration_ms: int) -> list[_Seg]:
    """Sort, clip to the recording, and merge touching segments with the same label."""
    out: list[_Seg] = []
    for seg in sorted(segments, key=lambda s: (s.range.start_ms, s.range.end_ms)):
        start = max(seg.range.start_ms, out[-1].end if out else 0)
        end = min(seg.range.end_ms, duration_ms)
        if end <= start:
            continue
        if out and out[-1].label == seg.label and out[-1].end == start:
            out[-1] = _Seg(out[-1].start, end, seg.label)
        else:
            out.append(_Seg(start, end, seg.label))
    return out


def _clip(segs: Sequence[_Seg], start: int, end: int) -> list[_Seg]:
    return [
        _Seg(max(s.start, start), min(s.end, end), s.label)
        for s in segs
        if s.end > start and s.start < end
    ]


def _coverage(segs: Sequence[_Seg], start: int, end: int) -> dict[SegmentLabel, int]:
    cov: dict[SegmentLabel, int] = {"speech": 0, "music": 0, "noise": 0, "silence": 0}
    covered = 0
    for seg in _clip(segs, start, end):
        cov[seg.label] += seg.duration
        covered += seg.duration
    cov["silence"] += max(end - start - covered, 0)
    return cov


def _first_sustained(
    window: Sequence[_Seg],
    label: SegmentLabel,
    confirm_ms: int,
    reset_ms: int,
    reset_until: int | None,
) -> int | None:
    tentative: int | None = None
    last_seen = 0
    for seg in window:
        if seg.label == label:
            last_seen = seg.end
            if tentative is None:
                tentative = seg.start
            if seg.duration > confirm_ms:
                return tentative
        elif (
            tentative is not None
            and (reset_until is None or seg.start < reset_until)
            and seg.end - last_seen > reset_ms
        ):
            tentative = None
    return tentative


def _approximate_service(
    segs: Sequence[_Seg], duration_ms: int, notes: list[str]
) -> tuple[int, int]:
    """The active service span in a long recording; the whole recording otherwise."""
    if duration_ms < _LONG_RECORDING_MS:
        return 0, duration_ms
    runs: list[tuple[int, int]] = []
    start: int | None = None
    pos = 0
    while pos < duration_ms:
        end = min(pos + _QUIET_WINDOW_MS, duration_ms)
        cov = _coverage(segs, pos, end)
        active = (cov["speech"] + cov["music"]) / (end - pos) >= _QUIET_WINDOW_MAX_ACTIVE_FRACTION
        if active and start is None:
            start = pos
        elif not active and start is not None:
            runs.append((start, pos))
            start = None
        pos = end
    if start is not None:
        runs.append((start, duration_ms))
    if not runs or runs == [(0, duration_ms)]:
        notes.append(
            f"Long recording ({_fmt(duration_ms)}) has no quiet stretches to separate "
            "services; used the whole recording."
        )
        return 0, duration_ms
    chosen = runs[-1]
    notes.append(
        f"Long recording ({_fmt(duration_ms)}): {len(runs)} active stretch(es) found "
        f"with {_QUIET_WINDOW_MS // 1000}s windows; using {_fmt(chosen[0])} to {_fmt(chosen[1])}."
    )
    return chosen


def _service_start(segs: Sequence[_Seg], approx: int, duration_ms: int, notes: list[str]) -> int:
    lo = max(approx - _START_SEARCH_BEFORE_MS, 0)
    hi = min(approx + _START_SEARCH_AFTER_MS, duration_ms)
    window = _clip(segs, lo, hi)
    speech_start = _first_sustained(
        window, "speech", _START_SPEECH_CONFIRM_MS, _START_SPEECH_RESET_MS, None
    )
    music_start = _first_sustained(
        window, "music", _START_MUSIC_CONFIRM_MS, _START_MUSIC_RESET_MS, speech_start
    )
    found = [t for t in (speech_start, music_start) if t is not None]
    if not found:
        notes.append(f"No speech or music near the approximate start {_fmt(approx)}; used it.")
        return approx
    start = min(found)
    kind = "speech" if start == speech_start else "music"
    notes.append(f"Service start {_fmt(start)}: first sustained {kind}.")
    return start


def _service_end(segs: Sequence[_Seg], approx: int, duration_ms: int, notes: list[str]) -> int:
    lo = max(approx - _END_SEARCH_BEFORE_MS, 0)
    hi = min(approx + _END_SEARCH_AFTER_MS, duration_ms)
    candidates = _clip(segs, lo, hi)
    selected: _Seg | None = None
    for seg in reversed(candidates):
        if seg.label != "music" and seg.duration < _END_IGNORE_SHORTER_MS:
            continue
        if seg.label in ("noise", "silence") or seg.duration < _END_MIN_SEGMENT_MS:
            continue
        selected = seg
        break
    if selected is None:
        notes.append(
            f"No substantial speech or music near the approximate end {_fmt(approx)}; used it."
        )
        return approx
    included = [selected]
    current_end = selected.end
    for seg in candidates:
        if (
            seg.start < current_end
            or seg.start > current_end + _END_TRAILING_GAP_MS
            or seg.label not in ("speech", "music")
            or seg.duration < _END_IGNORE_SHORTER_MS
        ):
            continue
        included.append(seg)
        current_end = seg.end
    last = included[-1]
    tail = _END_MUSIC_TAIL_MS if last.label == "music" else _END_SPEECH_TAIL_MS
    end = min(last.end + tail, duration_ms)
    inclusion_note = (
        f"; included {len(included) - 1} trailing speech/music segment(s)"
        if len(included) > 1
        else ""
    )
    notes.append(
        f"Service end {_fmt(end)}: last {last.label} segment plus {tail}ms tail{inclusion_note}."
    )
    return end


def service_span(
    segments: Sequence[AudioSegment], duration_ms: int
) -> tuple[int, int, list[str], list[_Seg]]:
    """Service start/end from classifier activity, plus normalized segments and notes."""
    notes: list[str] = []
    segs = _normalize(segments, duration_ms)
    if not any(seg.label in ("speech", "music") for seg in segs):
        notes.append("No speech or music segments; service is the whole recording.")
        return 0, duration_ms, notes, segs
    approx_start, approx_end = _approximate_service(segs, duration_ms, notes)
    start = _service_start(segs, approx_start, duration_ms, notes)
    end = _service_end(segs, approx_end, duration_ms, notes)
    if end - start < 2:
        notes.append(
            f"Refined service bounds ({_fmt(start)} to {_fmt(end)}) were inconsistent; "
            "used the approximate service."
        )
        start, end = approx_start, approx_end
    start = min(max(start, 0), duration_ms - 2)
    end = min(max(end, start + 2), duration_ms)
    notes.insert(0, f"Service {_fmt(start)} to {_fmt(end)} ({_fmt(end - start)}).")
    return start, end, notes, segs


def longest_speech_run(
    segs: Sequence[_Seg], service_start: int, service_end: int, max_gap_ms: int
) -> tuple[int, int] | None:
    """The longest continuous speech run inside the service, with edge padding."""
    speech = [
        seg
        for seg in segs
        if seg.label == "speech" and seg.end > service_start and seg.start < service_end
    ]
    if not speech:
        return None
    runs: list[tuple[int, int]] = []
    start = max(speech[0].start, service_start)
    end = min(speech[0].end, service_end)
    for seg in speech[1:]:
        seg_start = max(seg.start, service_start)
        seg_end = min(seg.end, service_end)
        if seg_start - end <= max_gap_ms:
            end = max(end, seg_end)
        else:
            runs.append((start, end))
            start, end = seg_start, seg_end
    runs.append((start, end))
    start, end = max(runs, key=lambda run: run[1] - run[0])
    return (
        max(start - _SERMON_START_PAD_MS, service_start),
        min(end + _SERMON_END_PAD_MS, service_end),
    )


def load_prompt(prompt_version: str, prompt_file: Path | None) -> tuple[Template, str]:
    """Load `prompts/detect_<version>.txt` or `prompt_file`; return it and a prompt id."""
    try:
        if prompt_file is not None:
            text = prompt_file.read_text(encoding="utf-8")
            prompt_id = "file-" + hashlib.sha256(text.encode()).hexdigest()[:12]
        else:
            name = f"detect_{prompt_version}.txt"
            text = resources.files(__package__).joinpath("prompts", name).read_text("utf-8")
            prompt_id = prompt_version
    except OSError as exc:
        raise ConfigError(f"detector prompt template not found: {exc}") from exc
    if "$text" not in text:
        raise ConfigError("detector prompt template must contain $text")
    return Template(text), prompt_id


def build_outline(transcript: Transcript, duration_ms: int, interval_ms: int, words: int) -> str:
    """One line per interval: `mm:ss` plus the first `words` opening words, or a dash."""
    bins: dict[int, list[str]] = {}
    for segment in transcript.segments:
        if segment.words:
            for word in segment.words:
                bins.setdefault(word.range.start_ms // interval_ms, []).append(word.text)
        else:
            # Hosted transcripts can arrive as one segment without word times;
            # spread their words over the segment's span or later intervals stay empty.
            tokens = segment.text.split()
            span = max(segment.range.end_ms - segment.range.start_ms, 1)
            for i, token in enumerate(tokens):
                at = segment.range.start_ms + span * i // max(len(tokens), 1)
                bins.setdefault(at // interval_ms, []).append(token)
    lines = []
    pos = 0
    while pos < duration_ms:
        index = pos // interval_ms
        found = bins.get(index, [])
        text = " ".join(found[:words]) if found else "—"
        lines.append(f"{pos // 60_000}:{pos // 1000 % 60:02d} {text}")
        pos += interval_ms
    return "\n".join(lines)


def parse_times(reply: str) -> tuple[int, int] | None:
    """The first `mm:ss mm:ss` (or `h:mm:ss`) pair in the reply, in milliseconds."""
    match = _TIMES.search(reply)
    if match is None:
        return None

    def ms(first: str, second: str, third: str | None) -> int:
        if third is not None:
            return (int(first) * 3600 + int(second) * 60 + int(third)) * 1000
        return (int(first) * 60 + int(second)) * 1000

    start = ms(match.group(1), match.group(2), match.group(3))
    end = ms(match.group(4), match.group(5), match.group(6))
    if end <= start:
        return None
    return start, end


class LlmBoundaryDetector:
    """Module type `llm`: sermon boundaries from a local chat model on the CPU."""

    type_name = TYPE_NAME

    def __init__(
        self,
        options: Mapping[str, Any] | None = None,
        *,
        model_factory: Callable[[LlmDetectorOptions], LlamaLike] | None = None,
    ) -> None:
        try:
            self.options = LlmDetectorOptions.model_validate(dict(options or {}))
        except ValidationError as exc:
            raise ConfigError(f"{TYPE_NAME}: {exc}") from exc
        self._template, prompt_id = load_prompt(
            self.options.prompt_version, self.options.prompt_file
        )
        self._factory = model_factory
        reserve_context(self.options, model_factory)
        o = self.options
        self.version = (
            f"{TYPE_NAME}-r{_REVISION}-{o.model_name}-prompt-{prompt_id}"
            f"-t{o.temperature:g}-s{o.seed}-i{o.outline_interval_ms}-w{o.outline_words}"
        )

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> "LlmBoundaryDetector":
        """Build from a `ModuleConfig.options` table."""
        return cls(options)

    def release(self) -> None:
        """Free the shared model (also used by the formatter) until next use."""
        release_shared_model(self.options, self._factory)

    def detect(
        self,
        segments: Sequence[AudioSegment],
        duration_ms: int,
        transcript: Transcript | None,
    ) -> BoundaryProposal:
        if duration_ms < 2:
            raise ModuleError(f"recording too short to detect boundaries ({duration_ms} ms)")
        service_start, service_end, service_notes, normalized = service_span(segments, duration_ms)
        base = self._base(service_start, service_end, service_notes, duration_ms)
        if transcript is None or not transcript.segments:
            return self._fallback(base, normalized, "No transcript for the outline.")
        o = self.options
        outline = build_outline(transcript, duration_ms, o.outline_interval_ms, o.outline_words)
        try:
            answer = self._ask(outline)
        except ModuleError as exc:
            if exc.retryable:
                raise
            return self._fallback(base, normalized, f"The model failed: {exc}")
        if answer is None:
            return self._fallback(base, normalized, "The model gave no usable sermon times.")
        guess_start, guess_end = answer
        if guess_start >= service_end or guess_end <= service_start:
            return self._fallback(
                base,
                normalized,
                f"The model's times ({_clock(guess_start)} to {_clock(guess_end)}) lie "
                "outside the service.",
            )
        notes: list[str] = []
        if segments:
            start, end, notes, music = self._refine_with_segments(
                segments,
                duration_ms,
                transcript,
                guess_start,
                guess_end,
                service_start,
                service_end,
            )
        else:
            start, end = _refine_with_transcript(transcript, guess_start, guess_end, o)
            music = 0.0
            notes.append("No classifier segments; edges refined from transcript words only.")
        problems = self._sanity(segments, start, end)
        if problems:
            return self._fallback(base, normalized, " ".join(problems))
        explanation = (
            base.explanation
            + f" Sermon picked by the {o.model_name} model from a transcript outline: "
            f"model answer {_clock(guess_start)} to {_clock(guess_end)}, refined to "
            f"{_clock(start)} to {_clock(end)}. " + " ".join(notes)
        )
        confidence = 1.0
        if not segments:
            confidence *= 0.9
        if music > 0.01:
            confidence *= _PENALTY_MUSIC_INSIDE
            explanation += f" Confidence reduced: music covers {music:.1%} of the refined sermon."
        return BoundaryProposal(
            boundaries=base.boundaries.model_copy(
                update={"sermon_start_ms": start, "sermon_end_ms": end}
            ),
            confidence=round(confidence, 3),
            explanation=explanation.strip(),
        )

    def _refine_with_segments(
        self,
        segments: Sequence[AudioSegment],
        duration_ms: int,
        transcript: Transcript,
        guess_start: int,
        guess_end: int,
        service_start: int,
        service_end: int,
    ) -> tuple[int, int, list[str], float]:
        """Exact edges from the continuous speech run the model's answer lies in.

        The sermon is one continuous stretch of preaching: speech segments separated
        only by short pauses. The hymns and liturgy around it break the run with gaps
        much longer than a pause, so walking outward from the answer's midpoint while
        gaps stay short finds the sermon's exact edges — even when the model's times
        are minutes off. Music is not treated specially: hymns are long enough to
        exceed the gap limit on their own, and misclassified organ fragments inside
        the sermon must not break the walk.
        """
        o = self.options
        segs = _normalize(segments, duration_ms)
        speech = sorted((s for s in segs if s.label == "speech"), key=lambda s: s.start)
        if not speech:
            return guess_start, guess_end, ["No speech segments; used the model's times."], 0.0
        mid = (guess_start + guess_end) // 2
        anchor = next((s for s in speech if s.start <= mid <= s.end), None)
        if anchor is None:
            anchor = min(speech, key=lambda s: abs((s.start + s.end) // 2 - mid))
        notes = [
            f"Edges walked outward from the speech at {_clock(anchor.start)}"
            f" over gaps under {o.max_gap_ms // 1000}s."
        ]
        start = anchor.start
        idx = speech.index(anchor)
        while idx > 0:
            prev = speech[idx - 1]
            if start - prev.end > o.max_gap_ms or prev.end < guess_start - o.back_walk_ms:
                break
            start = prev.start
            idx -= 1
        start = max(start - _SERMON_START_PAD_MS, service_start)
        end = anchor.end
        idx = speech.index(anchor)
        while idx < len(speech) - 1:
            nxt = speech[idx + 1]
            if nxt.start - end > o.max_gap_ms or nxt.start > guess_end + o.forward_walk_ms:
                break
            end = nxt.end
            idx += 1
        end = min(end + _SERMON_END_PAD_MS, service_end)
        return start, end, notes, _music_fraction(segs, start, end)

    def _sanity(self, segments: Sequence[AudioSegment], start: int, end: int) -> list[str]:
        """Why the refined sermon is implausible; empty when it is acceptable."""
        o = self.options
        length = end - start
        if length < o.min_sermon_ms:
            return [f"The model's sermon is implausibly short ({_clock(length)})."]
        if length > o.max_sermon_ms:
            return [f"The model's sermon is implausibly long ({_clock(length)})."]
        if segments:
            music = sum(
                min(s.range.end_ms, end) - max(s.range.start_ms, start)
                for s in segments
                if s.label == "music" and s.range.end_ms > start and s.range.start_ms < end
            ) / max(end - start, 1)
            if music > o.max_music_fraction:
                return [f"Music covers {music:.1%} of the model's sermon; it is probably wrong."]
        return []

    def _base(
        self, service_start: int, service_end: int, notes: list[str], duration_ms: int
    ) -> BoundaryProposal:
        sermon_start = service_start
        sermon_end = min(service_start + 1, service_end)
        return BoundaryProposal(
            boundaries=ServiceBoundaries(
                service_start_ms=service_start,
                sermon_start_ms=sermon_start,
                sermon_end_ms=sermon_end,
                service_end_ms=min(service_end, duration_ms),
            ),
            confidence=0.0,
            explanation=" ".join(notes).strip(),
        )

    def _fallback(
        self, base: BoundaryProposal, segs: Sequence[_Seg], reason: str
    ) -> BoundaryProposal:
        service_start = base.boundaries.service_start_ms
        service_end = base.boundaries.service_end_ms
        run = longest_speech_run(segs, service_start, service_end, self.options.max_gap_ms)
        if run is None:
            sermon_start, sermon_end = service_start, min(service_start + 1, service_end)
            detail = "No speech run exists to use as a placeholder sermon."
        else:
            sermon_start, sermon_end = run
            detail = (
                f"The placeholder is the longest continuous speech run "
                f"({_clock(sermon_start)} to {_clock(sermon_end)}, gaps under "
                f"{self.options.max_gap_ms // 1000}s)."
            )
        explanation = (
            base.explanation + " The AI could not find the sermon; the proposed sermon edges are a "
            "placeholder and must be checked by the reviewer. " + detail + f" Reason: {reason}"
        )
        return BoundaryProposal(
            boundaries=base.boundaries.model_copy(
                update={"sermon_start_ms": sermon_start, "sermon_end_ms": sermon_end}
            ),
            confidence=0.0,
            explanation=explanation.strip(),
        )

    def _ask(self, outline: str) -> tuple[int, int] | None:
        o = self.options
        interval = f"{o.outline_interval_ms // 1000}"
        prompt = self._template.safe_substitute(text=outline, interval=interval)
        messages: list[dict[str, str]] = []
        if o.disable_thinking:
            messages.append({"role": "system", "content": _NO_THINK})
        messages.append({"role": "user", "content": prompt})
        max_tokens = 64
        for temperature, seed in (o.temperature, o.seed), (o.retry_temperature, o.seed + 1):
            reply = self._complete(messages, temperature, seed, max_tokens)
            answer = parse_times(reply)
            if answer is not None:
                return answer
        return None

    def _complete(
        self, messages: Sequence[dict[str, str]], temperature: float, seed: int, max_tokens: int
    ) -> str:
        model = shared_model(self.options, self._factory)
        try:
            result = model.create_chat_completion(
                list(messages), temperature=temperature, seed=seed, max_tokens=max_tokens
            )
            content = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModuleError(f"{TYPE_NAME}: unexpected chat response shape") from exc
        except ModuleError:
            raise
        except Exception as exc:
            raise ModuleError(f"{TYPE_NAME}: model failed: {exc}") from exc
        if not isinstance(content, str):
            raise ModuleError(f"{TYPE_NAME}: chat response has no text content")
        think = re.match(r"^\s*<think>.*?</think>", content, re.DOTALL)
        if think:
            content = content[think.end() :]
        return content


def _refine_with_transcript(
    transcript: Transcript, guess_start: int, guess_end: int, o: LlmDetectorOptions
) -> tuple[int, int]:
    """Exact edges from transcript word times alone, when no classifier segments exist.

    The true start lies inside the model's start interval, so it is the first word
    onset at or after the interval start; the end is the last word end before the end
    of the model's end interval. Padded like the classifier-segment edges.
    """
    words = sorted(
        (w.range.start_ms, w.range.end_ms) for segment in transcript.segments for w in segment.words
    )
    if not words:
        words = sorted(
            (s.range.start_ms, s.range.end_ms) for s in transcript.segments if s.text.strip()
        )
    if not words:
        return guess_start, guess_end
    # Same outward walk as the classifier-segment refinement, on word times: the
    # sermon is continuous speech, so gaps longer than a pause end it.
    word_gap_ms = 10_000
    mid = (guess_start + guess_end) // 2
    anchor_idx = next((i for i, w in enumerate(words) if w[0] <= mid <= w[1]), None)
    if anchor_idx is None:
        anchor_idx = min(range(len(words)), key=lambda i: abs(words[i][0] - mid))
    start = words[anchor_idx][0]
    i = anchor_idx
    while i > 0:
        prev = words[i - 1]
        if start - prev[1] > word_gap_ms or prev[1] < guess_start - o.back_walk_ms:
            break
        start = prev[0]
        i -= 1
    previous = [w[1] + 100 for w in words if w[1] <= start]
    floor = max(previous) if previous else 0
    start = max(start - _SERMON_START_PAD_MS, floor)
    end = words[anchor_idx][1]
    i = anchor_idx
    while i < len(words) - 1:
        nxt = words[i + 1]
        if nxt[0] - end > word_gap_ms or nxt[0] > guess_end + o.forward_walk_ms:
            break
        end = nxt[1]
        i += 1
    following = [w[0] - 100 for w in words if w[0] > end]
    cap = min(following) if following else end + _SERMON_END_PAD_MS
    end = max(end, min(end + _SERMON_END_PAD_MS, cap))
    return start, end


def _music_fraction(segs: Sequence[_Seg], start: int, end: int) -> float:
    music = sum(
        min(s.end, end) - max(s.start, start)
        for s in segs
        if s.label == "music" and s.end > start and s.start < end
    )
    return music / max(end - start, 1)


def _clock(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"
