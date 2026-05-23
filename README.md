# wyoming-tap

A transparent [Wyoming protocol](https://github.com/rhasspy/wyoming) pass-through that **also writes every audio stream to disk**, with a JSON sidecar describing what was said and which voice produced it. Useful for:

- **TTS debugging** — "what did Piper actually say?" / "did the new pronunciation override take?" — listen to the captured WAV instead of trying to reproduce the bug.
- **STT corpus building** — capture every utterance Whisper transcribed alongside its transcript. Reuse for fine-tuning, evaluation, or just curiosity.
- **Voice-clone training data** — feed your TTS engine's output back into a training pipeline.

The tap is engine-agnostic: drop it in front of Piper, [wyoming-faster-whisper](https://github.com/rhasspy/wyoming-faster-whisper), [wyoming-piper-preproc](https://github.com/kaibae19/wyoming-piper-preproc), [wyoming-f5-tts](https://github.com/kaibae19/wyoming-f5-tts), Kokoro, anything that speaks Wyoming.

## What it captures

For each TCP connection, the tap watches every event flow past:

- A `Synthesize` (from the client) sets the text + voice for the upcoming TTS audio.
- A `Transcribe` (from the client) marks an STT session.
- The next `AudioStart`/`AudioChunk*`/`AudioStop` triplet — in whichever direction — gets reassembled into a WAV.
- A trailing `Transcript` (from upstream, on STT sessions) is written into the sidecar.

Output structure:

```
SAVE_DIR/
└── 2026-05-23/
    ├── 2026-05-23T19-19-15_tts_kai-ryssdal-1.wav_Lets_do_the_numbers_on_the_litter_robot.wav
    ├── 2026-05-23T19-19-15_tts_kai-ryssdal-1.wav_Lets_do_the_numbers_on_the_litter_robot.json
    ├── 2026-05-23T19-22-10_stt_stt_audio.wav
    └── 2026-05-23T19-22-10_stt_stt_audio.json
```

Each `.json` sidecar carries the full metadata:

```json
{
  "ts_utc": "2026-05-23T19:19:15+00:00",
  "kind": "tts",
  "upstream": "127.0.0.1:10200",
  "voice": "kai-ryssdal-1.wav",
  "synthesize_text": "Let's do the numbers on the litter robot. Waste drawer is at 45 percent.",
  "audio_rate": 24000,
  "audio_width": 2,
  "audio_channels": 1,
  "audio_bytes": 142848,
  "transcript": null
}
```

## Quick start

```bash
git clone https://github.com/kaibae19/wyoming-tap.git
cd wyoming-tap
# Edit docker-compose.yaml if needed (host gateways, ports)
docker compose up -d --build
```

Now point your Wyoming client (e.g. HA's Wyoming integration) at the tap's port instead of the real engine. The tap forwards transparently and writes WAVs to `./recordings/`.

### Example wirings

| chain | listen | forwards to |
|---|---|---|
| HA → tap → Piper | `:10211` | `piper:10200` |
| HA → tap → wyoming-piper-preproc → Piper | `:10209` | `preproc:10210` |
| HA → tap → wyoming-f5-tts → F5 | `:10221` | `f5-bridge:10220` |
| HA → tap → wyoming-faster-whisper | `:10301` | `whisper:10300` |

## Configuration

| env var | default | meaning |
|---|---|---|
| `LISTEN_HOST` | `0.0.0.0` | Bind host |
| `LISTEN_PORT` | `10211` | Bind port |
| `UPSTREAM_HOST` | `127.0.0.1` | Real engine host |
| `UPSTREAM_PORT` | `10200` | Real engine port |
| `SAVE_DIR` | `/data` | Where WAV + JSON sidecars land. Mount a host directory here. |
| `KEEP_DAYS` | `0` | If > 0, delete day-directories older than this on every startup. 0 = keep forever. |
| `LOG_LEVEL` | `INFO` | `DEBUG` for per-event trace |

## Caveats

- **Disk usage.** TTS audio at 24 kHz/16-bit/mono is roughly 50 KB/sec; STT audio at 16 kHz is half that. A heavily used voice assistant can fill several GB per day. Set `KEEP_DAYS` accordingly.
- **One stream per connection.** The tap finalizes a WAV when it sees AudioStop. If your client opens long-lived connections with multiple Synthesize calls (uncommon but possible), only the most recent will be captured cleanly.
- **No live introspection (yet).** The tap writes to disk; it doesn't expose a UI. Use `ls`/`mpv`/`afplay` to browse and listen.

## License

MIT — see [LICENSE](LICENSE).
