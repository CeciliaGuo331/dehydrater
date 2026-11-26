import math
from pathlib import Path

import av
import numpy as np
import pytest

from dehydrater.adapters.audio_pyav import PyAVAudioExtractor
from dehydrater.ports import NotAMediaFileError


def _write_tone(path: Path, seconds: float, codec: str = "aac", rate: int = 44_100) -> None:
    """生成一段立体声正弦波，容器由扩展名决定，模拟课堂录像或录音的音轨。"""
    t = np.arange(int(seconds * rate)) / rate
    wave = (0.3 * np.sin(2 * math.pi * 440 * t)).astype(np.float32)
    with av.open(path, "w") as container:
        stream = container.add_stream(codec, rate=rate, layout="stereo")
        assert isinstance(stream, av.AudioStream)
        frame = av.AudioFrame.from_ndarray(np.stack([wave, wave]), format="fltp", layout="stereo")
        frame.sample_rate = rate
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)


@pytest.mark.parametrize(
    ("name", "codec"),
    [("lecture.mp4", "aac"), ("lecture.m4a", "aac"), ("lecture.wav", "pcm_s16le")],
)
def test_extracts_mono_16k_mp3(tmp_path: Path, name: str, codec: str) -> None:
    recording = tmp_path / name
    _write_tone(recording, seconds=2.0, codec=codec)
    dest = tmp_path / "out" / "audio.mp3"

    extracted = PyAVAudioExtractor().extract(recording, dest)

    assert extracted.duration == pytest.approx(2.0, abs=0.1)
    with av.open(dest) as result:
        stream = result.streams.audio[0]
        assert result.format.name == "mp3"
        assert stream.codec_context.channels == 1
        assert stream.codec_context.sample_rate == 16_000


def test_probe_reads_duration(tmp_path: Path) -> None:
    recording = tmp_path / "lecture.m4a"
    _write_tone(recording, seconds=3.0)

    assert PyAVAudioExtractor().probe(recording).duration == pytest.approx(3.0, abs=0.1)


def test_probe_rejects_non_media_file(tmp_path: Path) -> None:
    document = tmp_path / "notes.txt"
    document.write_text("不是音频")

    with pytest.raises(NotAMediaFileError):
        PyAVAudioExtractor().probe(document)


def _extracted_with_gap(tmp_path: Path) -> Path:
    """3 秒声音、1 秒静音、2 秒声音，先经 extract 转成送识别用的 MP3。"""
    rate = 44_100
    t = np.arange(6 * rate) / rate
    wave = (0.3 * np.sin(2 * math.pi * 440 * t)).astype(np.float32)
    wave[3 * rate : 4 * rate] = 0
    recording = tmp_path / "gap.wav"
    with av.open(recording, "w") as container:
        stream = container.add_stream("pcm_s16le", rate=rate, layout="mono")
        assert isinstance(stream, av.AudioStream)
        frame = av.AudioFrame.from_ndarray(wave.reshape(1, -1), format="fltp", layout="mono")
        frame.sample_rate = rate
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    audio = tmp_path / "audio.mp3"
    PyAVAudioExtractor().extract(recording, audio)
    return audio


def test_energy_profile_shows_the_gap(tmp_path: Path) -> None:
    audio = _extracted_with_gap(tmp_path)

    energy = PyAVAudioExtractor().energy_profile(audio, frame_seconds=0.1)

    assert len(energy) == pytest.approx(60, abs=2)
    assert max(energy[32:38]) < 1e-4 < min(energy[5:25])


def test_cut_writes_contiguous_pieces(tmp_path: Path) -> None:
    audio = _extracted_with_gap(tmp_path)

    pieces = PyAVAudioExtractor().cut(audio, [3.5], tmp_path / "pieces")

    assert [p.path.name for p in pieces] == ["part1.mp3", "part2.mp3"]
    assert pieces[0].offset == 0
    assert pieces[0].duration == pytest.approx(3.5, abs=0.01)
    assert pieces[1].offset == pytest.approx(3.5, abs=0.01)
    assert pieces[0].duration + pieces[1].duration == pytest.approx(6.0, abs=0.1)
    for piece in pieces:
        with av.open(piece.path) as result:
            assert result.streams.audio[0].codec_context.sample_rate == 16_000
            assert (result.duration or 0) / av.time_base == pytest.approx(piece.duration, abs=0.1)
