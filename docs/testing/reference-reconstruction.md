# Reference reconstruction

The runtime can infer a straight-cut timeline from local source footage, assemble an editable candidate, and measure successive renders on the same time grid. The analysis JSON separates stream metadata and source identities (`observed`) from cut and source-range hypotheses (`inferred`). Frame indices are zero-based, with exclusive end frames.

```text
python runtime/reconstruct_reference.py analyze reference.mp4 --source camera-a.mp4 --source camera-b.mov --out shot-analysis.json --cut-spec cut.json
python runtime/reconstruct_reference.py render-ae reference.mp4 --job-root JOB --cut-spec cut.json --output-template TEMPLATE --extension .avi
python runtime/reconstruct_reference.py compare reference.mp4 candidate.mp4 --out comparison-02.json
python runtime/reconstruct_reference.py reconstruct-ae reference.mp4 --source camera-a.mp4 --source camera-b.mov --job-root JOB --output-template TEMPLATE --extension .avi --max-frame-rgb-error 3 --max-audio-rmse 0.025 --out run.json
```

- **Analyze:** Uses a 12×8 RGB signature on every frame of a constant-rate grid. The report keeps unresolved ranges, why they could not be matched, and a frame-count/raster/handle specification for gathering replacement footage. If `--cut-spec` is requested and any shot is ambiguous, missing, or outside the matching budget, the report is retained, the cut spec is not written, and the command exits 2. For troubleshooting, inspect the cut and match thresholds before adjusting either. The reference and byte-identical copies cannot serve as input footage.
- **Build:** For `adobe-only`, use `render-ae`. For `crafting-first`, try the existing `produce_multicut.py` path first if it satisfies the project contract; use After Effects for an Adobe-native deliverable or if the Crafting path cannot satisfy it. The AE path requires a clean disposable session with scripting file access already authorized and a local output module template with the required audio and a matching extension. It packages the selected footage and saves an AEP with one editable footage layer per shot. It checks layer names, paths and frame ranges, then saves and reopens the project. A failed or unknown job leaves its receipts and project in place for inspection. The cut input remains [`edit_spec.schema.json`](../../schemas/edit_spec.schema.json).
- **Compare and repair:** For each iteration, compare frame and audio sample counts first, then the timestamped worst RGB errors and normalized PCM error. Generate reference and candidate review packets for the affected frame range, and inspect matching frames and audio in context. Record the observed discrepancy, the inferred correction, and the corresponding source-range or native-project change. Render to a new artifact and preserve the old comparison. Treat measurements as diagnostic evidence; a successful command does not establish a creative match or authorize delivery.

The matching algorithm supports direct same-speed footage, abrupt cuts, and uniform source formats. It does not recover camera settings, optical transforms, typography, lighting, transitions, VFX graphs, or mixing decisions from pixels. The comparison normalizes time and size for the visual signatures, and evaluates the first audio stream as 8 kHz mono. HDR, color-space precision, other audio tracks, stereo/spatial positioning, synchronization offsets, and semantic similarities require separate inspection. Mark differences that cannot be resolved with the available footage or tools in the production review. Full arbitrary reconstruction is still open.

`reconstruct-ae` explicitly requests an editable AEP under either editor policy. It binds the inferred plan to source and reference hashes, renders a candidate, checks the actual decoded frame count, and measures video and individual audio channels. Choose the maximum per-frame average RGB error (0–255) and worst-channel audio RMSE allowed for the job. If only audio fails, consistent unambiguous alignment windows can trigger one timing-only edit using the original source clips. The new AEP is selected only if video signatures match the baseline and audio improves without a channel regression. Both attempts and their native receipts remain in the job. A run outside the supplied thresholds exits 2 and records the specific failure or unmet limits.

Both AE commands accept `--bits-per-channel 8|16|32` and `--working-space` for an exact installed Adobe profile name. The AEP is reopened to verify project settings. Verify the output template and the encoded color and pixel format separately through the delivery QC gate. `sourceEvidence` marks a recovered boundary when the matcher can corroborate both adjacent source ranges within one unmatched coarse span.

Audio comparison additionally reports bounded, one-second local alignment hypotheses for up to 32 windows. The search covers ±400 samples at 8 kHz, rescores candidate lags at full sample density, and reports aligned overlap, gain, correlation, and ambiguous alternative lags. Positive lag compares reference sample `i` with candidate sample `i + lag`. The original fixed-alignment RMSE remains in the report. Silence and periodic tones can produce ambiguous lags. The diagnostics apply no timeline or gain correction. Native cut assembly explicitly enables available source audio and checks the switch after reopening the AEP.

Pass `--audio-plan audio.json` to `render-ae` to specify independently timed editable audio layers. The audio plan follows `schemas/audio_edit_spec.schema.json`. Sources from the video edit are numbered first, in `cut.json` order. Additional audio assets follow them in the `sources` array, resolved relative to the cut specification. Each clip identifies the combined zero-based source index, `sourceStartSeconds`, `timelineStartSeconds`, `durationSeconds`, and optional left/right `gainDb` values. The default gain is `[0, 0]`. An explicit plan mutes the audio on video-shot layers and adds separate audio-only footage layers. Timing, source identity, video/audio switches and stereo gain values are verified after reopening. Source-audio range validation uses decoded sample availability. Automatic inference of independent multitrack edits remains pending.

The adapter converts the plan's left/right gain order to native AE audio-level order. Windows AE 27.0.1x10 verification measured the resulting decoded stereo signal as well as the native property values. Revalidate the channel convention when adding another output template or host version.

```json
{"version":1,"clips":[{"source":0,"sourceStartSeconds":0,"timelineStartSeconds":0,"durationSeconds":1,"gainDb":[-3,-6]}]}
```

The executable regression uses two generated shots and different tones, checks the cut and source ranges, removes one source to check the reshoot record, and measures a mismatched audiovisual candidate:

```text
python -m unittest discover -s tests -p test_reconstruct_reference.py
```
