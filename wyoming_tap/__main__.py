"""Wyoming protocol pass-through tap.

Sits between a Wyoming client (e.g. HA's Wyoming integration) and any
Wyoming server (Piper, F5-TTS bridge, Whisper, etc.). Forwards every
event unchanged AND captures complete audio streams to disk for
post-hoc debugging.

What gets captured (per connection):
  - For TTS: the Synthesize text + voice, plus the WAV the upstream
    produced. Saved when the upstream sends AudioStop.
  - For STT: the audio the client streamed to upstream, plus the
    Transcript text the upstream returned. Sidecar JSON gets the
    transcript appended after AudioStop.

Each saved WAV has a sidecar `.json` with full metadata
(timestamp, direction, text, voice, upstream address, byte count).

Retention: if KEEP_DAYS > 0, the tap deletes files older than that on
startup. Recommended for unbounded production capture; leave at 0 if
you want to manage retention yourself.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import re
import shutil
import sys
import wave
from dataclasses import dataclass, field
from pathlib import Path

from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import async_read_event, async_write_event
from wyoming.tts import Synthesize

_LOG = logging.getLogger("wyoming_tap")

_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(s: str, max_len: int = 60) -> str:
    s = _FILENAME_SAFE.sub("_", s).strip("_")
    return s[:max_len] if s else "untitled"


@dataclass
class _Session:
    """Per-connection capture state."""
    save_dir: Path
    upstream: str
    started: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    synth_text: str | None = None
    synth_voice: str | None = None
    transcribe_lang: str | None = None
    audio_dir: str | None = None  # "out" (TTS, from upstream) | "in" (STT, from client)
    audio_rate: int = 0
    audio_width: int = 0
    audio_channels: int = 0
    audio_chunks: list[bytes] = field(default_factory=list)
    saved_path: Path | None = None  # the WAV we wrote, for later sidecar update
    saved_meta: dict | None = None

    def reset_audio(self, direction: str) -> None:
        self.audio_dir = direction
        self.audio_chunks = []

    def finalize(self) -> None:
        if not self.audio_chunks:
            return
        ts = self.started.strftime("%Y-%m-%dT%H-%M-%S")
        day = self.started.strftime("%Y-%m-%d")
        kind = "tts" if self.audio_dir == "out" else "stt"
        voice = self.synth_voice or ""
        # Pick a label: synth text for TTS captures, "stt" for STT
        # (transcript comes later, sidecar gets updated separately).
        label = self.synth_text or "stt_audio"
        parts = [ts, kind] + ([_safe(voice, 30)] if voice else []) + [_safe(label)]
        name = "_".join(parts) + ".wav"
        out_dir = self.save_dir / day
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / name

        try:
            with wave.open(str(out_path), "wb") as wf:
                wf.setframerate(self.audio_rate)
                wf.setsampwidth(self.audio_width)
                wf.setnchannels(self.audio_channels)
                wf.writeframes(b"".join(self.audio_chunks))
        except Exception:
            _LOG.exception("could not write WAV: %s", out_path)
            return

        meta = {
            "ts_utc": self.started.isoformat(),
            "kind": kind,
            "upstream": self.upstream,
            "voice": voice or None,
            "synthesize_text": self.synth_text,
            "transcribe_language": self.transcribe_lang,
            "audio_rate": self.audio_rate,
            "audio_width": self.audio_width,
            "audio_channels": self.audio_channels,
            "audio_bytes": sum(map(len, self.audio_chunks)),
            "transcript": None,
        }
        out_path.with_suffix(".json").write_text(json.dumps(meta, indent=2))
        self.saved_path = out_path
        self.saved_meta = meta
        _LOG.info("captured %s -> %s (%d bytes)", kind, out_path, meta["audio_bytes"])

    def attach_transcript(self, text: str) -> None:
        if not self.saved_path or not self.saved_meta:
            return
        self.saved_meta["transcript"] = text
        self.saved_path.with_suffix(".json").write_text(json.dumps(self.saved_meta, indent=2))


def _gc(save_dir: Path, keep_days: int) -> None:
    if keep_days <= 0:
        return
    cutoff = dt.datetime.now() - dt.timedelta(days=keep_days)
    removed = 0
    for sub in save_dir.iterdir():
        if not sub.is_dir():
            continue
        try:
            day = dt.datetime.strptime(sub.name, "%Y-%m-%d")
        except ValueError:
            continue
        if day < cutoff:
            shutil.rmtree(sub, ignore_errors=True)
            removed += 1
    if removed:
        _LOG.info("retention: removed %d day-dir(s) older than %d days", removed, keep_days)


async def _forward(
    src_reader: asyncio.StreamReader,
    dst_writer: asyncio.StreamWriter,
    session: _Session,
    direction: str,  # "c2u" client->upstream, "u2c" upstream->client
) -> None:
    """Forward events from src to dst. Side-effect: update session state for captures."""
    try:
        while True:
            event = await async_read_event(src_reader)
            if event is None:
                return

            # Observe text/voice on the client→upstream path
            if direction == "c2u":
                if Synthesize.is_type(event.type):
                    syn = Synthesize.from_event(event)
                    session.synth_text = syn.text
                    session.synth_voice = syn.voice.name if syn.voice else None
                elif Transcribe.is_type(event.type):
                    tr = Transcribe.from_event(event)
                    session.transcribe_lang = tr.language
                elif AudioStart.is_type(event.type):
                    # STT: client begins streaming audio to upstream
                    a = AudioStart.from_event(event)
                    session.reset_audio("in")
                    session.audio_rate, session.audio_width, session.audio_channels = a.rate, a.width, a.channels
                elif AudioChunk.is_type(event.type):
                    session.audio_chunks.append(AudioChunk.from_event(event).audio)
                elif AudioStop.is_type(event.type):
                    session.finalize()
            else:  # u2c
                if AudioStart.is_type(event.type):
                    # TTS: upstream begins streaming audio back
                    a = AudioStart.from_event(event)
                    session.reset_audio("out")
                    session.audio_rate, session.audio_width, session.audio_channels = a.rate, a.width, a.channels
                elif AudioChunk.is_type(event.type):
                    session.audio_chunks.append(AudioChunk.from_event(event).audio)
                elif AudioStop.is_type(event.type):
                    session.finalize()
                elif Transcript.is_type(event.type):
                    session.attach_transcript(Transcript.from_event(event).text)

            await async_write_event(event, dst_writer)
    except (ConnectionResetError, BrokenPipeError):
        return
    except Exception:
        _LOG.exception("forwarder error (%s)", direction)
    finally:
        try:
            dst_writer.close()
        except Exception:
            pass


async def _handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream_host: str,
    upstream_port: int,
    save_dir: Path,
) -> None:
    try:
        up_reader, up_writer = await asyncio.open_connection(upstream_host, upstream_port)
    except (OSError, asyncio.TimeoutError) as e:
        _LOG.error("upstream %s:%d unreachable: %s", upstream_host, upstream_port, e)
        writer.close()
        return

    session = _Session(save_dir=save_dir, upstream=f"{upstream_host}:{upstream_port}")
    await asyncio.gather(
        _forward(reader, up_writer, session, direction="c2u"),
        _forward(up_reader, writer, session, direction="u2c"),
    )


async def _amain(args: argparse.Namespace) -> None:
    save_dir = Path(args.save_dir).expanduser()
    save_dir.mkdir(parents=True, exist_ok=True)
    _gc(save_dir, args.keep_days)

    server = await asyncio.start_server(
        lambda r, w: _handle_client(r, w, args.upstream_host, args.upstream_port, save_dir),
        host=args.host,
        port=args.port,
    )
    sockets = ", ".join(str(s.getsockname()) for s in server.sockets)
    _LOG.info(
        "tap on %s → %s:%d, saving to %s (keep_days=%d)",
        sockets, args.upstream_host, args.upstream_port, save_dir, args.keep_days,
    )
    async with server:
        await server.serve_forever()


def main() -> None:
    p = argparse.ArgumentParser(prog="wyoming-tap")
    p.add_argument("--host", default=os.environ.get("LISTEN_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("LISTEN_PORT", "10211")))
    p.add_argument("--upstream-host", default=os.environ.get("UPSTREAM_HOST", "127.0.0.1"))
    p.add_argument("--upstream-port", type=int, default=int(os.environ.get("UPSTREAM_PORT", "10200")))
    p.add_argument("--save-dir", default=os.environ.get("SAVE_DIR", "/data"))
    p.add_argument(
        "--keep-days", type=int,
        default=int(os.environ.get("KEEP_DAYS", "0")),
        help="Delete day-directories older than this. 0 = keep forever.",
    )
    p.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = p.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        asyncio.run(_amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
