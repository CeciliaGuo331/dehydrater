"""旧工作区（v0.1 / v0.2 单录音格式）一次性迁移测试。"""

import hashlib
import json
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import tomli_w

from dehydrater.domain.timecode import Moment
from dehydrater.domain.transcript import Transcript, TranscriptSegment
from dehydrater.pipeline.artifacts import (
    AUDIO,
    DEHYDRATED_TRANSCRIPT,
    NOTES,
    OUTLINE,
    RAW_TRANSCRIPT,
)
from dehydrater.pipeline.cache import StageMeta, load_meta
from dehydrater.pipeline.lecture import LecturePipeline
from dehydrater.pipeline.migrate import migrate_workspace
from dehydrater.pipeline.runner import StageState
from dehydrater.pipeline.stage import Stage
from dehydrater.pipeline.stages.dehydrate import DehydrateStage
from dehydrater.pipeline.stages.extract_audio import ExtractAudioStage
from dehydrater.pipeline.stages.ingest_slides import IngestSlidesStage
from dehydrater.pipeline.stages.outline import OutlineStage
from dehydrater.pipeline.stages.render import (
    RenderDehydratedStage,
    RenderNotesStage,
    RenderRawStage,
)
from dehydrater.pipeline.stages.transcribe import TranscribeStage
from dehydrater.pipeline.stages.write_notes import WriteNotesStage
from dehydrater.pipeline.templating import TemplateSet
from dehydrater.pipeline.workspace import ArtifactStore, Workspace, sha256_of
from dehydrater.ports import (
    AudioPiece,
    ExtractedAudio,
    Fingerprint,
    MediaInfo,
    TranscriptionHints,
)

from ..fakes import ScriptedChat


class _CountingExtractor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def fingerprint(self) -> Fingerprint:
        return {"extractor": "fake"}

    def probe(self, recording: Path) -> MediaInfo:
        return MediaInfo(duration=60.0, recorded_at=None)

    def extract(self, recording: Path, dest: Path) -> ExtractedAudio:
        self.calls.append(recording.name)
        dest.write_bytes(recording.read_bytes())
        return ExtractedAudio(duration=60.0)


class _CountingTranscriber:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def fingerprint(self) -> Fingerprint:
        return {"asr": "fake"}

    async def verify(self) -> None:
        pass

    def max_duration(self) -> float | None:
        return None

    async def transcribe(self, audio: Path, hints: TranscriptionHints) -> Transcript:
        self.calls.append(audio.name)
        return Transcript(
            segments=[TranscriptSegment(start=Moment(at=3.0), end=Moment(at=4.0), text="新增")]
        )


class _DummySplitter:
    def energy_profile(self, audio: Path, frame_seconds: float) -> list[float]:
        return []

    def cut(self, audio: Path, cuts: Sequence[float], dest_dir: Path) -> list[AudioPiece]:
        return []


class _DummySlides:
    def fingerprint(self) -> Fingerprint:
        return {"slides": "fake"}

    def read(self, pdf: Path) -> list[str]:
        return []


def _legacy_key(stage: Stage, store: ArtifactStore, input_names: Sequence[str]) -> str:
    digests = {
        name: sha256_of(store._dir / f"{name}.json")  # pyright: ignore[reportPrivateUsage]
        for name in input_names
    }
    material = {
        "stage": stage.name,
        "version": stage.version,
        "fingerprint": dict(stage.fingerprint()),
        "inputs": digests,
    }
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _create_legacy_workspace(tmp_path: Path, stages: Sequence[Stage]) -> tuple[Workspace, Path]:
    recording = tmp_path / "第3讲.mp4"
    recording.write_bytes(b"recording-1")
    stat = recording.stat()

    root = tmp_path / "out"
    root.mkdir()
    (root / "lecture.toml").write_text(
        tomli_w.dumps(
            {
                "title": "进程调度",
                "date": date(2026, 9, 30),
                "recording": str(recording),
                "slides": [],
            }
        ),
        encoding="utf-8",
    )

    workspace = Workspace(root)
    audio_mp3 = workspace.cache_dir / "audio.mp3"
    audio_mp3.parent.mkdir(parents=True, exist_ok=True)
    audio_mp3.write_bytes(b"extracted-mp3-1")
    audio_sha = sha256_of(audio_mp3)

    artifacts = workspace.cache_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    def write_raw_artifact(name: str, payload: object) -> str:
        path = artifacts / f"{name}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return sha256_of(path)

    write_raw_artifact(
        "lecture",
        {
            "title": "进程调度",
            "date": "2026-09-30",
            "recording": {
                "path": str(recording),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            },
            "slides": [],
        },
    )
    audio_digest = write_raw_artifact(
        "audio",
        {"path": "cache/audio.mp3", "sha256": audio_sha, "duration": 1200.0},
    )
    deck_digest = write_raw_artifact("deck", {"pages": []})
    raw_digest = write_raw_artifact(
        "raw_transcript",
        {"segments": [{"start": 1.0, "end": 5.0, "text": "大家好"}]},
    )
    dehydrated_digest = write_raw_artifact(
        "dehydrated_transcript",
        {"segments": [{"start": 1.0, "end": 5.0, "text": "开场"}]},
    )
    outline_digest = write_raw_artifact(
        "outline",
        {
            "overview": "概览",
            "chapters": [
                {
                    "title": "开场",
                    "pages": None,
                    "paragraphs": [{"first": 0, "last": 0}],
                }
            ],
            "key_terms": [],
            "notices": [{"text": "交作业", "at": 1.0}],
        },
    )
    notes_digest = write_raw_artifact(
        "notes",
        {
            "overview": "概览",
            "chapters": [{"title": "开场", "slides": None, "start": 1.0, "body": "正文`▶ 00:01`"}],
            "key_terms": [],
            "notices": [{"text": "交作业", "at": 1.0}],
        },
    )

    # 旧版切段缓存（v0.2）
    memo_dir = workspace.files_dir("transcribe") / "transcripts"
    memo_dir.mkdir(parents=True, exist_ok=True)
    (memo_dir / "piece.json").write_text(
        json.dumps(
            {
                "value": {"segments": [{"start": 0.5, "end": 1.5, "text": "旧段"}]},
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = ArtifactStore(workspace)
    legacy_specs: dict[str, tuple[tuple[str, ...], dict[str, str], float, int, int, float]] = {
        "extract_audio": (("lecture",), {"audio": audio_digest}, 5.0, 0, 0, 0.0),
        "ingest_slides": (("lecture",), {"deck": deck_digest}, 0.1, 0, 0, 0.0),
        "transcribe": (("audio",), {"raw_transcript": raw_digest}, 120.0, 0, 0, 1200.0),
        "render_raw": (("lecture", "raw_transcript"), {}, 0.1, 0, 0, 0.0),
        "dehydrate": (
            ("raw_transcript",),
            {"dehydrated_transcript": dehydrated_digest},
            10.0,
            100,
            20,
            0.0,
        ),
        "render_dehydrated": (("lecture", "dehydrated_transcript"), {}, 0.1, 0, 0, 0.0),
        "outline": (
            ("lecture", "deck", "dehydrated_transcript"),
            {"outline": outline_digest},
            15.0,
            200,
            40,
            0.0,
        ),
        "write_notes": (
            ("lecture", "deck", "dehydrated_transcript", "outline"),
            {"notes": notes_digest},
            20.0,
            300,
            60,
            0.0,
        ),
        "render_notes": (("lecture", "notes"), {}, 0.1, 0, 0, 0.0),
    }
    for stage in stages:
        inputs, outputs, elapsed, prompt, completion, audio_sec = legacy_specs[stage.name]
        meta = StageMeta(
            cache_key=_legacy_key(stage, store, inputs),
            output_digests=outputs,
            elapsed_seconds=elapsed,
            prompt_tokens=prompt,
            completion_tokens=completion,
            audio_seconds=audio_sec,
        )
        meta_path = workspace.stage_meta_path(stage.name)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")

    return workspace, recording


def _build_stages() -> tuple[list[Stage], _CountingExtractor, _CountingTranscriber, ScriptedChat]:
    extractor = _CountingExtractor()
    transcriber = _CountingTranscriber()
    chat = ScriptedChat()  # 没有任何预设回复：如果误触发了 LLM 调用就会抛 IndexError
    prompts = TemplateSet("prompts")
    templates = TemplateSet("templates")
    stages: list[Stage] = [
        ExtractAudioStage(extractor),
        IngestSlidesStage(_DummySlides()),
        TranscribeStage(transcriber, _DummySplitter()),
        RenderRawStage(templates),
        DehydrateStage(chat, prompts),
        RenderDehydratedStage(templates),
        OutlineStage(chat, prompts),
        WriteNotesStage(chat, prompts),
        RenderNotesStage(templates),
    ]
    return stages, extractor, transcriber, chat


async def test_legacy_workspace_migrates_without_rerunning_cached_stages(tmp_path: Path) -> None:
    stages, extractor, transcriber, chat = _build_stages()
    workspace, _ = _create_legacy_workspace(tmp_path, stages)
    pipeline = LecturePipeline(workspace, stages)

    statuses = pipeline.status()

    assert all(status.state == StageState.FRESH for status in statuses)
    transcribe_meta = load_meta(workspace.stage_meta_path("transcribe"))
    assert transcribe_meta is not None
    assert transcribe_meta.audio_seconds == 1200.0
    assert transcribe_meta.elapsed_seconds == 120.0

    # 二次迁移应当是空操作
    assert migrate_workspace(workspace, stages) is False

    # 校验迁移后的产物内容
    store = ArtifactStore(workspace)
    assert store.read(AUDIO).files[0].source == "第3讲.mp4"
    assert store.read(RAW_TRANSCRIPT).segments[0].start == Moment(recording=1, at=1.0)
    assert store.read(DEHYDRATED_TRANSCRIPT).segments[0].start == Moment(recording=1, at=1.0)
    assert store.read(OUTLINE).notices[0].at == Moment(recording=1, at=1.0)
    assert store.read(NOTES).chapters[0].start == Moment(recording=1, at=1.0)

    # 校验旧版分块 memo 也被迁移
    memo_data = json.loads(
        (workspace.files_dir("transcribe") / "transcripts" / "piece.json").read_bytes()
    )
    assert memo_data["value"]["segments"][0]["start"] == {"recording": 1, "at": 0.5}

    # 重新运行完整流水线：只执行渲染，不重新提取、转写或调用大模型
    await pipeline.run()
    assert extractor.calls == []
    assert transcriber.calls == []
    assert chat.calls == []
    assert (workspace.root / "notes.md").exists()


async def test_appending_second_recording_after_migration_reuses_first_recording(
    tmp_path: Path,
) -> None:
    stages, extractor, transcriber, _ = _build_stages()
    workspace, recording1 = _create_legacy_workspace(tmp_path, stages)
    recording2 = tmp_path / "第3讲-下半节.mp4"
    recording2.write_bytes(b"recording-2")

    # 模拟用户往旧工作区追加第二个录音
    Workspace.prepare(
        workspace.root,
        title="进程调度",
        lecture_date=date(2026, 9, 30),
        recordings=[recording1, recording2],
    )
    pipeline = LecturePipeline(workspace, stages)
    await pipeline.run(until="render_raw")

    # 第一个录音复用迁移时预热的单文件缓存，只提取并识别新增的第二个录音
    assert extractor.calls == ["第3讲-下半节.mp4"]
    assert len(transcriber.calls) == 1
    segments = ArtifactStore(workspace).read(RAW_TRANSCRIPT).segments
    assert [(s.start.recording, s.text) for s in segments] == [(1, "大家好"), (2, "新增")]
    raw_md = (workspace.root / "raw.md").read_text(encoding="utf-8")
    assert "录音 1 = 第3讲.mp4（20:00），录音 2 = 第3讲-下半节.mp4（01:00）" in raw_md
    assert "`1 - 00:01` 大家好" in raw_md
    assert "`2 - 00:03` 新增" in raw_md
