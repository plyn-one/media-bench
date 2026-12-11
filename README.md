# Headless media compatibility bench

Public development tests for upstream tools on generated media. No user files, secrets, production jobs or private configuration. GitHub Actions is used only for software testing.

The initial pass compares FFmpeg, MakeMyClip CLI and Cutscene CLI on a generated 12-second video with test tone. FFprobe/FFmpeg independently check duration, dimensions, decodability, A/V duration difference and source immutability. Modes do not yet test identical end-to-end edits: the reference combines two cuts and changes speed, MakeMyClip checks individual trims, Cutscene checks assembly and vertical rendering. ASR, pitch preservation, semantic editing and tenant isolation are not yet covered.

MakeMyClip is installed at 0.7.0. The first Cutscene discovery run records the upstream commit fetched; lock it before comparative measurements. No sample media from upstream is used.

Run locally in an isolated Linux environment: `python3 bench.py baseline`. The two candidate modes require their CLI installed as described in the CI workflow. Inputs and outputs are temporary.

## Speech pipeline

Generate four short speech fixtures (en, pl, ru, be) locally with eSpeak NG. Keep the first and third phrases, accelerate 1.15x, reframe, transcribe the edited audio using faster-whisper 1.2.1 and the pinned multilingual small model (536b0662742c02347bc0e980a01041f333bce120), and burn the resulting SRT. The test verifies timing bounds, decode, dimensions, duration and source immutability. Per-language word error rate and inference time are diagnostic, not accuracy acceptance criteria; synthetic speech and specified language are not representative of real users. Subtitle readability and pitch preservation require separate tests. The CI artifact contains only generated text and diagnostics; no input or output video is published. Python transitive versions are logged, not yet locked.

The speech test pins PyAV 18.1.0: faster-whisper 1.2.1 still passes the metadata_errors argument removed in PyAV 19. See upstream SYSTRAN/faster-whisper PR #1495. This is a dependency compatibility constraint, not a change to the ASR acceptance checks.

## Frame-identity comparison

`montage_bench.py` generates 360 uniquely encoded synthetic frames and compares exact non-keyframe cuts in FFmpeg and the MakeMyClip native timeline. Decode output frames independently to identify wrong frames; independently check shape, duration, audio and decode, then test speed and supplied captions in MakeMyClip. The reference must match every frame. Candidate failures are explicitly reported as evidence; CI success means the comparison ran, not necessarily that the candidate passed. Captions are not checked for visual legibility; no speech recognition in this fixture.

## Public human speech diagnostic

FLEURS (Google, Conneau et al., 2022, https://huggingface.co/datasets/google/fleurs, CC BY 4.0) is used only as a public evaluation source, pinned by dataset revision. Eight fixed quantile rows from each EN/PL/RU/BE test split are evaluated independently by pinned small and large-v3-turbo CTranslate2 models, CPU int8, with identical settings. WER aggregates word edits over reference words; RTF is inference seconds divided by source audio seconds (excludes model loading and downloads). No audio or transcript is published, only row IDs and counts. This small, scripted-reading diagnostic is not a representative production accuracy estimate; test-set contamination of pretrained models is not ruled out. No remote inference.

## Offline container experiment

Build `docker build --target bench -t media-bench:local .`. The experimental runtime stage contains system FFmpeg/FFprobe, MakeMyClip CLI and faster-whisper; the bench stage adds eSpeak, existing fixtures and the pinned small model cache. CI runs existing montage and speech checks as UID 10001 with a read-only root, isolated temporary filesystems, no network, no Linux capabilities, 2 CPU and 6 GiB memory. The MakeMyClip candidate must actually complete with zero wrong frames. This is a local compatibility test, not a service, production isolation proof or distributable release. Image base tags and transitive dependencies still need locking and redistribution/license review. No image is pushed to a registry.

## Declarative offline job contract (experimental)

The trusted executor creates a private, exclusive job directory with immutable `source.mp4` (H.264/AAC, <=128 MiB, <=120 seconds, <=1080p pixel area) and `job.json` (<=64 KiB). Never mount other owner data or credentials. Invoke `python /opt/media/media_job.py /work/job` inside the offline container with an external hard deadline and resource limits. No network service exists yet. The plan accepts only the following fields:

```json
{"version":1,"source_sha256":"<64 lowercase hex characters>","keep_ms":[[1000,4000],[6000,10000]],"speed_percent":115,"profile":"vertical","captions":{"mode":"none"},"max_clip_ms":3000}
```

Intervals are chronological, non-overlapping, half-open, in integer milliseconds. Speed is 75 to 150 percent; profiles are vertical (360x640) and landscape (640x360). Captions mode may be none, provided (cues with start_ms, end_ms, text in edited time), or auto (language en/pl/ru, pinned offline Small model; quality not guaranteed). Belarusian supplied captions are supported; automatic Belarusian is refused pending a better model. Optional max_clip_ms is null or 2000 to 120000; balancing includes a muxing margin, then checks each actual duration. This is technical splitting, not semantic clip selection. A verified result directory contains video.mp4, optional captions.srt, optional part-NNN.mp4 and receipt.json (hashes, lengths, dimensions, model). Invalid inputs fail closed, and a preexisting result is never overwritten. The CLI reports only bounded status, not transcript or paths. It relies on the isolated trusted runner for immutability, deadlines, CPU, filesystem and tenant boundaries. No arbitrary commands, URLs or caller-selected paths are accepted. Tests cover exact frame identities at 100%, tone pitch after speed, two bounded parts, supplied and local auto captions, and negative cases. No production authorization, natural-speech quality or long-video support is established.

## Two-frame synthetic transport proof

`frame_model.py` is a test-only controller, not the live Klučnik authorization implementation. Each simulated frame has its own SQLite database, immutable content-addressed local blobs, project grants, and registered runner identity. An authenticated identity is supplied by the harness. Submit binds an idempotency key to an immutable input and plan; claim binds a lease to the runner, job and current grant; cancel, expiry and revocation invalidate it. Only a verified receipt with matching source hash, expected file names and matching output hashes can publish result references. No untrusted paths or URLs are accepted. The controller trusts the offline adapter for media verification. CI runs two actual non-root, networkless containers concurrently with distinct scratch mounts, synthetic different color/tone sources and different output profiles. It checks cross-frame and cross-project refusal, duplicate requests, stale leases, result substitution, cancellation, failure, revocation, queue limit and a real container timeout. Local files simulate object storage; bytes are in the trusted harness, not MCP. This does not prove D1 transactions, B2 credentials, network authentication, cloud tenant isolation or actual Klučnik authorization. The live integration must use its existing project policy and scoped storage mechanisms rather than deploy this fixture as a second gateway.
