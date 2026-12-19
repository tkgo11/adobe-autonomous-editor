# Windows production verification

Base commit: `79a0270` (`main`). Work and evidence were collected on `upgrade/autonomous-production`.

## Live evidence

| Surface | Observed evidence | Verification scope |
| --- | --- | --- |
| System inventory | Executables for Premiere Pro, After Effects, `aerender`, and Media Encoder reported product version 27.0.1. The 2024 directory names did not resolve to runnable binaries. | Installation only. |
| After Effects 27.0.1x10 | `discover_hosts.py --probe-after-effects --offset 0 --limit 2` returned `projectInfo` (clean untitled project, revision 1, no items), `listEffects` (916 advertised entries, first page included Cineware), and `listFonts` (564 advertised entries, first page included Fixedsys). | Three successful read scenarios. The counts are host-advertised entries, not verified controls. |
| Premiere Pro 27.0.1 | Application window launched. Adobe UPIA did not return within 120 seconds. The broker started after separating a Windows connection refusal from a handshake timeout. `premiere_host.py` stopped at `hostInfo` with `Premiere bridge is not connected`. | Zero UXP editing/export scenarios verified. |
| After Effects disposable project | The host created and saved the initial AEP, then reported `Composition not found` when resolving a just-created comp. The project and receipt were preserved. Later dispatch attempts timed out. | Mutation receipts are partial; no render or reopen pass from this harness. |
| Media Encoder 27.0.1 | The desktop window launched; install inventory found the system `.epr` catalog. | No AME job queue lifecycle, cancellation or Dynamic Link render verified. |
| Installed artifacts | Measured known roots yielded 745 Premiere files, 1,050 AE files, 658 AME files, and 12 shared CEP manifests plus 128 shared scripts. Root counts may overlap across installs and include presets and bundled files. | Filesystem observation only. Each file is marked `hostAvailability: NOT_TESTED`. |
| Reference inference | Two generated 24 fps shots with distinct 440/880 Hz tracks returned ranges `[0,24)` and `[24,48)`. An omitted source generated a reshoot record. A wrong candidate had 24 vs. 48 reference frames, an overlap mean RGB error of 168.33 on a 0–255 scale, and audio RMSE of 0.125 relative to full scale. | Real FFmpeg media analysis and comparison; general semantic reconstruction and creative acceptance remain open. |
| Reference native build | `render-ae` passed source preflight and wrote the cut and source evidence. AE did not return a build receipt within 25 seconds. The workflow recorded `UNKNOWN_OUTCOME` and stopped before rendering or reopening. | Native reference workflow remains host-pending. |

On the verification machine, the reports are in `%LOCALAPPDATA%\Temp\opencode`: `aae-discovery.json` (first live AE page), `aae-host-inventory.json` (filesystem inventory and blocked repeat), `aae-host-92qfcyr6/create-render.receipt.json`, `premiere-host-bi8vx3tt/evidence.json`, `aae-reference-fixture/analysis.json`, and `aae-host-job/projects/reference-ae-xsbtu80g/production-evidence.json`. The reproduction commands are in [host integration](../testing/host-integration.md) and [reference reconstruction](../testing/reference-reconstruction.md).

## Remaining audit scope

The registry retains 63 Premiere UXP and 58 AE ExtendScript declarations: 121 tracked native operations, with 3 live read observations on one build. No complete native operation/version/platform certification is implied. The 15 named gap groups remain separate from installed artifacts and from the 1,514 advertised Crafting commands. The complete denominator for user-facing host features is unknown. Menu/panel enumeration, third-party plugin control, AME lifecycle, Dynamic Link, advanced native timeline/VFX, unrestricted brief-to-delivery, and arbitrary audiovisual reconstruction still need individual implementation and evidence. This is an incremental release candidate, not the exhaustive completion gate.
