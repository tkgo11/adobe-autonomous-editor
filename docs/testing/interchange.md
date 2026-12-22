# Verified render handoff

When the receiving engine can carry the editable timeline, use native interchange and inspect the imported timeline for online media, frame grid, source ranges and audio before committing delivery. FilmCraft and EffectCraft advertise Final Cut XML, FCPXML and OTIO interchange. The formats have different mappings for transforms and effects, and some FilmCraft releases default OTIO timelines to 1920×1080 when the input lacks FilmCraft-specific settings. [EffectCraft interchange architecture](https://github.com/storytold/effectcraft/blob/main/docs/architecture.md) · [FilmCraft known issues](https://github.com/storytold/filmcraft/issues/5333)

Use `runtime/prepare_intermediate.py` when native interchange cannot represent the intended handoff and an existing render is suitable. The command takes the job directory, a native `.fcproj`, `.ecproj`, `.prproj` or `.aep` inside that directory, and a job-local render. It packet-copies the render to MOV and reserves an independent directory per attempt. Verification compares exact decoded frame and sample hashes, rational video frame timestamps, continuous sample clocks, stream color/precision declarations and timecode packets. The receipt records all three file digests and the reason for using a flattened handoff. It exposes `output.path` only after verification. If MOV cannot preserve the measured properties the attempt fails and retains a receipt. Project-to-render linkage, alpha interpretation, relinking, and editable timeline reconstruction require evidence from the relevant hosts.

```powershell
python runtime/prepare_intermediate.py $job $project $render --reason 'The downstream timeline cannot represent this composition graph' --timeout 120
```

## Windows host evidence

The existing AME Dynamic Link fixture, `$env:TEMP/aae-pq-integrated/dynamic-link-pq.mov`, yielded a verified handoff alongside `output-color-probe.aep`. The result retained 12 decoded frames at 3840×2160 and 60 fps, 12-bit ProRes `yuv444p12le`, BT.2020 primaries and nonconstant-luminance matrix, SMPTE ST 2084, the MOV timecode track `00:00:00:00`, and 9,600 samples per channel of 48 kHz stereo PCM. The receipt reports that the MOV muxer dropped the duplicate audio stream timecode label. The resulting MOV SHA-256 was `dba88612b994ff4d31caaac1fbe1c8f51813325840cca29c6e09865741f99dfb`. This check covered the remux of the previously generated master. [Adobe production evidence](../audit/windows-production-verification.md)

The existing After Effects Keylight fixture in `$env:TEMP/opencode/aae-host-job/projects/green-screen-idk34syt` produced a verified intermediate from `composite.aep` and `composite.mov`. The 24 decoded `yuva444p12le` frames matched exactly, including the alpha component, and the movie SHA-256 was `81c0ef2b3dd98df281b7cf00a689757bd8f134fa2f83ec855c564a725036b071`.

On Windows, EffectCraft 0.27.0 imported the latter intermediate, saved `handoff.ecproj`, reopened it with online footage, and rendered frame 0. The reopened comp had one footage layer, 128×72 raster, 24 fps, and one second of duration. The import returned `unlabeledAlpha: [1]`, so the receiving project still needs an explicit interpretation check before using the intermediate as transparent footage. The reopened project SHA-256 was `cd045dcea5033dc60aea8c1142c3289ec7157c43009e21183e46cac45bf299ec`.

```powershell
$job = Join-Path $env:TEMP 'opencode/aae-host-job'
$control = Join-Path $job 'projects/green-screen-idk34syt'
$handoff = python runtime/prepare_intermediate.py $job (Join-Path $control 'composite.aep') (Join-Path $control 'composite.mov') --reason 'Keylight properties stay in the source AEP' | ConvertFrom-Json
if (-not $handoff.ok) { throw $handoff.error }
$target = Join-Path (Split-Path $handoff.output.path) 'handoff.ecproj'
$params = @{ paths = @($handoff.output.path); newComp = $true } | ConvertTo-Json -Compress
& $effectcraftCli exec file.import --params $params --empty --save-as $target --json
& $effectcraftCli info --project $target --json
& $effectcraftCli render-frame --project $target --frame 0 --transparent --out (Join-Path (Split-Path $target) 'handoff-frame.png') --json
```

## EffectCraft to FilmCraft in one job

Use the initialized job and the `$project` and `$render` paths from the [EffectCraft composite fixture](effectcraft-composite.md). FilmCraft packages the intermediate, verifies its source identity and links, reopens the cut, and measures the ProRes HQ output. The source composition remains editable in its EC project. This example flattens the composited picture for editorial use. The receipt records the MOV muxer's added stereo label on the previously unspecified two-channel source layout, with identical decoded samples.

```powershell
$handoff = python runtime/prepare_intermediate.py $job $project $render --reason 'Screen Color Key remains editable in the source EffectCraft composition' | ConvertFrom-Json
if (-not $handoff.ok) { throw $handoff.error }
$spec = Join-Path $job 'plans/handoff-cut.json'
@{version=1;name='EffectCraft handoff';sources=@(@{path=$handoff.output.path});segments=@(@{source=0;startFrame=2;endFrame=10})} | ConvertTo-Json -Depth 6 | Set-Content $spec
python runtime/produce_multicut.py --job-root $job --spec $spec --master-format prores --intermediate-evidence $handoff.evidence
```
