# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Audio and video transcribed on the computer itself.

They only enter the index when the user ticks the `midia` category (opt-in).
Three components downloaded on demand (`components`), only if there is media
to transcribe: `ffmpeg` (LGPL build), `whisper.cpp` (`whisper-cli`) and a
multilingual model (`base`, `small` or `medium`, chosen from the computer).

How each file is transcribed:
- `ffmpeg` extracts the first audio track to a 16 kHz mono WAV in the local
  work folder (never in the output folder, which Drive synchronizes); a
  third-party container never fetches a URL nor reads another file
  (`-protocol_whitelist file`);
- the WAV is cut into chunks of about 5 minutes, at the quietest point near
  the cut (a pause, not the middle of a sentence); each chunk is transcribed
  by `whisper-cli` with automatic language detection and becomes a page,
  which starts with a line `[hh:mm:ss–hh:mm:ss]` (the interval of the chunk
  in the original file). A chunk with no speech produces no page;
- the external process receives a list of arguments (no shell), runs with no
  window, with its outputs in files, one at a time and with a time limit
  proportional to the duration (the whole tree is killed when the limit is
  exceeded or on Stop);
- the progress (chunk already transcribed, bytes and pages of the partial
  file) goes to disk at every chunk, tied to the size and the date of the
  source file and to the model used. On resuming after Stop (or after a
  crash) the partial file is cut at that point and the finished chunks are
  not redone.

The detected language (the one with the most speech time) goes to the log and
to the `file.language` column (written by the conversion, like the language
of any document). A leftover file beside the intermediate
(`<intermediate>.idioma`), where older versions stored the language, is
deleted on transcription.
"""

from __future__ import annotations

import array
import json
import math
import os
import shutil
import subprocess
import sys
import time
import wave
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import components
from . import resumable
from .resumable import Interrupted
from .subprocess_utils import kill_tree, popen_hidden

COMPONENT_FFMPEG = "ffmpeg"
COMPONENT_WHISPER = "whisper-cpp"
MODEL_COMPONENTS = {
    "base": "whisper-model-base",
    "small": "whisper-model-small",
    "medium": "whisper-model-medium",
}
# Names for the notice to the user (what is missing).
DISPLAY_NAMES = {
    COMPONENT_FFMPEG: "ffmpeg",
    COMPONENT_WHISPER: "whisper.cpp",
    **{component: f"Whisper {model}" for model, component in MODEL_COMPONENTS.items()},
}

SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # mono, 16 bits
# Target of each chunk/page and how far the cut may move to find a pause.
CHUNK_SECONDS = 300
PAUSE_SEARCH_SECONDS = 20
PAUSE_FRAME_SECONDS = 0.1
# A remainder shorter than this is not worth a process (and whisper refuses audio < 1 s).
MIN_TAIL_SECONDS = 0.5
# Ceiling on the transcribed audio of a file (24 h of 16 kHz mono WAV = 2.7 GB).
MAX_AUDIO_SECONDS = 24 * 3600
# Ceiling on the text that goes to the intermediate file.
MAX_OUTPUT_BYTES = 256 * 1024 * 1024

# Time limit: the whole file gets 3x the estimate (minimum 10 min); each
# process, at most 6x the estimate of the chunk (minimum 5 min). The audio
# extraction has the minimum of 10 min plus the time to read the file at
# 2 MB/s (a film on Google Drive).
FILE_TIMEOUT_FACTOR = 3
FILE_TIMEOUT_MIN_S = 600
PROCESS_TIMEOUT_FACTOR = 6
PROCESS_TIMEOUT_MIN_S = 300
EXTRACT_TIMEOUT_MIN_S = 600
EXTRACT_READ_BYTES_PER_S = 2 * 1024 * 1024

# How much processing time each second of audio costs (an ESTIMATE, not a
# guarantee: `whisper-cli` on a general-purpose 8-core processor, or on the
# graphics card through Vulkan; it varies with the computer). It only serves
# to warn the user and to compute the time limit.
REALTIME_FACTOR = {
    False: {"base": 0.08, "small": 0.25, "medium": 0.8},  # CPU
    True: {"base": 0.03, "small": 0.08, "medium": 0.2},  # Vulkan
}

# Choice of the model (see `choose_model`).
MIN_GPU_VRAM_MB = 2048
MEDIUM_VRAM_MB = 6144
LOW_RAM_MB = 8192

# Only to delete the leftover of an older version (see the top of the module).
LANGUAGE_SUFFIX = ".idioma"
WORK_WAV = "audio.wav"


class MediaError(Exception):
    """Failure to transcribe. The message carries no content of the file."""


class MediaTimeout(MediaError):
    """A process went past the time limit and was killed. What was already
    transcribed stays on disk (a time limit never throws finished chunks away)."""


class MediaRefused(MediaError):
    """The container is a playlist or a script (HLS, `concat`...), which can
    point to other files: it is not real media and is not read."""


class Postponed(Exception):
    """The run went past the time planned for the file; the progress is
    saved and the file stays in the queue for the next conversion."""


# Only real audio and video containers are read (the list covers every
# extension of the `midia` category: mp3, wav, m4a/mp4/mov/m4v/3gp, aac,
# ogg/opus, flac, wma/wmv, mkv/webm, avi). The rest (playlists, scripts,
# session descriptions, images, text...) is refused: a denylist always loses
# to the next demuxer that fetches other files.
ALLOWED_FORMATS = frozenset({
    "mov", "mp4", "m4a", "3gp", "3g2", "mj2", "matroska", "webm", "mp3", "wav", "ogg", "flac", "aac", "asf", "avi",
    "mpegts", "mpeg",
})
# Refused even when they come in a list with an allowed name (`mov,hls`).
REFUSED_FORMATS = frozenset({"hls", "applehttp", "concat", "ffconcat", "dash", "sdp", "rtsp", "rtp"})
_FORMAT_WHITELIST = ",".join(sorted(ALLOWED_FORMATS))


@dataclass(frozen=True)
class Toolset:
    ffmpeg: Path
    whisper: Path
    model: Path
    model_name: str
    # The installed `whisper-cli` can use the graphics card (it ships the Vulkan backend).
    vulkan: bool


@dataclass
class MediaResult:
    pages: int
    language: str = ""
    duration: float = 0.0
    # `True` when there was no audio track.
    no_audio: bool = False
    # Why it stopped before the end: "duration", "output" or `None`.
    truncated: str | None = None


# --- components and choice of the model --------------------------------------


def has_vulkan(whisper_exe: Path) -> bool:
    """`whisper-cli` loads its backends from DLLs beside it: with the Vulkan
    one there, it uses the graphics card; without it (the build published
    today) it runs on the processor."""
    return any(whisper_exe.parent.glob("ggml-vulkan*.dll"))


def choose_model(ram_mb: int | None, vram_mb: int | None, vulkan: bool) -> str:
    """The model from the computer: `medium` only with a graphics card usable
    through Vulkan and VRAM to spare; `base` with no usable card and little
    RAM; `small` otherwise. With no measurement (`None`/0) the default
    `small` applies."""
    vram = vram_mb or 0
    usable_gpu = vulkan and vram >= MIN_GPU_VRAM_MB
    if usable_gpu and vram >= MEDIUM_VRAM_MB:
        return "medium"
    if not usable_gpu and ram_mb and ram_mb < LOW_RAM_MB:
        return "base"
    return "small"


def _measure_hardware() -> tuple[int, int]:
    """`(total RAM, free VRAM)` in MB, 0 when it cannot be measured: the
    same measurements that choose the Ollama model."""
    try:
        from .hardware import total_memory_mb

        ram = int(total_memory_mb())
    except Exception:
        ram = 0
    try:
        from .gpu_budget import free_vram_mb

        vram = int(free_vram_mb() or 0)
    except Exception:
        vram = 0
    return ram, vram


def _executable(name: str) -> Path | None:
    folder = components.path_of(name)
    component = components.get(name)
    if folder is None or component is None or not component.check:
        return None
    candidate = folder / component.check
    return candidate if candidate.is_file() else None


def tools_present() -> bool:
    """Whether `prepare(download=False)` would find the tools now: ffmpeg,
    whisper.cpp and some installed model. No network and no measuring of the
    machine: the update plan asks this for every media file that was left
    waiting for the components (`update_plan.detect_changes`)."""
    if _executable(COMPONENT_FFMPEG) is None or _executable(COMPONENT_WHISPER) is None:
        return False
    return any(components.path_of(component) is not None for component in MODEL_COMPONENTS.values())


def prepare(should_stop=None, on_download=None) -> tuple[Toolset | None, list[str]]:
    """The three components (downloading what is missing): `(tools, [])` or
    `(None, names of what is missing)`. Never raises; only the chosen model
    is downloaded (a model already installed will do when the chosen one does
    not come). `should_stop` and `on_download` go to `components.ensure`."""
    fetch = {"should_stop": should_stop, "on_download": on_download}
    components.ensure([COMPONENT_FFMPEG, COMPONENT_WHISPER], **fetch)
    ffmpeg = _executable(COMPONENT_FFMPEG)
    whisper = _executable(COMPONENT_WHISPER)
    missing = [DISPLAY_NAMES[name] for name, found in ((COMPONENT_FFMPEG, ffmpeg), (COMPONENT_WHISPER, whisper)) if found is None]
    if whisper is None:
        # Without the binary there is no way to know whether the graphics card
        # will do; the chosen model (the default) enters the list of what is
        # missing.
        return None, missing + [DISPLAY_NAMES[MODEL_COMPONENTS["small"]]]
    vulkan = has_vulkan(whisper)
    ram, vram = _measure_hardware()
    chosen = choose_model(ram, vram, vulkan)
    order = [chosen] + [model for model in MODEL_COMPONENTS if model != chosen]
    model_path = None
    model_name = chosen
    for model in order:
        component = MODEL_COMPONENTS[model]
        if model == chosen:
            components.ensure([component], **fetch)
        path = components.path_of(component)
        if path is not None and path.is_file():
            model_path, model_name = path, model
            break
    if model_path is None:
        missing.append(DISPLAY_NAMES[MODEL_COMPONENTS[chosen]])
    if missing or ffmpeg is None:
        return None, missing
    return Toolset(ffmpeg, whisper, model_path, model_name, vulkan), []


def estimate_seconds(audio_seconds: float, model: str, vulkan: bool) -> float:
    return max(0.0, audio_seconds) * REALTIME_FACTOR[bool(vulkan)].get(model, REALTIME_FACTOR[bool(vulkan)]["small"])


def format_clock(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


# --- process -----------------------------------------------------------------


def _popen(command: list[str], stderr, stdout=subprocess.DEVNULL) -> subprocess.Popen:
    """The only place that creates the process (the test suite swaps it for a
    fake). No shell, no window, no input; standard output is discarded
    (`whisper-cli` would use it to print the transcribed text) and the
    warnings go to the `stderr` file."""
    return popen_hidden(command, new_session=True, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)


class _Process:
    """One process at a time (the CPU and memory of one `whisper-cli` are enough)."""

    def __init__(self, should_stop: Callable[[], bool] | None) -> None:
        self.should_stop = should_stop

    def run(self, command: list[str], timeout: float, log: Path, stdout_to: Path | None = None) -> tuple[int, str]:
        """`(code, end of the log)`. Raises `Interrupted` when Stop is
        requested and `MediaError` when the time runs out."""
        with open(log, "wb") as stream, open(stdout_to or os.devnull, "wb") as out:
            try:
                process = _popen(command, stream, out)
            except OSError as exc:
                raise MediaError(f"não foi possível iniciar {Path(command[0]).name}: {exc.strerror or 'erro'}") from exc
            deadline = time.monotonic() + max(1.0, timeout)
            try:
                while True:
                    try:
                        code = process.wait(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if self.should_stop is not None and self.should_stop():
                        kill_tree(process)
                        raise Interrupted()
                    if time.monotonic() > deadline:
                        kill_tree(process)
                        raise MediaTimeout(
                            f"{Path(command[0]).name} passou do tempo limite ({int(timeout)} s) e foi encerrado"
                        )
            except BaseException:
                kill_tree(process)
                raise
        return code, _log_tail(log)


def _log_tail(log: Path) -> str:
    try:
        return log.read_bytes()[-4096:].decode("utf-8", errors="replace")
    except OSError:
        return ""


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


# --- audio -------------------------------------------------------------------


def ffmpeg_command(ffmpeg: Path, source: Path, target: Path, container: str) -> list[str]:
    return [
        str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        # The container (a playlist, a `concat`) never fetches a URL nor
        # reads another file.
        "-protocol_whitelist", "file",
        # The demuxer is the one the probe checked (not the one ffmpeg would
        # guess on reading the file again) and no other is accepted.
        "-format_whitelist", _FORMAT_WHITELIST, "-f", container,
        "-i", str(source.resolve()),
        # Only the first audio track (if there is one): no video, subtitles or data.
        "-map", "0:a:0?", "-vn", "-sn", "-dn",
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
        "-t", str(MAX_AUDIO_SECONDS), "-f", "wav", str(target),
    ]


def probe_command(tools: Toolset, source: Path) -> list[str]:
    ffprobe = tools.ffmpeg.with_name("ffprobe" + tools.ffmpeg.suffix)
    return [
        str(ffprobe), "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", _FORMAT_WHITELIST,
        "-show_entries", "format=format_name", "-of", "default=noprint_wrappers=1:nokey=1", str(source.resolve()),
    ]


def check_container(tools: Toolset, source: Path, process: _Process, work: Path) -> str:
    """The demuxer of the file, checked against `ALLOWED_FORMATS`
    (`-protocol_whitelist file` would still let a `concat` or HLS read other
    files on the disk). Returns the first allowed name of the ffprobe list,
    which ffmpeg receives in `-f`. Raises `MediaRefused` for what is not
    media and `MediaError` for an unreadable file."""
    result = work / "formato.txt"
    code, log = process.run(
        probe_command(tools, source), PROCESS_TIMEOUT_MIN_S, work / "ffprobe.log", stdout_to=result
    )
    try:
        result_order = [
            item.strip().lower() for item in result.read_text(encoding="utf-8", errors="replace").split(",")
        ]
    except OSError:
        result_order = []
    result.unlink(missing_ok=True)
    result_order = [name for name in result_order if name]
    names = set(result_order)
    if code != 0 or not names:
        # With `-format_whitelist`, a format outside the list also ends up here.
        raise MediaError(f"o ffprobe não conseguiu ler o arquivo ({_last_line(log) or 'arquivo corrompido ou protegido'})")
    allowed = [name for name in result_order if name in ALLOWED_FORMATS]
    if names & REFUSED_FORMATS or not allowed:
        raise MediaRefused("o arquivo não é áudio nem vídeo (lista de reprodução, roteiro ou outro formato)")
    return allowed[0]


def extract_audio(
    tools: Toolset, source: Path, wav: Path, process: _Process, container: str
) -> bool:
    """Writes the WAV of `source`; `False` when the file has no audio track.
    Raises `MediaError` for an unreadable file."""
    partial = wav.with_name(wav.name + ".part")
    partial.unlink(missing_ok=True)
    timeout = EXTRACT_TIMEOUT_MIN_S + source.stat().st_size / EXTRACT_READ_BYTES_PER_S
    code, log = process.run(ffmpeg_command(tools.ffmpeg, source, partial, container), timeout, wav.with_name("ffmpeg.log"))
    if code != 0 and "does not contain any stream" in log.lower():
        # `-map 0:a:0?` leaves the output with no track at all: the file has no audio.
        partial.unlink(missing_ok=True)
        return False
    if code != 0 or not partial.is_file():
        partial.unlink(missing_ok=True)
        raise MediaError(f"o ffmpeg não conseguiu ler o arquivo ({_last_line(log) or 'arquivo corrompido ou protegido'})")
    os.replace(partial, wav)
    return True


def _frames_rms(samples: array.array, frame: int) -> list[float]:
    return [
        math.sqrt(sum(value * value for value in samples[start : start + frame]) / frame)
        for start in range(0, len(samples) - frame + 1, frame)
    ]


def find_cut(reader: wave.Wave_read, target: int, total: int) -> int:
    """The quietest cut point (in samples) near `target`: a pause in the
    speech, not the middle of a sentence. Deterministic (resuming redoes the
    same computation). With no room to search (end of the audio), it is
    `target` itself."""
    span = int(PAUSE_SEARCH_SECONDS * SAMPLE_RATE)
    frame = max(1, int(PAUSE_FRAME_SECONDS * SAMPLE_RATE))
    low, high = max(0, target - span), min(total, target + span)
    if high - low < 2 * frame:
        return min(target, total)
    reader.setpos(low)
    samples = array.array("h")
    samples.frombytes(reader.readframes(high - low))
    if sys.byteorder == "big":
        samples.byteswap()
    levels = _frames_rms(samples, frame)
    if not levels:
        return min(target, total)
    # The quietest; on a tie, the closest to the target.
    best = min(range(len(levels)), key=lambda index: (round(levels[index], 3), abs(low + index * frame - target)))
    return low + best * frame + frame // 2


def write_chunk(reader: wave.Wave_read, start: int, end: int, target: Path) -> None:
    reader.setpos(start)
    with wave.open(str(target), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        remaining = end - start
        while remaining > 0:
            piece = reader.readframes(min(remaining, SAMPLE_RATE * 30))
            if not piece:
                break
            out.writeframes(piece)
            remaining -= len(piece) // 2


# --- whisper -----------------------------------------------------------------


def whisper_command(tools: Toolset, wav: Path, output_base: Path, threads: int) -> list[str]:
    return [
        str(tools.whisper), "-m", str(tools.model), "-f", str(wav), "-l", "auto",
        "-oj", "-of", str(output_base), "-t", str(threads),
    ]


def parse_whisper_json(path: Path) -> tuple[list[tuple[float, float, str]], str]:
    """`([(start, end, text)], language)` from the `whisper-cli` JSON; times
    in seconds, relative to the chunk."""
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        items = data["transcription"]
        language = str(((data.get("result") or {}).get("language")) or "")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MediaError("o whisper.cpp não produziu uma transcrição legível") from exc
    segments: list[tuple[float, float, str]] = []
    for item in items:
        try:
            text = " ".join(str(item["text"]).split())
            offsets = item["offsets"]
            begin, end = float(offsets["from"]) / 1000.0, float(offsets["to"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            continue
        if text and text.upper() != "[BLANK_AUDIO]":
            segments.append((begin, end, text))
    return segments, language


def format_page(start: float, end: float, segments: list[tuple[float, float, str]]) -> str:
    """The page of a chunk: the line `[hh:mm:ss–hh:mm:ss]` and one segment
    per line."""
    header = f"[{format_clock(start)}–{format_clock(end)}]"
    return header + "\n" + "\n".join(text for _begin, _end, text in segments)


def _threads() -> int:
    try:
        from .parallelism import _physical_cores

        return max(1, min(8, int(_physical_cores())))
    except Exception:
        return max(1, min(8, (os.cpu_count() or 2) // 2))


# --- conversion --------------------------------------------------------------

# `on_estimate(info)`: called once, with the audio already extracted and
# before transcribing, with `duration` and `remaining` (seconds of audio),
# `estimate` (seconds of work) and `model`/`vulkan`: the estimate the log shows.
EstimateCallback = Callable[[dict], None]


def transcribe(
    source: Path,
    destination: Path,
    work: Path,
    tools: Toolset,
    should_stop: Callable[[], bool] | None = None,
    on_estimate: EstimateCallback | None = None,
) -> MediaResult:
    """Writes the transcription to `destination`, one page per chunk of about
    5 minutes, separated by `workdir.PAGE_SEPARATOR`.

    Raises `Interrupted` when Stop is requested (what was already written
    stays for the resume) and `MediaError` for a file that is unreadable or
    went past the time limit (in that case the progress is deleted). `work`
    is the local folder of this file (the WAV and the files of each chunk);
    it is deleted at the end, but not on Stop."""
    wav = work / WORK_WAV
    saved = _saved_state(destination, source, tools.model_name)
    if saved is None:
        # Source replaced, another model or unreadable progress: start over.
        shutil.rmtree(work, ignore_errors=True)
        resumable.discard(destination)
        saved = {"offset": 0, "bytes": 0, "pages": 0, "languages": {}}
    work.mkdir(parents=True, exist_ok=True)
    runner = _Process(should_stop)
    try:
        if not wav.is_file():
            container = check_container(tools, source, runner, work)
            if not extract_audio(tools, source, wav, runner, container):
                return _finish_empty(destination, work, no_audio=True)
        return _transcribe_wav(source, destination, work, wav, tools, runner, saved, on_estimate)
    except (Interrupted, Postponed, MediaTimeout):
        # Nothing of what was already transcribed is thrown away.
        raise
    except BaseException:
        # Failure (or any unexpected error): nothing is left behind.
        shutil.rmtree(work, ignore_errors=True)
        resumable.discard(destination)
        raise


def _saved_state(destination: Path, source: Path, model: str) -> dict | None:
    """The progress saved for this source and this model, or `None`."""
    data = resumable.read_progress(destination, source, model=model)
    try:
        return {
            "offset": int(data["offset"]), "bytes": int(data["bytes"]), "pages": int(data["pages"]),
            "languages": {str(key): float(value) for key, value in dict(data["languages"]).items()},
        }
    except (TypeError, KeyError, ValueError):
        return None


def _finish_empty(destination: Path, work: Path, no_audio: bool) -> MediaResult:
    shutil.rmtree(work, ignore_errors=True)
    resumable.discard(destination)
    destination.write_text("", encoding="utf-8")
    destination.with_name(destination.name + LANGUAGE_SUFFIX).unlink(missing_ok=True)
    return MediaResult(pages=1, no_audio=no_audio)


def _transcribe_wav(
    source: Path, destination: Path, work: Path, wav: Path,
    tools: Toolset, runner: _Process, saved: dict, on_estimate: EstimateCallback | None,
) -> MediaResult:
    try:
        reader = wave.open(str(wav), "rb")
    except (wave.Error, EOFError, OSError) as exc:
        raise MediaError("o áudio extraído é ilegível") from exc
    languages: Counter = Counter(saved["languages"])
    offset, size, pages = saved["offset"], saved["bytes"], saved["pages"]
    truncated = None
    with reader:
        total = reader.getnframes()
        duration = total / SAMPLE_RATE
        remaining = max(0.0, (total - offset) / SAMPLE_RATE)
        estimate = estimate_seconds(remaining, tools.model_name, tools.vulkan)
        if on_estimate is not None:
            try:
                on_estimate({
                    "duration": duration, "remaining": remaining, "estimate": estimate,
                    "model": tools.model_name, "vulkan": tools.vulkan,
                })
            except Exception:
                # The notice is only information: an error while saving it
                # (database busy) must not throw away the progress of the file.
                pass
        if duration >= MAX_AUDIO_SECONDS - 1:
            truncated = "duration"
        # Budget of this run: 3x the estimate until the first chunk is
        # measured; from then on, 3x what the real speed of the first chunk
        # projects for the remaining audio (a machine slower than the table
        # does not run over just for that). Running over loses nothing: the
        # progress stays and the file comes back on the next conversion.
        run_start = time.monotonic()
        projected = estimate
        measured = False
        chunk_timeout = max(
            PROCESS_TIMEOUT_MIN_S, PROCESS_TIMEOUT_FACTOR * estimate_seconds(CHUNK_SECONDS, tools.model_name, tools.vulkan)
        )
        threads = _threads()
        chunk_wav, out_base = work / "trecho.wav", work / "trecho"
        with resumable.PageWriter(destination, size, pages) as writer:
            while offset < total:
                if total - offset < MIN_TAIL_SECONDS * SAMPLE_RATE:
                    break
                if writer.size >= MAX_OUTPUT_BYTES:
                    truncated = "output"
                    break
                if runner.should_stop is not None and runner.should_stop():
                    writer.flush()
                    raise Interrupted()
                target = offset + CHUNK_SECONDS * SAMPLE_RATE
                end = total if total - target < MIN_TAIL_SECONDS * SAMPLE_RATE else find_cut(reader, target, total)
                if end <= offset:
                    end = min(total, target)
                if total - end < MIN_TAIL_SECONDS * SAMPLE_RATE:
                    end = total
                write_chunk(reader, offset, end, chunk_wav)
                if time.monotonic() - run_start > max(FILE_TIMEOUT_MIN_S, FILE_TIMEOUT_FACTOR * projected):
                    writer.flush()
                    raise Postponed()
                chunk_started = time.monotonic()
                result_json = out_base.with_name(out_base.name + ".json")
                result_json.unlink(missing_ok=True)
                code, _detail = runner.run(
                    whisper_command(tools, chunk_wav, out_base, threads), chunk_timeout, work / "whisper.log"
                )
                if code != 0 or not result_json.is_file():
                    raise MediaError(f"o whisper.cpp falhou ao transcrever o trecho em {format_clock(offset / SAMPLE_RATE)}")
                segments, language = parse_whisper_json(result_json)
                if segments:
                    writer.write(format_page(offset / SAMPLE_RATE, end / SAMPLE_RATE, segments))
                    if language:
                        languages[language] += (end - offset) / SAMPLE_RATE
                writer.flush()
                if not measured and end > offset:
                    measured = True
                    projected = (time.monotonic() - chunk_started) / ((end - offset) / SAMPLE_RATE) * remaining
                offset = end
                resumable.write_progress(
                    destination, source, model=tools.model_name,
                    offset=offset, bytes=writer.size, pages=writer.pages, languages=dict(languages),
                )
            pages = writer.pages

    language = languages.most_common(1)[0][0] if languages else ""
    pages = resumable.finish(destination, pages)
    try:
        destination.with_name(destination.name + LANGUAGE_SUFFIX).unlink(missing_ok=True)
    except OSError:
        pass  # old leftover that is locked (Drive): harmless, nobody reads it any more
    shutil.rmtree(work, ignore_errors=True)
    return MediaResult(pages=pages, language=language, duration=duration, truncated=truncated)
