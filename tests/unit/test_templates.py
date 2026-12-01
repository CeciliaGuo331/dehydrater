from datetime import date
from pathlib import Path

from dehydrater.domain.lecture import AudioFile, Lecture, SourceFile
from dehydrater.domain.notes import LectureNotes, NoteChapter, Notice, Term
from dehydrater.domain.timecode import Moment
from dehydrater.domain.transcript import Transcript, TranscriptSegment
from dehydrater.pipeline.templating import TemplateSet

_SINGLE_LECTURE = Lecture(
    title="进程调度",
    date=date(2026, 9, 30),
    recordings=[SourceFile(path=Path("r.mp3"), size=1, mtime_ns=1)],
    slides=[],
)
_SINGLE_RECORDINGS = [AudioFile(source="r.mp3", path=Path("a.mp3"), sha256="x", duration=1000)]

_MULTI_LECTURE = Lecture(
    title="进程调度",
    date=date(2026, 9, 30),
    recordings=[
        SourceFile(path=Path("上半节.mp4"), size=1, mtime_ns=1),
        SourceFile(path=Path("下半节.mp4"), size=1, mtime_ns=1),
    ],
    slides=[],
)
_MULTI_RECORDINGS = [
    AudioFile(source="上半节.mp4", path=Path("a.mp3"), sha256="x", duration=3130),
    AudioFile(source="下半节.mp4", path=Path("b.mp3"), sha256="y", duration=2915),
]


def test_transcript_lines_carry_timecodes() -> None:
    transcript = Transcript(
        segments=[TranscriptSegment(start=Moment(at=754), end=Moment(at=760), text="讲 TLB。")]
    )

    text = TemplateSet("templates").render(
        "dehydrated.md.j2",
        lecture=_SINGLE_LECTURE,
        recordings=_SINGLE_RECORDINGS,
        transcript=transcript,
    )

    assert text.startswith("# 进程调度 · 脱水逐字稿")
    assert "录音 1 =" not in text
    assert "`12:34` 讲 TLB。" in text


def test_notes_render_chapters_with_pages_and_start_time() -> None:
    notes = LectureNotes(
        overview="概览",
        chapters=[
            NoteChapter(
                title="FCFS", slides="调度.pdf 第 3–5 页", start=Moment(at=65), body="正文"
            ),
            NoteChapter(title="答疑", slides=None, start=None, body="问答"),
        ],
        key_terms=[Term(term="FCFS", explanation="先来先服务")],
        notices=[Notice(text="周五交作业", at=Moment(at=5))],
    )

    text = TemplateSet("templates").render(
        "notes.md.j2", lecture=_SINGLE_LECTURE, recordings=_SINGLE_RECORDINGS, notes=notes
    )

    assert "录音 1 =" not in text
    assert "- `00:05` 周五交作业" in text
    assert "## 1. FCFS" in text
    assert "> 课件 调度.pdf 第 3–5 页 · 讲解从 `01:05` 开始" in text
    assert "## 2. 答疑\n\n问答" in text
    assert "| FCFS | 先来先服务 |" in text


def test_multi_recording_outputs_include_legend_and_recording_prefix() -> None:
    templates = TemplateSet("templates")
    legend = "录音 1 = 上半节.mp4（52:10），录音 2 = 下半节.mp4（48:35）"
    transcript = Transcript(
        segments=[
            TranscriptSegment(
                start=Moment(recording=1, at=65), end=Moment(recording=1, at=70), text="上半节"
            ),
            TranscriptSegment(
                start=Moment(recording=2, at=683), end=Moment(recording=2, at=690), text="下半节"
            ),
        ]
    )

    raw = templates.render(
        "raw.md.j2", lecture=_MULTI_LECTURE, recordings=_MULTI_RECORDINGS, transcript=transcript
    )
    dehydrated = templates.render(
        "dehydrated.md.j2",
        lecture=_MULTI_LECTURE,
        recordings=_MULTI_RECORDINGS,
        transcript=transcript,
    )
    notes = templates.render(
        "notes.md.j2",
        lecture=_MULTI_LECTURE,
        recordings=_MULTI_RECORDINGS,
        notes=LectureNotes(
            overview="概览",
            chapters=[
                NoteChapter(
                    title="下半节", slides=None, start=Moment(recording=2, at=683), body="正文"
                )
            ],
            key_terms=[],
            notices=[Notice(text="作业", at=Moment(recording=2, at=10))],
        ),
    )

    for text in (raw, dehydrated, notes):
        assert legend in text
    assert "`1 - 01:05` 上半节" in raw
    assert "`2 - 11:23` 下半节" in dehydrated
    assert "- `2 - 00:10` 作业" in notes
    assert "讲解从 `2 - 11:23` 开始" in notes


def test_prompt_digest_changes_with_template() -> None:
    prompts = TemplateSet("prompts")
    assert prompts.digest("dehydrate.system.j2") != prompts.digest("notes.system.j2")
