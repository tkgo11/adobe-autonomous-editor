# Media Encoder native execution

`runtime/ame_rpc.py` launches installed AME with `--console es.processFile` and records correlated native callbacks, encoder logs, output hashes, and FFmpeg decode evidence. It operates independently of Crafting Apps under either editor policy. AME 27.0.1 on Windows required a fresh application process for each script invocation. An existing instance causes an explicit preflight error. Runtime-created sessions request application exit after publishing the final receipt, with `sessionClosed` recording the result. Set `closeOnFinish:false` to retain the application for inspection.

Use an existing, dedicated work directory and save a JSON plan there.

```json
{
  "operation": "encode",
  "exclusiveSession": true,
  "source": "C:/media/source.mp4",
  "preset": "C:/presets/export.epr",
  "output": "C:/jobs/encode/render.mp4",
  "workArea": {"start": 0, "end": 2}
}
```

```text
python runtime/ame_rpc.py C:/jobs/encode/plan.json --work C:/jobs/encode --timeout 300
```

The output must be new and inside the work directory. File encodes without a work area use AME's Entire range and derive expected duration/frame count from source metadata. Explicit work areas use native tick-based ranges where available. Successful encode receipts require full decoding, matching duration, and matching frame counts when the source and output have the same nominal rate and a source count is available. Encoder success events and decoded artifact checks have separate fields in the receipt.

The Windows 27.0.1 short-source regression remains open. AME reported a one-second source through `ImporterMP4`, accepted Entire and Custom tick ranges, then emitted 23 decoded frames from a 24-frame fixture. Both attempts failed the runtime's duration checks. The same tests passed for a two-second segment from a longer 30 fps source and for a one-second AEP Dynamic Link render. Source-specific importer and preset behavior requires further verification.

An endpoint sweep on the same source measured `end=1.0000` and `1.0208` seconds as 23 frames/0.9583 seconds; `end=1.0417` seconds as 25 frames/1.0417 seconds; and `end=1.0833` seconds as 25 frames/1.0417 seconds. These measurements show source/preset boundary quantization. The runner does not silently extend an output to claim the requested range.

The mixed-engine executor accepts `{"engine":"media_encoder","args":PLAN,"timeout":300,"verify":ARTIFACT_CHECK}`. Version 2 execution plans require a typed artifact verification action, as with other mutations. A verified result is journaled and can resume without submitting another encode.

For Dynamic Link discovery, use `{"operation":"inspect","project":"C:/projects/edit.aep"}`. Read `dynamicLinkItems` from the result. In a fresh dedicated AME session, submit `operation` as `dynamic_link` with `source` set to that project, an explicit `itemGuid` from discovery, and the same preset/output fields. The runner verifies that the GUID still exists before submission.

Each invocation creates an `ame-*` directory containing `plan.json`, `dispatch.jsx`, event snapshots, and a final receipt. The plan records `cancelFile`. Create that file to request cancellation. The script calls `stopBatch` and waits for `isBatchRunning()` to become false before recording `CANCELLED`. A timeout or unconfirmed stop produces a failed or unknown outcome. Inspect receipts and partial artifacts before retrying to a new output.

`exclusiveSession:true` declares that the entire AME queue belongs to this operation. Native batch start/stop affects the application queue. The runner preserves queued items and requires the caller to prepare a dedicated session. Concurrent submissions and queue persistence across application restarts require further work.

Windows native evidence covers file encoding, explicit work-area rendering, a cancelled encode, a fresh retry, and an After Effects Dynamic Link composition render. macOS execution and arbitrary Premiere Dynamic Link projects remain pending. The community scripting reference documents the host interfaces. [AME scripting guide](https://ame-scripting.docsforadobe.dev/guide/index.html)
