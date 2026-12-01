"""一次性工作区迁移：把 v0.1 / v0.2 的单录音格式转换成多录音格式（录音编号为 1）。

迁移在刷新源产物之前运行，以便保留未改动过的旧缓存（尤其是昂贵的语音转写结果）。
"""

import hashlib
import json
import logging
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import tomli_w

from dehydrater.domain.base import DomainModel
from dehydrater.domain.lecture import AudioFile, AudioSet, Lecture
from dehydrater.domain.notes import LectureNotes, Outline
from dehydrater.domain.transcript import Transcript
from dehydrater.pipeline.artifacts import (
    AUDIO,
    DEHYDRATED_TRANSCRIPT,
    LECTURE,
    NOTES,
    OUTLINE,
    RAW_TRANSCRIPT,
    ArtifactKey,
)
from dehydrater.pipeline.cache import StageMeta, compute_cache_key, is_fresh, load_meta, save_meta
from dehydrater.pipeline.memo import JsonMemo
from dehydrater.pipeline.stage import Stage
from dehydrater.pipeline.stages.extract_audio import track_cache_material
from dehydrater.pipeline.stages.transcribe import whole_transcript_material
from dehydrater.pipeline.workspace import ArtifactStore, Workspace
from dehydrater.ports import TokenUsage

logger = logging.getLogger(__name__)

_RENDER_STAGES = frozenset({"render_raw", "render_dehydrated", "render_notes"})

type JsonObject = dict[str, Any]


def migrate_workspace(workspace: Workspace, stages: Sequence[Stage]) -> bool:
    """若工作区仍为旧的单录音格式，则就地迁移为多录音格式，返回是否执行了迁移。"""
    store = ArtifactStore(workspace)
    if not _needs_migration(workspace, store):
        return False

    # 在改动任何产物文件前，先按旧格式检查各阶段是否仍然有效
    fresh_metas: dict[str, StageMeta] = {}
    for stage in stages:
        meta = load_meta(workspace.stage_meta_path(stage.name))
        old_key = _legacy_cache_key(stage, store)
        if meta is not None and old_key is not None and is_fresh(meta, old_key, stage, store):
            fresh_metas[stage.name] = meta

    source_name = _source_recording_name(workspace, store)
    _migrate_manifest(workspace)
    _migrate_lecture_artifact(store)
    _migrate_audio_artifact(store, source_name)
    _migrate_transcript_artifact(store, RAW_TRANSCRIPT)
    _migrate_transcript_artifact(store, DEHYDRATED_TRANSCRIPT)
    _migrate_outline_artifact(store)
    _migrate_notes_artifact(store)
    _migrate_transcribe_memos(workspace)

    # 迁移后的产物摘要已变；把原本有效的阶段元数据更新到新摘要，避免重新转写和重跑
    for stage in stages:
        if (meta := fresh_metas.get(stage.name)) is None:
            continue
        new_key = compute_cache_key(stage, store)
        if new_key is None:
            continue
        save_meta(
            workspace.stage_meta_path(stage.name),
            cache_key=new_key,
            stage=stage,
            store=store,
            elapsed_seconds=meta.elapsed_seconds,
            usage=TokenUsage(meta.prompt_tokens, meta.completion_tokens),
            audio_seconds=meta.audio_seconds,
        )

    _seed_per_file_caches(workspace, store, stages, fresh_metas)
    logger.info("已将工作区 %s 从单录音格式迁移为多录音格式", workspace.root)
    return True


def _needs_migration(workspace: Workspace, store: ArtifactStore) -> bool:
    if workspace.manifest_path.exists():
        with workspace.manifest_path.open("rb") as f:
            raw = tomllib.load(f)
        if "recording" in raw and "recordings" not in raw:
            return True

    if (data := _read_json(store, LECTURE)) is not None and "recording" in data:
        return True
    if (data := _read_json(store, AUDIO)) is not None and "files" not in data:
        return True
    for key in (RAW_TRANSCRIPT, DEHYDRATED_TRANSCRIPT):
        if _has_legacy_transcript(_read_json(store, key)):
            return True
    if _has_legacy_outline(_read_json(store, OUTLINE)):
        return True
    if _has_legacy_notes(_read_json(store, NOTES)):
        return True
    transcripts_dir = workspace.files_dir("transcribe") / "transcripts"
    if transcripts_dir.is_dir():
        for path in transcripts_dir.glob("*.json"):
            stored = _as_object(json.loads(path.read_bytes()))
            if stored is not None and _has_legacy_transcript(_as_object(stored.get("value"))):
                return True
    return False


def _legacy_cache_key(stage: Stage, store: ArtifactStore) -> str | None:
    """按 v0.1/v0.2 的阶段输入计算旧缓存键（渲染阶段过去不依赖 AUDIO）。"""
    inputs = (
        tuple(key for key in stage.inputs if key is not AUDIO)
        if stage.name in _RENDER_STAGES
        else stage.inputs
    )
    input_digests: dict[str, str] = {}
    for key in inputs:
        digest = store.digest(key)
        if digest is None:
            return None
        input_digests[key.name] = digest
    material = {
        "stage": stage.name,
        "version": stage.version,
        "fingerprint": dict(stage.fingerprint()),
        "inputs": input_digests,
    }
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _source_recording_name(workspace: Workspace, store: ArtifactStore) -> str:
    if (data := _read_json(store, LECTURE)) is not None:
        if (rec := _as_object(data.get("recording"))) is not None and isinstance(
            rec_path := rec.get("path"), str
        ):
            return Path(rec_path).name
        if (
            (recs := _as_list(data.get("recordings")))
            and (first := _as_object(recs[0])) is not None
            and isinstance(first_path := first.get("path"), str)
        ):
            return Path(first_path).name
    if workspace.manifest_path.exists():
        with workspace.manifest_path.open("rb") as f:
            manifest = tomllib.load(f)
        if isinstance(rec_path := manifest.get("recording"), str):
            return Path(rec_path).name
        if (rec_paths := _as_list(manifest.get("recordings"))) and isinstance(rec_paths[0], str):
            return Path(rec_paths[0]).name
    return "audio.mp3"


def _migrate_manifest(workspace: Workspace) -> None:
    if not workspace.manifest_path.exists():
        return
    with workspace.manifest_path.open("rb") as f:
        raw: JsonObject = tomllib.load(f)
    if "recording" in raw and "recordings" not in raw:
        recording = raw.pop("recording")
        raw["recordings"] = [recording]
        workspace.manifest_path.write_text(tomli_w.dumps(raw), encoding="utf-8")


def _migrate_lecture_artifact(store: ArtifactStore) -> None:
    data = _read_json(store, LECTURE)
    if data is None or "recording" not in data:
        return
    recording = data.pop("recording")
    data["recordings"] = [recording]
    store.write(LECTURE, Lecture.model_validate(data))


def _migrate_audio_artifact(store: ArtifactStore, source_name: str) -> None:
    data = _read_json(store, AUDIO)
    if data is None or "files" in data:
        return
    audio_file = AudioFile(
        source=source_name,
        path=Path(data["path"]),
        sha256=str(data["sha256"]),
        duration=float(data["duration"]),
    )
    store.write(AUDIO, AudioSet(files=[audio_file]))


def _migrate_transcript_artifact(store: ArtifactStore, key: ArtifactKey[Transcript]) -> None:
    data = _read_json(store, key)
    if data is None or not _has_legacy_transcript(data):
        return
    _convert_transcript_dict(data)
    store.write(key, Transcript.model_validate(data))


def _migrate_outline_artifact(store: ArtifactStore) -> None:
    data = _read_json(store, OUTLINE)
    if data is None or not _has_legacy_outline(data):
        return
    for item in _as_list(data.get("notices")):
        if (notice := _as_object(item)) is not None and _is_number(at := notice.get("at")):
            notice["at"] = _as_moment(at)
    store.write(OUTLINE, Outline.model_validate(data))


def _migrate_notes_artifact(store: ArtifactStore) -> None:
    data = _read_json(store, NOTES)
    if data is None or not _has_legacy_notes(data):
        return
    for item in _as_list(data.get("chapters")):
        if (chapter := _as_object(item)) is not None and _is_number(start := chapter.get("start")):
            chapter["start"] = _as_moment(start)
    for item in _as_list(data.get("notices")):
        if (notice := _as_object(item)) is not None and _is_number(at := notice.get("at")):
            notice["at"] = _as_moment(at)
    store.write(NOTES, LectureNotes.model_validate(data))


def _migrate_transcribe_memos(workspace: Workspace) -> None:
    transcripts_dir = workspace.files_dir("transcribe") / "transcripts"
    if not transcripts_dir.is_dir():
        return
    for path in transcripts_dir.glob("*.json"):
        stored = _as_object(json.loads(path.read_bytes()))
        if stored is None:
            continue
        value = _as_object(stored.get("value"))
        if value is not None and _has_legacy_transcript(value):
            _convert_transcript_dict(value)
            path.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")


def _seed_per_file_caches(
    workspace: Workspace,
    store: ArtifactStore,
    stages: Sequence[Stage],
    fresh_metas: dict[str, StageMeta],
) -> None:
    """把旧的单文件结果写入单文件缓存：以后往这节课追加第二个录音时，第一个录音不必重做。"""
    stage_by_name = {stage.name: stage for stage in stages}
    if (
        "extract_audio" in fresh_metas
        and (extract := stage_by_name.get("extract_audio")) is not None
        and store.exists(LECTURE)
        and store.exists(AUDIO)
    ):
        lecture = store.read(LECTURE)
        audio_set = store.read(AUDIO)
        if len(lecture.recordings) == 1 and len(audio_set.files) == 1:
            source = lecture.recordings[0]
            recording = workspace.resolve(source.path)
            material = track_cache_material(extract.fingerprint(), recording, source)
            JsonMemo(workspace.files_dir("extract_audio") / "tracks").put(
                material, audio_set.files[0]
            )

    if (
        "transcribe" in fresh_metas
        and (transcribe := stage_by_name.get("transcribe")) is not None
        and store.exists(AUDIO)
        and store.exists(RAW_TRANSCRIPT)
    ):
        audio_set = store.read(AUDIO)
        if len(audio_set.files) == 1:
            material = whole_transcript_material(
                transcribe.fingerprint(), audio_set.files[0].sha256
            )
            JsonMemo(workspace.files_dir("transcribe") / "transcripts").put(
                material, store.read(RAW_TRANSCRIPT)
            )


def _read_json(store: ArtifactStore, key: ArtifactKey[DomainModel]) -> JsonObject | None:
    path = store.path_of(key)
    if not path.exists():
        return None
    return _as_object(json.loads(path.read_bytes()))


def _as_object(value: object) -> JsonObject | None:
    return cast(JsonObject, value) if isinstance(value, dict) else None


def _as_list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _as_moment(seconds: object) -> JsonObject:
    assert isinstance(seconds, int | float)
    return {"recording": 1, "at": float(seconds)}


def _has_legacy_transcript(data: JsonObject | None) -> bool:
    if data is None:
        return False
    return any(
        (seg := _as_object(item)) is not None
        and (_is_number(seg.get("start")) or _is_number(seg.get("end")))
        for item in _as_list(data.get("segments"))
    )


def _convert_transcript_dict(data: JsonObject) -> None:
    for item in _as_list(data.get("segments")):
        if (segment := _as_object(item)) is None:
            continue
        if _is_number(start := segment.get("start")):
            segment["start"] = _as_moment(start)
        if _is_number(end := segment.get("end")):
            segment["end"] = _as_moment(end)


def _has_legacy_outline(data: JsonObject | None) -> bool:
    if data is None:
        return False
    return any(
        (notice := _as_object(item)) is not None and _is_number(notice.get("at"))
        for item in _as_list(data.get("notices"))
    )


def _has_legacy_notes(data: JsonObject | None) -> bool:
    if data is None:
        return False
    legacy_chapter = any(
        (chapter := _as_object(item)) is not None and _is_number(chapter.get("start"))
        for item in _as_list(data.get("chapters"))
    )
    legacy_notice = any(
        (notice := _as_object(item)) is not None and _is_number(notice.get("at"))
        for item in _as_list(data.get("notices"))
    )
    return legacy_chapter or legacy_notice
