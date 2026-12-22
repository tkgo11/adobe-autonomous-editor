<h1 align="center">Adobe Autonomous Editor</h1>

<p align="center">
  <img src=".github/assets/editor-banner.webp" alt="From footage to finished video. An Agent Skill with a local editing runtime, editable projects, and verified exports." width="100%">
</p>

<p align="center">
  <a href="https://agentskills.io/specification"><img src="https://img.shields.io/badge/Agent_Skills-local_runtime-7056c8?style=flat-square" alt="Agent Skills format with a local runtime"></a>
  <a href="https://github.com/tkgo11/adobe-autonomous-editor/actions/workflows/selftest.yml"><img src="https://img.shields.io/github/actions/workflow/status/tkgo11/adobe-autonomous-editor/selftest.yml?branch=main&amp;style=flat-square&amp;label=selftest" alt="Package self-test status"></a>
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick start</strong></a> &nbsp;·&nbsp;
  <a href="#how-it-works">How it works</a> &nbsp;·&nbsp;
  <a href="#workflows">Workflows</a> &nbsp;·&nbsp;
  <a href="#runtime-reference">Runtime reference</a>
</p>

Give your agent footage and a creative brief. This Agent Skill ships a local runtime that analyzes the media, builds the edit, renders it, and uses the result to drive repairs. You get the **final video, editable project files, and a record of what ran**.

## Why this skill

| Capability | What it means for your edit |
| --- | --- |
| **Owns the whole job** | The agent prepares the workspace, chooses an editorial workflow, and handles timeline operations from ingest to export. |
| **Routes each operation** | [FilmCraft and EffectCraft](https://getartcraft.com/apps) handle editing and motion/VFX by default. When an operation cannot start there, the plan can route it to Premiere Pro or After Effects. Uncertain changes stop for reconciliation. |
| **Checks the rendered result** | FFmpeg and FFprobe check the delivery spec. Contact sheets, representative frames, and waveforms give the agent evidence to inspect, repair, and rerender. |
| **Hands back an editable project** | Keep the `.fcproj` / `.ecproj` files and any `.prproj` / `.aep` files used for fallback, alongside the final exports and execution report. |

## Quick start

### 1. Install the skill

The installers place the complete skill under `~/.agents/skills/adobe-autonomous-editor/` (`%USERPROFILE%\.agents\skills\adobe-autonomous-editor\` on Windows). If your agent uses a different skills directory, clone the whole repository there so it can find the bundled runtime, workflows, and templates.

<details open>
<summary><strong>Windows</strong> · PowerShell</summary>

```powershell
$installer = Join-Path $env:TEMP "install-adobe-autonomous-editor.ps1"
Invoke-WebRequest "https://raw.githubusercontent.com/tkgo11/adobe-autonomous-editor/main/install.ps1" -OutFile $installer
& $installer
```

</details>

<details>
<summary><strong>macOS / Linux</strong> · Bash</summary>

```bash
curl -fsSL https://raw.githubusercontent.com/tkgo11/adobe-autonomous-editor/main/install.sh -o /tmp/install-adobe-autonomous-editor.sh
bash /tmp/install-adobe-autonomous-editor.sh
```

</details>

### 2. Load the skill and give your agent a brief

Start a new session in an Agent Skills-compatible client with access to your footage and permission to run local commands. Use your client's skill invocation syntax. In Codex, for example:

```text
$adobe-autonomous-editor

Use the footage in ./footage to create a 60-second vertical product video.
Open with the product in action, add readable captions and a clean end card,
and deliver a 1080 × 1920 H.264 export plus the editable project.
```

> [!TIP]
> The first job creates an isolated Python environment and provisions FFmpeg/FFprobe and the FilmCraft/EffectCraft CLIs. Optional local transcription dependencies install on first use. See the [installation guide](INSTALL.md) for manual Git installation, project scope, updates, and troubleshooting.

## How it works

```mermaid
flowchart TD
    brief["Footage + creative brief"] --> prep["Inventory sources and probe capabilities"]
    prep --> plan["Choose a workflow and build the edit plan"]
    plan --> edit["Edit and render"]
    edit --> review["Inspect the render against the delivery spec"]
    review -->|Needs repair| edit
    review -->|Passes| delivery["Final exports + editable projects + report"]
```

The default `crafting-first` policy probes the installed toolchain. The [plan runner](runtime/execute_plan.py) uses typed read-only postconditions or built-in evidence to verify changes. Ordered fallbacks inherit the action’s acceptance checks. The job journal records verified work for resume and flags uncertain changes for reconciliation. When a Premiere fallback is selected, the runner can initialize the bridge, broker, and host on demand.

| Work | Primary engine | Adobe fallback |
| --- | --- | --- |
| Timeline editing, captions, audio, color, and delivery | FilmCraft CLI | Premiere Pro via UXP |
| Motion graphics, compositing, and VFX | EffectCraft CLI | After Effects via JSX |
| Host features available through the UI | — | Windows UI Automation or macOS Accessibility, with keyboard, mouse, and vision as needed |

**Windows and macOS** support the Crafting Apps pipeline and optional locally installed Adobe apps. The modern Premiere bridge targets Premiere Pro 25.6+, and Adobe Media Encoder is optional for queueing. On **Linux**, the Crafting Apps and media pipeline run without Adobe desktop apps. If a job needs to start in Adobe, initialize it with `--editor-priority adobe-only` or with `-EditorPriority adobe-only` in the PowerShell wrapper.

Adobe licensing and sign-in, operating-system consent, and permissions for third-party purchases or uploads still apply. Routine editing takes place in an isolated job workspace with source media inventoried read-only.

## Workflows

| If you’re making… | Start with |
| --- | --- |
| A short, vertical social edit or clips from a longer master | [Short-form vertical](workflows/short-form-vertical.md) · [Repurpose to social](workflows/repurpose-master-to-social.md) |
| A presenter-led video, long-form episode, or interview | [Talking head](workflows/talking-head.md) · [YouTube long-form](workflows/youtube-longform.md) · [Interview / podcast](workflows/interview-podcast.md) |
| A product spot, event reel, or software tutorial | [Commercial / product ad](workflows/commercial-product-ad.md) · [Event highlight](workflows/event-highlight.md) · [Tutorial / screencast](workflows/tutorial-screencast.md) |

The agent can add [captions and localization](workflows/captions-localization.md) and [multicam synchronization](workflows/multicam-sync.md) to a primary workflow. See the [workflow catalog](workflows/README.md) for how modules compose.

## Runtime reference

The [reference reconstruction workflow](docs/testing/reference-reconstruction.md) matches local source ranges to a supplied reference, reports missing shots, assembles an editable candidate, and compares decoded renders.

Run `python runtime/discover_hosts.py --include-artifacts` to inventory installed hosts and artifacts. Add `--probe-after-effects --all-ae-pages` or `--premiere-secret-file <path>` to query live catalogs where available.

| Entry point | What it handles |
| --- | --- |
| [Agent skill](SKILL.md) · [Codex metadata](agents/openai.yaml) | Editorial planning, execution, review, repair, and handoff |
| [Initializer](skills/initialize/SKILL.md) | Workspace creation, source inventory, toolchain bootstrap, and the capability matrix |
| [Execution plans and recovery](docs/execution-plans.md) · [Plan schema](schemas/execution_plan.schema.json) | Typed verification, fallbacks, execution reports, and journal-based resume |
| [Runtime architecture](references/runtime-architecture.md) | Local editor integrations, toolchain setup, and job execution |
| [Single-camera production](runtime/produce_single_camera.py) · [Multicut production](runtime/produce_multicut.py) | Verified FilmCraft cuts, including multi-segment edit specs with dissolves |
| [Adobe control surfaces](references/control-surfaces.md) | Premiere UXP, After Effects JSX, desktop automation, and feature-probed legacy layers |
| [Render QC](scripts/qc.py) · [Review packet](runtime/review_packet.py) · [Delivery verification](docs/testing/delivery.md) | Decode and stream checks, delivery format and duration, black/freeze/silence, loudness and true peak, and visual/audio evidence |
| [Capability matrix](docs/audit/capability-matrix.md) · [Test evidence](docs/audit/final-review.md) · [Native host tests](docs/testing/host-integration.md) | Documented coverage, open host gaps, and tests for licensed Adobe hosts |
| [Local MCP setup](docs/testing/mcp.md) | Optional job status and scoped read-only Premiere inspection over stdio or authenticated loopback HTTP |

<details>
<summary><strong>Run a job from the terminal</strong></summary>

The skill invokes the initializer at the start of a job. To prepare a workspace for direct runtime use, run these commands from the skill directory.

**Windows**

```powershell
./scripts/initialize_job.ps1 `
  -JobRoot "D:\EditJobs\job-001" `
  -SkillRoot (Get-Location).Path `
  -Source "D:\Footage\shoot" `
  -Brief "Create a 60-second vertical product video"
```

Once an execution plan exists at `plans/plan.json` in the job workspace, run it with the job’s Python environment.

```powershell
$job = "D:\EditJobs\job-001"
$skill = (Get-Location).Path
./scripts/run_runtime.ps1 -JobRoot $job -SkillRoot $skill -Command execute_plan `
  -Arguments @("$job\plans\plan.json", "--job-root", $job, "--skill-root", $skill)
```

**macOS / Linux**

```bash
job="$HOME/EditJobs/job-001"
skill="$PWD"
./scripts/initialize_job.sh \
  --job-root "$job" \
  --skill-root "$skill" \
  --source "$HOME/Footage/shoot" \
  --brief "Create a 60-second vertical product video"
```

```bash
./scripts/run_runtime.sh "$job" "$skill" execute_plan "$job/plans/plan.json" \
  --job-root "$job" --skill-root "$skill"
```

Initialization writes `analysis/environment.json`, `analysis/source_inventory.json`, `plans/capability_matrix.json`, and `plans/init_state.json`. The plan runner defaults to `logs/execution-report.json`. The wrappers also invoke `analyze_media`, `transcribe`, `review_packet`, and `qc`. When calling analysis, review, or QC directly, use `--environment` with the job’s `analysis/environment.json`.

The [execution plan guide](docs/execution-plans.md) covers version 2 plan examples, postconditions, shell authorization, and resuming from the job journal. A `PLAN_VERIFIED` report records the execution plan’s result. The [delivery contract](schemas/delivery_contract.schema.json) specifies separate acceptance criteria for the final video.

</details>

<details>
<summary><strong>Example plan and HDR delivery spec</strong></summary>

This version 2 plan creates a disposable Premiere project and verifies its path through a read-only query. Use an absolute path inside an initialized `adobe-only` job.

```json
{
  "version": 2,
  "editorPolicy": "adobe-only",
  "actions": [
    {
      "engine": "premiere",
      "op": "createProject",
      "args": { "path": "D:/EditJobs/job-001/projects/scratch.prproj" },
      "idempotencyKey": "create-scratch-premiere-project",
      "verify": {
        "engine": "premiere",
        "op": "projectState",
        "assertions": [
          {"path": "/result/project/path", "op": "eq", "value": "D:/EditJobs/job-001/projects/scratch.prproj"}
        ]
      }
    }
  ]
}
```

For 4K 60 fps Rec.2100 PQ delivery, pass this spec to `scripts/qc.py --spec` or reference it as `qcSpec` in the [delivery contract](docs/testing/delivery.md). Select the HDR export preset in the editor first. These checks cover encoded stream metadata and pixel format. Assess display appearance during visual review.

```json
{
  "width": 3840,
  "height": 2160,
  "fps": 60,
  "pixelFormat": "yuv420p10le",
  "colorPrimaries": "bt2020",
  "colorTransfer": "smpte2084",
  "colorSpace": "bt2020nc"
}
```

</details>

<details>
<summary><strong>Premiere, After Effects, and desktop coverage</strong></summary>

- **Premiere Pro.** The [bundled UXP bridge](templates/premiere-uxp/index.js) handles projects and bins, media import/relink and proxies, sequences and timeline edits, transcripts and caption tracks, effects and keyframes, transitions and MOGRTs, and frame and sequence exports. Supported hosts also expose caption track listing, mute, and rename, as well as Media Encoder availability, launch, and batch start. Interchange formats and Dynamic Link entry points depend on the installed host. The authenticated loopback broker exposes a fixed operation registry.
- **After Effects.** The [JSX dispatcher](runtime/ae_rpc.py) covers comps, footage and text/shape layers, properties, masks, expressions, effects, keyframes, precomps, and render queue/output modules. The skill can use a reviewed one-off JSX script for additional scriptable operations.
- **Desktop.** The [desktop driver](runtime/desktop_driver.py) can inspect windows and accessibility trees, invoke menus, send keyboard/mouse input, and capture screenshots for verification. The [supervisor](runtime/supervisor.py) provides bounded Premiere and broker recovery.

Official references are available for [Premiere UXP](https://developer.adobe.com/premiere-pro/uxp/), [plugin installation and UPIA](https://developer.adobe.com/premiere-pro/uxp/plugins/distribution/install/), and [hybrid plugins](https://developer.adobe.com/premiere-pro/uxp/plugins/hybrid-plugins/).

</details>

<details>
<summary><strong>Media URLs and supplementary stock</strong></summary>

The initializer can ingest individual media URLs supported by `yt-dlp`, including YouTube videos, into the job’s `source/downloads/` directory. The job records source and license metadata in `analysis/asset_rights.json` and `analysis/asset_rights.md`. Review usage rights and site terms before using downloaded assets.

The agent can record missing shots in `plans/asset_needs.json` and use the [stock asset tool](runtime/stock_assets.py) to find supporting images or footage. Wikimedia Commons works without credentials. Pexels, Pixabay, and Shutterstock use `PEXELS_API_KEY`, `PIXABAY_API_KEY`, and `SHUTTERSTOCK_API_TOKEN` respectively. Shutterstock assets without an existing redownloadable license remain candidates.

</details>
