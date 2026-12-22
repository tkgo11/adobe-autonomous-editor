# Multi-engine production verification

The release inventory in `docs/audit/crafting-advertised-capabilities.json` preserves the prior Linux capture. Initialization writes the active binary SHA-256, version, catalog SHA-256 and complete vendor command rows to the job's `plans/capability_matrix.json`. Availability depends on project, selection, runtime mode and optional models. The `managed` flag identifies a reviewed execution contract. Independent verification comes from project readback and delivery evidence.

## Windows host results

| Surface | Observed result |
| --- | --- |
| FilmCraft 0.21.1 | 748 advertised IDs and 17 native stdio MCP tools. Opened a saved FC project via headless MCP. A disposable desktop answered UI and document inspection through the authenticated loopback bridge. The CLI smoke reopened linked A/V and decoded all 25 H.264/AAC frames. |
| EffectCraft 0.27.0 | 770 advertised IDs and 28 native stdio MCP tools. A headless session with explicit job read/write roots opened a saved EC project. An independent solid-layer reopen and render produced the expected red RGB pixel at frame 12. |
| Structured executor | Both releases created fresh native checkpoints and passed independent title and dimension assertions after reopening. Resuming skipped finished edits. A deliberately failing width assertion produced `UNKNOWN_OUTCOME` and blocked replay and fallback. A forced exit after FilmCraft saved reconciled the journal by reopening the checkpoint without redispatch. |
| Chroma key | EffectCraft kept the native Screen Color Key editable. All 12 fixture frames passed alpha and protected-pixel checks. Foreground audio correlation was 0.99999999036 over 38,400 decoded 48 kHz samples. |
| Similarity tracking | EffectCraft reopened 33 native transform keys on two editable null layers. The three-frame occlusion stayed unresolved and the workflow returned `PARTIAL`. |
| Lossless handoff | MOV stream copy passed decoded image, alpha, timestamp, color and audio comparisons on the ProRes 4444 alpha fixture and the ProRes 4444 XQ PQ control. EffectCraft imported and reopened the alpha source. The receiving host reported unlabeled alpha. |
| EffectCraft to FilmCraft | The working EffectCraft green-screen render passed lossless MOV handoff, then FilmCraft packaged it and reopened the editable timeline with source range `[2, 10)`. The ProRes HQ output decoded as eight 12 fps frames and 32,000 PCM samples per channel at 48 kHz with zero timestamp deviation. Output SHA-256 is `78670713924801598b4a0ffdc5bea472b4457817dbc70845e8e5795346f592d1`. |
| FilmCraft reference cuts | A two-source straight-cut fixture matched both source ranges, reopened the native cut and passed the 48-frame decoded picture comparison and 96,000-sample stereo clocks. Worst-channel normalized audio RMSE was `8.877678349480503e-06`. A ProRes HQ delivery brief passed with status `DELIVERED`. Output SHA-256 is `7d0350a841f47100ba51d0b06475684ac3ff9894738fdc8acac87bb4cccd3b89`. |
| HDR delivery | The decoded gate rechecked the existing AME Dynamic Link master at 3840×2160, 60/1, 12 bit, BT.2020 primaries and matrix, and ST 2084 transfer. All 12 frame timestamps and 9,600 stereo 48 kHz PCM samples per channel matched the required grids. Artifact SHA-256 is `576919c0f32c1c2a2364f74a7f2191f4881ec49e675f53e27aea68fa45a8eca9`. |

The official Windows portable release archive digests are FilmCraft `f30e9b77f48a443ad7a226b2a61e7eae12cb72a7cfa242213a768f46f6a14890` and EffectCraft `304bb6a717a4776baaa6aebe8356d669fae64ba3e029f831bec70584c08bcb23`. Both matched their publisher's checksum. [FilmCraft release](https://github.com/storytold/filmcraft/releases/tag/v0.21.1) · [EffectCraft release](https://github.com/storytold/effectcraft/releases/tag/v0.27.0)

## Reproduce

Install the official CLIs, FFmpeg and FFprobe. Run the commands from the repository in the provisioned runtime Python environment with `AAE_STATE_DIR` matching the installed machine state.

```sh
python tests/structured_crafting_smoke.py --state-dir /absolute/machine-state
python tests/crafting_smoke.py --filmcraft /absolute/filmcraft-cli --effectcraft /absolute/effectcraft-cli
python tests/effectcraft_composite_smoke.py --state-dir /absolute/machine-state
python tests/effectcraft_tracking_smoke.py --state-dir /absolute/machine-state
python -m unittest discover -s tests -p test_delivery_gate.py
```

Inspect a trusted job project via native MCP.

```sh
python runtime/crafting_apps.py inspect-mcp --state-dir /absolute/machine-state \
  --job-root /absolute/job --app effectcraft --project projects/effectcraft/cut.ecproj
```

FilmCraft 0.21.1 runs MCP headless by default. Connect to a dedicated running desktop started with the vendor `--control PORT` option using `--desktop-port PORT`. Set the same `FILMCRAFT_CONTROL_TOKEN` in the desktop launcher and the inspection process. Run the desktop from its own installation or disposable copy, since the portable desktop writes into its application directory by default. Releases advertising `--when-closed error` can use `--desktop` when app settings permit agent access. Inspection confirms the live UI session before reading the document. [FilmCraft release CLI](https://github.com/storytold/filmcraft/blob/v0.21.1/apps/filmcraft-cli/src/main.rs) · [EffectCraft MCP contract](https://github.com/storytold/effectcraft/blob/v0.27.0/docs/mcp.md)

Additional reproduction steps are in the [composite fixture](effectcraft-composite.md), [tracking fixture](effectcraft-tracking.md), [interchange procedure](interchange.md), [delivery gate](delivery.md), and [prior Windows Adobe evidence](../audit/windows-production-verification.md).

To reproduce the straight-cut comparison, set `$job` to an initialized crafting-first job and run the following from a scratch directory.

```powershell
ffmpeg -v error -f lavfi -i color=red:s=128x72:r=24:d=1 -f lavfi -i sine=f=440:r=48000:d=1 -c:v libx264 -c:a aac -ac 2 a.mp4
ffmpeg -v error -f lavfi -i color=blue:s=128x72:r=24:d=1 -f lavfi -i sine=f=880:r=48000:d=1 -c:v libx264 -c:a aac -ac 2 b.mp4
ffmpeg -v error -i a.mp4 -i b.mp4 -filter_complex '[0:a]atrim=end_sample=48000,asetpts=N/SR/TB[a0];[1:a]atrim=end_sample=48000,asetpts=N/SR/TB[a1];[0:v][a0][1:v][a1]concat=n=2:v=1:a=1[v][a]' -map '[v]' -map '[a]' -c:v libx264 -c:a pcm_s16le reference.mov
python /absolute/repo/runtime/reconstruct_reference.py reconstruct-filmcraft reference.mov --source a.mp4 --source b.mp4 --job-root $job --max-frame-rgb-error 5 --max-audio-rmse 0.03 --out "$job/reference-result.json"
```

## Remaining verification

- EffectCraft roto, object and face tracking, planar and 3D camera tools, expressions, light wrap and other advanced workflows still need scoped execution contracts or independent workflow evidence. The built-in classical roto backend reported active. MobileSAM and SAM 2.1 weights were absent on the test machine.
- Native timeline interchange and portable relinking across the full engine combination require fixture coverage. The MOV handoff retains the native source project separately and carries the measured render.
- Fresh After Effects acceptance is blocked on this session. The Korean install rejected the English Lossless template. A subsequent disposable project with the localized template timed out waiting for a receipt. Prior AE and AME evidence remains available.
- This pass verified Windows binaries. Prior Linux FilmCraft evidence remains recorded. macOS, EffectCraft desktop control, and fresh Premiere and AME host scenarios remain unverified here.
- ArtCraft 0.41.1 ships interactive generation and 3D staging. Its inspected release contains no public CLI or MCP tool server for those operations, and the upstream proposal remains open. [ArtCraft release](https://github.com/storytold/artcraft/releases/tag/artcraft-v0.41.1) · [ArtCraft MCP proposal](https://github.com/storytold/artcraft/issues/2003)
