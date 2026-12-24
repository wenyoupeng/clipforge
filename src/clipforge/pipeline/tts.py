import asyncio
import shutil
from pathlib import Path

import httpx

from clipforge.config import get_settings
from clipforge.pipeline.common import media_duration, run_command
from clipforge.schemas import Line, Storyboard, dump_storyboard, load_storyboard


def _mock_tts(text: str, target: Path, line_index: int) -> None:
    duration = max(1.2, len(text) * 0.12)
    frequency = 330 + (line_index % 5) * 45
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration={duration:.3f}:sample_rate=44100",
            "-filter:a",
            "volume=0.22,aformat=channel_layouts=stereo",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(target),
        ]
    )


async def _edge_tts_async(text: str, target: Path, voice: str) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice, rate="+12%")
    await communicate.save(str(target))


def _edge_tts(text: str, target: Path) -> None:
    settings = get_settings()
    asyncio.run(_edge_tts_async(text, target, settings.tts_voice))


def _openai_tts(text: str, target: Path) -> None:
    settings = get_settings()
    base_url = settings.tts_base_url.rstrip("/")
    api_key = settings.tts_api_key
    if not api_key and base_url == settings.llm_base_url.rstrip("/"):
        api_key = settings.llm_api_key
    if not api_key:
        raise ValueError(
            "TTS_PROVIDER=openai_tts 需要配置 TTS_API_KEY;仅同网关时可复用 LLM_API_KEY"
        )
    response = httpx.post(
        f"{base_url}/audio/speech",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "tts-1", "voice": settings.tts_voice, "input": text},
        timeout=120,
        trust_env=False,
    )
    response.raise_for_status()
    target.write_bytes(response.content)


def _dashscope_tts(text: str, target: Path) -> None:
    settings = get_settings()
    if not settings.dashscope_api_key:
        raise ValueError("TTS_PROVIDER=dashscope_cosyvoice 需要配置 DASHSCOPE_API_KEY")
    try:
        import dashscope
        from dashscope.audio.tts_v2 import SpeechSynthesizer
    except ImportError as exc:
        raise ValueError("请先安装可选依赖:pip install 'clipforge[dashscope]'") from exc

    dashscope.api_key = settings.dashscope_api_key
    synthesizer = SpeechSynthesizer(model="cosyvoice-v1", voice=settings.tts_voice)
    audio = synthesizer.call(text)
    if not isinstance(audio, bytes):
        raise ValueError("dashscope_cosyvoice 未返回音频字节")
    target.write_bytes(audio)


def synthesize_text(text: str, target: Path, line_index: int = 1) -> None:
    settings = get_settings()
    target.parent.mkdir(parents=True, exist_ok=True)
    if settings.tts_provider == "mock":
        _mock_tts(text, target, line_index)
    elif settings.tts_provider == "edge_tts":
        _edge_tts(text, target)
    elif settings.tts_provider == "openai_tts":
        _openai_tts(text, target)
    elif settings.tts_provider == "dashscope_cosyvoice":
        _dashscope_tts(text, target)
    else:
        raise ValueError(f"未知 TTS_PROVIDER: {settings.tts_provider}")


def trim_silence(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-af",
        "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.06,"
        "areverse,"
        "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.06,"
        "areverse",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        str(target),
    ]
    try:
        run_command(command)
    except RuntimeError:
        shutil.copyfile(source, target)


def synthesize_line(job_dir: Path, line: Line, line_index: int) -> Line:
    audio_dir = job_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    raw_path = audio_dir / f"{line.id}.raw.mp3"
    final_path = audio_dir / f"{line.id}.mp3"
    trimmed_path = audio_dir / f"{line.id}.trimmed.mp3"
    synthesize_text(line.text, raw_path, line_index)
    trim_silence(raw_path, trimmed_path)
    trimmed_path.replace(final_path)
    raw_path.unlink(missing_ok=True)
    return line.model_copy(
        update={
            "audio_path": f"audio/{line.id}.mp3",
            "audio_duration": round(media_duration(final_path), 3),
        }
    )


def tts_job(job_id: str) -> Storyboard:
    job_dir = get_settings().jobs_dir / job_id
    storyboard_path = job_dir / "storyboard.json"
    storyboard = load_storyboard(storyboard_path)
    updated: list[Line] = []
    original_lines = list(storyboard.lines)
    for index, line in enumerate(original_lines, start=1):
        audio_exists = (
            line.audio_path is not None
            and line.audio_duration is not None
            and (job_dir / line.audio_path).exists()
        )
        updated_line = line if audio_exists else synthesize_line(job_dir, line, index)
        updated.append(updated_line)
        partial_lines = updated + original_lines[index:]
        dump_storyboard(storyboard_path, storyboard.model_copy(update={"lines": partial_lines}))

    result = storyboard.model_copy(update={"lines": updated})
    dump_storyboard(storyboard_path, result)
    return result


def regenerate_single_line_tts(job_id: str, line_id: str, new_text: str) -> Line:
    job_dir = get_settings().jobs_dir / job_id
    storyboard_path = job_dir / "storyboard.json"
    storyboard = load_storyboard(storyboard_path)
    lines = list(storyboard.lines)
    index = next((i for i, line in enumerate(lines) if line.id == line_id), None)
    if index is None:
        raise KeyError(f"line not found: {line_id}")
    replacement = lines[index].model_copy(update={"text": new_text})
    lines[index] = synthesize_line(job_dir, replacement, index + 1)
    dump_storyboard(storyboard_path, storyboard.model_copy(update={"lines": lines}))
    return lines[index]
