# EffectCraft native composite

The runtime selects EffectCraft for a conformed SDR green-screen job under
`crafting-first` when `--extension .mov` is set and the request leaves the
delivery template open. Use the official managed CLI and the stored machine
state from job initialization.

```powershell
py tests/effectcraft_composite_smoke.py --state-dir "$env:LOCALAPPDATA\autonomous-video-editor"
```

The smoke test creates 160×90 plates at 12 fps, a moving subject and distinct
foreground and background tones. It writes an editable `.ecproj`, a ProRes
4444 matte with alpha and the composited MOV. It opens the saved project in
fresh processes to check its media links, layers and key parameters. It measures
decoded alpha and protected pixel regions on every fixture frame and compares
decoded foreground audio at the same sample offsets. The job directory retains
per-stage command receipts, source and output hashes and the measurement report.

On Windows x64 with the checksum-verified EffectCraft 0.27.0 portable release,
all 12 decoded frames passed with zero alpha leakage, foreground holes or
protected-region mismatches. The 38,400 decoded audio samples at 48 kHz yielded
same-offset foreground correlation of 0.99999999036. The observed project
SHA-256 was `533ae12afaaeb3c3b4d4d157a04309502b9c0c4b8f9472d0826e132b1859e2dd`
and the composite MOV SHA-256 was
`57a944bb404945dc2c0d7d7ded2748b6bc92c5df3515408d010bf6b494234b33`.

The native key samples layer-space color from EffectCraft's decoded input. The
independent FFmpeg proxies locate a safe sample and measure the result. An
observed matte leak with preserved foreground can trigger a single Clip Black
adjustment saved as a separate project. An uncertain command result terminates
the job with the relevant receipt. The initial proxy-only color selection
left residual alpha on the fixture, which the independent check rejected.
Sampling in native layer space resolved the discrepancy. Plate conversion and
creative grading still need a separate color-managed workflow.

Adobe delivery templates, AVI, clean-plate contour roto, semantic RVM matting
and light wrap continue through the existing After Effects workflow.
