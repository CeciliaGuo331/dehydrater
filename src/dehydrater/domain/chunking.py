from collections.abc import Sequence

from dehydrater.domain.transcript import TranscriptSegment


def chunk_segments(segments: Sequence[TranscriptSegment], max_chars: int) -> list[range]:
    """按字数把分句切成若干块，只在分句边界和不同录音的边界切开。返回每块对应的下标区间。

    单个分句超过 max_chars 时独占一块，不会被截断。
    """
    chunks: list[range] = []
    start = 0
    size = 0
    current_recording: int | None = None
    for index, segment in enumerate(segments):
        recording_changed = (
            current_recording is not None and segment.start.recording != current_recording
        )
        if size and (recording_changed or size + len(segment.text) > max_chars):
            chunks.append(range(start, index))
            start, size = index, 0
        current_recording = segment.start.recording
        size += len(segment.text)
    if start < len(segments):
        chunks.append(range(start, len(segments)))
    return chunks
