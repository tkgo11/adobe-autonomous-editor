# Editable EffectCraft similarity tracking

Install the verified EffectCraft CLI and the packages in
`runtime/requirements-tracking.txt`. FFmpeg and FFprobe must be on PATH.

```powershell
py tests/effectcraft_tracking_smoke.py --state-dir "$env:LOCALAPPDATA\autonomous-video-editor"
```

`runtime/track_motion.py --mode similarity --effectcraft-job <job-root>` can
write measured tracks into a `crafting-first` job. OpenCV measures the shot
and EffectCraft saves native position, rotation and scale keys, one null per
observed span. The copied source plate, command files, reopen receipts and
source and project hashes stay inside the job.

The Windows x64 smoke used EffectCraft 0.27.0 and a 14-frame window from source
frame 2. It found source spans `[2, 7)` and `[10, 16)` and reopened 33 native keys
on two nulls. Frames 7–9 had no track and the analysis reported `PARTIAL` with
exit code 2. The verified project SHA-256 was
`055dab5bdcdfd9eee85668f2ade77004314cb4cf08936d859d84814f22ae6dff`.

The EffectCraft route applies measured similarity geometry. The existing
After Effects route still handles editable corner pins and reconstructed
camera transforms.
