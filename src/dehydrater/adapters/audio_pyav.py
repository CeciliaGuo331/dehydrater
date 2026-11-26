import logging
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path

import av
import numpy as np
from av.error import FFmpegError

from dehydrater.domain.base import Seconds
from dehydrater.ports import (
    AudioPiece,
    ExtractedAudio,
    Fingerprint,
    MediaInfo,
    NotAMediaFileError,
)

logger = logging.getLogger(__name__)

_SAMPLE_RATE = 16_000
_BIT_RATE = 32_000
_CODEC = "libmp3lame"
_FORMAT = "mp3"


class PyAVAudioExtractor:
    """把录像或录音的音轨统一转成 16kHz 单声道 MP3。90 分钟约 22MB，足够语音识别使用。

    选 MP3 是因为各家 ASR 普遍支持，火山极速版和方舟都不接受 Opus。
    """

    def fingerprint(self) -> Fingerprint:
        return {"codec": _CODEC, "sample_rate": _SAMPLE_RATE, "bit_rate": _BIT_RATE}

    def probe(self, recording: Path) -> MediaInfo:
        try:
            with av.open(recording) as container:
                if not container.streams.audio:
                    raise NotAMediaFileError(f"{recording.name} 中没有音轨")
                duration = (container.duration or 0) / av.time_base
                created = container.metadata.get("creation_time")
        except FFmpegError as error:
            raise NotAMediaFileError(f"{recording.name} 不是可识别的音视频文件") from error
        return MediaInfo(duration=duration, recorded_at=_parse_time(created))

    def extract(self, recording: Path, dest: Path) -> ExtractedAudio:
        dest.parent.mkdir(parents=True, exist_ok=True)
        samples = 0
        with av.open(recording) as source, av.open(dest, "w", format=_FORMAT) as sink:
            if not source.streams.audio:
                raise NotAMediaFileError(f"{recording.name} 中没有音轨")
            encoder = sink.add_stream(_CODEC, rate=_SAMPLE_RATE, layout="mono")
            encoder.bit_rate = _BIT_RATE
            resampler = av.AudioResampler(format="s16p", layout="mono", rate=_SAMPLE_RATE)

            def encode(frame: av.AudioFrame | None) -> None:
                for packet in encoder.encode(frame):
                    sink.mux(packet)

            for frame in source.decode(source.streams.audio[0]):
                for resampled in resampler.resample(frame):
                    samples += resampled.samples
                    encode(resampled)
            for resampled in resampler.resample(None):
                samples += resampled.samples
                encode(resampled)
            encode(None)
        logger.info(
            "提取音频：%s → %s，时长 %.0f 秒，%.1f MB",
            recording.name,
            dest,
            samples / _SAMPLE_RATE,
            dest.stat().st_size / 1e6,
        )
        return ExtractedAudio(duration=samples / _SAMPLE_RATE)

    def energy_profile(self, audio: Path, frame_seconds: Seconds) -> list[float]:
        frame = round(frame_seconds * _SAMPLE_RATE)
        energy: list[float] = []
        carry = np.zeros(0, dtype=np.float32)
        for samples in _decode_mono(audio):
            carry = np.concatenate([carry, samples])
            whole = len(carry) // frame * frame
            if whole:
                blocks = carry[:whole].reshape(-1, frame)
                energy.extend(np.mean(blocks * blocks, axis=1).tolist())
                carry = carry[whole:]
        if len(carry):
            energy.append(float(np.mean(carry * carry)))
        return energy

    def cut(self, audio: Path, cuts: Sequence[Seconds], dest_dir: Path) -> list[AudioPiece]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        boundaries = [round(cut * _SAMPLE_RATE) for cut in cuts]
        pieces: list[AudioPiece] = []
        writer: _Mp3Writer | None = None
        position = 0
        piece_start = 0

        def finish() -> None:
            assert writer is not None
            writer.close()
            pieces.append(
                AudioPiece(
                    path=writer.path,
                    offset=piece_start / _SAMPLE_RATE,
                    duration=(position - piece_start) / _SAMPLE_RATE,
                )
            )

        for samples in _decode_mono(audio):
            offset = 0
            while offset < len(samples):
                if writer is None:
                    writer = _Mp3Writer(dest_dir / f"part{len(pieces) + 1}.mp3")
                    piece_start = position
                boundary = boundaries[len(pieces)] if len(pieces) < len(boundaries) else None
                take = len(samples) - offset
                if boundary is not None:
                    take = min(take, boundary - position)
                writer.write(samples[offset : offset + take])
                offset += take
                position += take
                if boundary is not None and position >= boundary:
                    finish()
                    writer = None
        if writer is not None:
            finish()
        for piece in pieces:
            logger.info(
                "切段：%s，起点 %.1f 秒，时长 %.1f 秒，%.1f MB",
                piece.path.name,
                piece.offset,
                piece.duration,
                piece.path.stat().st_size / 1e6,
            )
        return pieces


class _Mp3Writer:
    """与 extract 相同的编码参数，逐块写入单声道 float32 样本。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._container = av.open(path, "w", format=_FORMAT)
        self._stream = self._container.add_stream(_CODEC, rate=_SAMPLE_RATE, layout="mono")
        self._stream.bit_rate = _BIT_RATE
        self._written = 0

    def write(self, samples: np.ndarray) -> None:
        if not len(samples):
            return
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="fltp", layout="mono")
        frame.sample_rate = _SAMPLE_RATE
        frame.pts = self._written
        self._written += len(samples)
        self._encode(frame)

    def close(self) -> None:
        self._encode(None)
        self._container.close()

    def _encode(self, frame: av.AudioFrame | None) -> None:
        for packet in self._stream.encode(frame):
            self._container.mux(packet)


def _decode_mono(audio: Path) -> Iterator[np.ndarray]:
    """把音频解码成 16kHz 单声道 float32 样本，按块依次给出。"""
    resampler = av.AudioResampler(format="fltp", layout="mono", rate=_SAMPLE_RATE)
    with av.open(audio) as container:
        for frame in container.decode(container.streams.audio[0]):
            for resampled in resampler.resample(frame):
                yield resampled.to_ndarray()[0]
        for resampled in resampler.resample(None):
            yield resampled.to_ndarray()[0]


def _parse_time(value: str | None) -> datetime | None:
    """元数据中的时间形如 2026-09-30T02:15:00.000000Z。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
