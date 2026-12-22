/* Autonomous Editor Bridge for Premiere UXP.
 * Explicit operation registry only: no eval, no arbitrary script execution.
 * Each operation is designed to be independently feature-detected and verified.
 */
const ppro = require("premierepro");
const { host, versions } = require("uxp");
const cfg = require("./runtime-config.js");

const statusEl = document.getElementById("status");
const reconnectEl = document.getElementById("reconnect");
let socket = null;
let reconnectTimer = null;
let connectTimer = null;

function setStatus(text) { if (statusEl) statusEl.textContent = text; }
function guidString(g) { try { return g && g.toString ? g.toString() : String(g); } catch (_) { return String(g); } }
function tick(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) throw new Error("Time must be a finite number of seconds");
  return ppro.TickTime.createWithSeconds(seconds);
}

function requireHostTrue(result, operation) {
  // Use only for Adobe APIs documented to return a boolean.
  if (result !== true) throw new Error(`${operation} rejected by Premiere`);
}

function verify(condition, description) {
  if (!condition) throw new Error(`Postcondition failed: ${description}. Inspect the current project state before retrying.`);
}

function pathKey(path) {
  if (typeof path !== "string" || !path.length) throw new Error("A nonempty file path is required");
  if (path.startsWith("\\\\?\\UNC\\")) path = "\\\\" + path.slice(8);
  else if (path.startsWith("\\\\?\\")) path = path.slice(4);
  if (/^[a-z]:[\\/]|^\\\\/i.test(path)) return path.replace(/\\/g, "/").toLowerCase();
  return path;
}

async function activeProject(args) {
  if (args.projectGuid !== undefined) {
    if (typeof args.projectGuid !== "string" || !args.projectGuid) throw new Error("projectGuid must be a nonempty string");
    const project = await ppro.Project.getProject(ppro.Guid.fromString(args.projectGuid));
    if (!project || guidString(project.guid) !== args.projectGuid) throw new Error(`Project not found: ${args.projectGuid}`);
    return project;
  }
  const p = await ppro.Project.getActiveProject();
  if (!p) throw new Error("No active Premiere project");
  return p;
}

async function sequenceByGuid(project, guid) {
  if (guid === undefined) {
    const seq = await project.getActiveSequence();
    if (!seq) throw new Error("No active sequence");
    return seq;
  }
  if (typeof guid !== "string" || !guid) throw new Error("sequenceGuid must be a nonempty string");
  const seqs = await project.getSequences();
  const hit = seqs.find(s => guidString(s.guid) === String(guid));
  if (!hit) throw new Error(`Sequence not found: ${guid}`);
  return hit;
}

async function itemId(item) { try { return await item.getId(); } catch (_) { return null; } }

async function walkItems(folder, out) {
  const children = await folder.getItems();
  for (const item of children) {
    const id = await itemId(item);
    const row = { id, name: item.name, type: item.type };
    let wasFolder = false;
    try {
      const f = ppro.FolderItem.cast(item);
      const grand = await f.getItems();
      row.kind = "folder";
      row.childCount = grand.length;
      out.push(row);
      await walkItems(f, out);
      wasFolder = true;
    } catch (_) {}
    if (wasFolder) continue;
    try {
      const clip = ppro.ClipProjectItem.cast(item);
      row.kind = "clip";
      row.mediaPath = await clip.getMediaFilePath();
      try { row.offline = await clip.isOffline(); } catch (_) {}
      try { row.proxyPath = await clip.getProxyPath(); } catch (_) {}
    } catch (_) { row.kind = row.kind || "projectItem"; }
    out.push(row);
  }
}

async function findProjectItem(project, wantedId) {
  if (!wantedId) throw new Error("projectItemId is required");
  const root = await project.getRootItem();
  async function recur(folder) {
    for (const item of await folder.getItems()) {
      if (String(await itemId(item)) === String(wantedId)) return item;
      try {
        const f = ppro.FolderItem.cast(item);
        const hit = await recur(f);
        if (hit) return hit;
      } catch (_) {}
    }
    return null;
  }
  const hit = await recur(root);
  if (!hit) throw new Error(`Project item not found: ${wantedId}`);
  return hit;
}

async function targetBin(project, id) {
  if (!id) return await project.getRootItem();
  const item = await findProjectItem(project, id);
  return ppro.FolderItem.cast(item);
}

function transact(project, actionOrActions, label) {
  const execute = () => {
    const built = typeof actionOrActions === "function" ? actionOrActions() : actionOrActions;
    const actions = Array.isArray(built) ? built : [built];
    if (!actions.length || actions.some(action => !action)) throw new Error(`No valid actions for ${label}`);
    const committed = project.executeTransaction(compound => {
      for (const action of actions) {
        if (compound.addAction(action) !== true) throw new Error(`Compound action rejected: ${label}`);
      }
    }, label);
    requireHostTrue(committed, `Transaction (${label})`);
  };
  if (typeof project.lockedAccess === "function") project.lockedAccess(execute);
  else execute();
}

function validateItemSelector(selector) {
  const { trackId, projectItemId, startTicks } = selector || {};
  if (!Number.isInteger(trackId) || typeof projectItemId !== "string" || !projectItemId || typeof startTicks !== "string" || !/^-?\d+$/.test(startTicks)) {
    throw new Error("itemSelector requires trackId, projectItemId and startTicks from listTimeline");
  }
}

async function timelineItem(sequence, args) {
  const { mediaType = "video", trackIndex = 0, itemIndex = 0, itemSelector } = args;
  if (!["video", "audio"].includes(mediaType)) throw new Error(`Unsupported clip media type: ${mediaType}`);
  const getTrack = mediaType === "audio" ? i => sequence.getAudioTrack(i) : i => sequence.getVideoTrack(i);
  if (itemSelector !== undefined) {
    validateItemSelector(itemSelector);
    const { trackId, projectItemId, startTicks } = itemSelector;
    const count = mediaType === "audio" ? await sequence.getAudioTrackCount() : await sequence.getVideoTrackCount();
    const matches = [];
    for (let trackIndex = 0; trackIndex < count; trackIndex++) {
      const track = await getTrack(trackIndex);
      if (track.id !== trackId) continue;
      const items = track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false);
      for (let index = 0; index < items.length; index++) {
        const item = items[index];
        if ((await item.getStartTime()).ticks !== startTicks) continue;
        const source = await item.getProjectItem();
        if (source && await itemId(source) === projectItemId) matches.push({ track, item, index, trackIndex });
      }
    }
    if (matches.length !== 1) throw new Error(`itemSelector resolved to ${matches.length} clips; refresh listTimeline`);
    return matches[0];
  }
  if (!Number.isInteger(trackIndex) || trackIndex < 0 || !Number.isInteger(itemIndex) || itemIndex < 0) {
    throw new Error("Track and clip indexes must be nonnegative integers");
  }
  const track = await getTrack(trackIndex);
  if (!track) throw new Error(`Track not found: ${mediaType} ${trackIndex}`);
  const items = track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false);
  const item = items[itemIndex];
  if (!item) throw new Error(`Track item not found: ${mediaType} ${trackIndex}:${itemIndex}`);
  return { track, item, index: itemIndex, trackIndex };
}

async function summarizeTrackItem(item, index, trackId) {
  const pi = await item.getProjectItem();
  const projectItemId = pi ? await itemId(pi) : null;
  const start = await item.getStartTime();
  const end = await item.getEndTime();
  const inPoint = await item.getInPoint();
  const outPoint = await item.getOutPoint();
  return {
    index,
    name: await item.getName(),
    projectItemId,
    itemSelector: projectItemId ? { trackId, projectItemId, startTicks: start.ticks } : null,
    start: start.seconds,
    end: end.seconds,
    inPoint: inPoint.seconds,
    outPoint: outPoint.seconds,
    times: { start: timeSnapshot(start), end: timeSnapshot(end), inPoint: timeSnapshot(inPoint), outPoint: timeSnapshot(outPoint) },
    speed: await item.getSpeed(),
    disabled: await item.isDisabled()
  };
}

async function componentSnapshot(chain) {
  const out = [];
  const count = chain.getComponentCount();
  for (let i = 0; i < count; i++) {
    const c = chain.getComponentAtIndex(i);
    const params = [];
    const pc = c.getParamCount();
    for (let p = 0; p < pc; p++) {
      const param = c.getParam(p);
      const row = { index: p, displayName: param.displayName };
      try {
        row.value = serializeEffectValue(await param.getStartValue());
        row.timeVarying = param.isTimeVarying();
        row.keyframes = [];
        if (row.timeVarying) {
          for (const time of param.getKeyframeListAsTickTimes()) {
            const frame = param.getKeyframePtr(time);
            const interpolation = typeof frame.getTemporalInterpolationMode === "function" ? await frame.getTemporalInterpolationMode() : null;
            row.keyframes.push({ position: timeSnapshot(time), value: serializeEffectValue(frame), interpolation });
          }
        }
      } catch (error) {
        row.verificationError = String(error.message || error);
      }
      params.push(row);
    }
    out.push({ index: i, displayName: await c.getDisplayName(), matchName: await c.getMatchName(), params });
  }
  return out;
}

function timeSnapshot(time) {
  return { ticks: time.ticks, seconds: time.seconds };
}

function serializeEffectValue(value) {
  if (typeof value === "string" || typeof value === "boolean" || Number.isFinite(value)) return value;
  if (!value || typeof value !== "object") throw new Error("Unsupported native effect value");
  if (Array.isArray(value) && value.length === 2 && value.every(Number.isFinite)) {
    return { type: "point", x: value[0], y: value[1] };
  }
  if (Number.isFinite(value.x) && Number.isFinite(value.y)) return { type: "point", x: value.x, y: value.y };
  if (["red", "green", "blue", "alpha"].every(key => Number.isFinite(value[key]))) {
    return { type: "color", red: value.red, green: value.green, blue: value.blue, alpha: value.alpha };
  }
  if (typeof value.getText === "function") {
    return { type: typeof value.setText === "function" ? "mogrtText" : "mogrtComment", text: value.getText() };
  }
  if ("value" in value) return serializeEffectValue(value.value);
  throw new Error("Unsupported native effect value");
}

function effectInput(param, value, previous) {
  const requested = value?.type === "mogrtText" && typeof value.text === "string" ? value : serializeEffectValue(value);
  if (typeof requested !== "object") return [requested, requested];
  if (requested.type === "point") return [new ppro.PointF(requested.x, requested.y), requested];
  if (requested.type === "color") {
    const { red, green, blue, alpha } = requested;
    if ([red, green, blue, alpha].some(channel => channel < 0 || channel > 1)) throw new Error("Color channels must be between 0 and 1");
    return [new ppro.Color(red, green, blue, alpha), requested];
  }
  if (requested.type === "mogrtText" && typeof previous?.setText === "function") {
    // Adobe's setText collapses multi-run styling. Preserve it unless the caller explicitly accepts the side effect.
    if (!previous.isUniformStyling() && requested.collapseStyles !== true) throw new Error("Editing mixed-style MoGRT text requires collapseStyles:true");
    requireHostTrue(previous.setText(requested.text), "MoGRT text value");
    return [previous, { type: "mogrtText", text: requested.text }];
  }
  throw new Error(`Unsupported editable effect value for ${param.displayName}`);
}

function effectValueMatches(expected, actual) {
  if (typeof expected === "number") return typeof actual === "number" && Math.abs(actual - expected) <= 1e-6;
  if (typeof expected !== "object") return expected === actual;
  return !!actual && Object.keys(expected).every(key => effectValueMatches(expected[key], actual[key]));
}

function makeAAFOptions(values = {}) {
  if (!values || typeof values !== "object" || Array.isArray(values)) throw new Error("AAF options must be an object");
  const fields = {
    audioFileFormat: ["setAudioFileFormat", value => value === 0 || value === 1],
    bitsPerSample: ["setBitsPerSample", value => [16, 24, 32].includes(value)],
    embedAudio: ["setEmbedAudio", value => typeof value === "boolean"],
    explodeToMono: ["setExplodeToMono", value => typeof value === "boolean"],
    handleFrames: ["setHandleFrames", value => Number.isSafeInteger(value) && value >= 0],
    interleaveWithoutEffects: ["setInterleaveWithoutEffects", value => typeof value === "boolean"],
    mixdownVideo: ["setMixdownVideo", value => typeof value === "boolean"],
    preserveParentFolder: ["setPreserveParentFolder", value => typeof value === "boolean"],
    renderAudioEffects: ["setRenderAudioEffects", value => typeof value === "boolean"],
    sampleRate: ["setSampleRate", value => Number.isSafeInteger(value) && value > 0],
    trimSources: ["setTrimSources", value => typeof value === "boolean"],
    videoMixdownPresetPath: ["setVideoMixdownPresetPath", value => typeof value === "string" && value.length > 0]
  };
  const options = new ppro.AAFExportOptions();
  for (const [key, value] of Object.entries(values)) {
    if (!Object.prototype.hasOwnProperty.call(fields, key) || !fields[key][1](value)) throw new Error(`Invalid AAF export option: ${key}`);
    options[fields[key][0]](value);
    if (options[key] !== value) throw new Error(`Premiere did not apply AAF export option: ${key}`);
  }
  return options;
}

async function newBinItems(bin, priorIds) {
  const items = [];
  for (const item of await bin.getItems()) {
    const id = await itemId(item);
    if (id && !priorIds.has(id)) items.push(item);
  }
  return items;
}

async function binItemIds(bin) {
  return new Set(await Promise.all((await bin.getItems()).map(itemId)));
}

async function captionTrackAt(sequence, index) {
  if (!Number.isInteger(index) || index < 0) throw new Error("Caption track index must be a nonnegative integer");
  if (typeof sequence.getCaptionTrackCount !== "function" || typeof sequence.getCaptionTrack !== "function") {
    throw new Error("Caption track API is unavailable on this Premiere version");
  }
  const count = await sequence.getCaptionTrackCount();
  if (index >= count) throw new Error(`Caption track not found: ${index}`);
  const track = await sequence.getCaptionTrack(index);
  if (!track) throw new Error(`Caption track not found: ${index}`);
  return track;
}

function encoderManager() {
  if (!ppro.EncoderManager || typeof ppro.EncoderManager.getManager !== "function") {
    throw new Error("Premiere EncoderManager API is unavailable on this version");
  }
  const manager = ppro.EncoderManager.getManager();
  if (!manager) throw new Error("Adobe Media Encoder manager is unavailable");
  return manager;
}

async function transcriptJSON(clip) {
  const json = await ppro.Transcript.exportToJSON(clip);
  if (typeof json !== "string" || !json.length) throw new Error("Transcript JSON is unavailable");
  const parsed = JSON.parse(json);
  if (!parsed || typeof parsed !== "object" || !Object.keys(parsed).length) throw new Error("Transcript JSON is empty");
  return { json, parsed };
}

function describeProject(project, requestedPath) {
  verify(!!project && !!project.guid && typeof project.path === "string" && pathKey(project.path) === pathKey(requestedPath), "requested Premiere project identity");
  return { name: project.name, path: project.path, guid: guidString(project.guid) };
}

async function describeSequence(project, sequence) {
  const guid = sequence?.guid && guidString(sequence.guid);
  verify(!!guid && (await project.getSequences()).some(entry => guidString(entry.guid) === guid), "new sequence identity in the project");
  return { name: sequence.name, guid };
}

async function clipsAt(sequence, videoTrackIndex, audioTrackIndex, projectItemId, time) {
  const clips = { video: [], audio: [] };
  const tracks = [
    ["video", videoTrackIndex < await sequence.getVideoTrackCount() ? await sequence.getVideoTrack(videoTrackIndex) : null],
    ["audio", audioTrackIndex < await sequence.getAudioTrackCount() ? await sequence.getAudioTrack(audioTrackIndex) : null]
  ];
  for (const [mediaType, track] of tracks) {
    if (!track) continue;
    const items = track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false);
    for (let index = 0; index < items.length; index++) {
      const item = items[index];
      if ((await item.getStartTime()).ticks !== time.ticks) continue;
      const source = await item.getProjectItem();
      if (source && await itemId(source) === projectItemId) clips[mediaType].push(await summarizeTrackItem(item, index, track.id));
    }
  }
  return clips;
}

function describeMarker(marker) {
  return { name: marker.getName(), type: marker.getType(), comments: marker.getComments(),
    start: timeSnapshot(marker.getStart()), duration: timeSnapshot(marker.getDuration()) };
}

async function timelineRanges(sequence, captureTrackItem) {
  const result = [];
  for (const mediaType of ["video", "audio"]) {
    const count = mediaType === "video" ? await sequence.getVideoTrackCount() : await sequence.getAudioTrackCount();
    for (let index = 0; index < count; index++) {
      const track = mediaType === "video" ? await sequence.getVideoTrack(index) : await sequence.getAudioTrack(index);
      for (const item of track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false)) {
        const source = await item.getProjectItem();
        const range = {
          mediaType, trackId: track.id, projectItemId: source ? await itemId(source) : null,
          startTicks: (await item.getStartTime()).ticks, endTicks: (await item.getEndTime()).ticks,
          inTicks: (await item.getInPoint()).ticks, outTicks: (await item.getOutPoint()).ticks
        };
        if (captureTrackItem) captureTrackItem(range, track, item);
        result.push(range);
      }
    }
  }
  return result;
}

function selectionKey(clip) {
  return JSON.stringify([clip.mediaType, clip.trackId, clip.projectItemId, clip.startTicks]);
}

function timesOverlap(leftStart, leftEnd, rightStart, rightEnd) {
  return BigInt(leftStart) < BigInt(rightEnd) && BigInt(leftEnd) > BigInt(rightStart);
}

function synchronizedCandidate(clip, other) {
  return clip.mediaType !== other.mediaType && clip.projectItemId === other.projectItemId &&
    timesOverlap(clip.startTicks, clip.endTicks, other.startTicks, other.endTicks);
}

function assertClipRange(item, otherClips, start, end) {
  if (BigInt(start) < 0n || BigInt(end) <= BigInt(start)) throw new Error("Clip must occupy a positive interval");
  if (otherClips.some(clip => clip.mediaType === item.mediaType && clip.trackId === item.trackId &&
      timesOverlap(start, end, clip.startTicks, clip.endTicks))) {
    throw new Error("Clip edit would overlap another clip on the target track");
  }
}

function batchTrackItemEdit(args) {
  const moving = args.moveBySeconds !== undefined;
  const trimming = args.trimStartBySeconds !== undefined || args.trimEndBySeconds !== undefined;
  if (moving === trimming) throw new Error("Request either moveBySeconds or trimStartBySeconds/trimEndBySeconds");
  if (moving) {
    const time = tick(args.moveBySeconds);
    const move = BigInt(time.ticks);
    if (move === 0n) throw new Error("moveBySeconds must move clips by at least one tick");
    const shifted = ticks => String(BigInt(ticks) + move);
    return {
      range: clip => ({ ...clip, startTicks: shifted(clip.startTicks), endTicks: shifted(clip.endTicks) }),
      actions: item => [item.createMoveAction(time)],
      // Move the leading clip first to avoid transient collisions on a shared track.
      order: (a, b) => {
        const distance = BigInt(a.original.startTicks) - BigInt(b.original.startTicks);
        if (distance === 0n) return 0;
        return (distance > 0n) === (move > 0n) ? -1 : 1;
      }
    };
  }
  const { trimStartBySeconds = 0, trimEndBySeconds = 0 } = args;
  const head = BigInt(tick(trimStartBySeconds).ticks);
  const tail = BigInt(tick(trimEndBySeconds).ticks);
  if (trimStartBySeconds < 0 || trimEndBySeconds < 0 || (head === 0n && tail === 0n)) {
    throw new Error("Trim offsets must be nonnegative and remove at least one tick");
  }
  return {
    async range(clip, item) {
      const start = BigInt(clip.startTicks), end = BigInt(clip.endTicks);
      const sourceIn = BigInt(clip.inTicks), sourceOut = BigInt(clip.outTicks);
      if (await item.getSpeed() !== 1 || await item.isSpeedReversed() || end - start !== sourceOut - sourceIn) {
        throw new Error("Batch trimming requires forward 1x clips with matching source and timeline durations");
      }
      return { ...clip, startTicks: String(start + head), endTicks: String(end - tail),
        inTicks: String(sourceIn + head), outTicks: String(sourceOut - tail) };
    },
    actions(item, result) {
      const actions = [];
      if (head) actions.push(item.createSetStartAction(ppro.TickTime.createWithTicks(result.startTicks)));
      if (tail) actions.push(item.createSetEndAction(ppro.TickTime.createWithTicks(result.endTicks)));
      return actions;
    }
  };
}

function timelineAfterRemoval(before, selected, ripple) {
  const remaining = before.filter(clip => !selected.has(selectionKey(clip)));
  if (!ripple) return remaining;
  const removed = before.filter(clip => selected.has(selectionKey(clip)));
  const start = BigInt(removed[0].startTicks);
  const end = BigInt(removed[0].endTicks);
  if (removed.some(clip => BigInt(clip.startTicks) !== start || BigInt(clip.endTicks) !== end) || end <= start) {
    throw new Error("Ripple removal requires selected clips covering a single identical positive interval");
  }
  return remaining.map(clip => {
    const clipStart = BigInt(clip.startTicks);
    const clipEnd = BigInt(clip.endTicks);
    if (clipStart < end && clipEnd > start) throw new Error("Ripple removal overlaps a clip outside the selection");
    if (clipStart < end) return clip;
    return { ...clip, startTicks: String(clipStart - (end - start)), endTicks: String(clipEnd - (end - start)) };
  });
}

function sameTimelineRanges(expected, actual) {
  const signature = clips => clips.map(clip => JSON.stringify(clip)).sort().join("\n");
  return signature(expected) === signature(actual);
}

const handlers = {
  async ping(args) { return { pong: true, premiereVersion: host.version, uxpVersion: versions.uxp, bridgeVersion: cfg.bridgeVersion, echo: args || null }; },
  async hostInfo() { return { premiereVersion: host.version, uxpVersion: versions.uxp, bridgeVersion: cfg.bridgeVersion }; },

  async capabilities() {
    const present = (object, method) => typeof object?.[method] === "function";
    const operationAvailability = Object.fromEntries(Object.entries({
      projectState: present(ppro.Project, "getActiveProject"),
      insertProjectItem: present(ppro.SequenceEditor, "getEditor"),
      listMarkers: present(ppro.Markers, "getMarkers"),
      listVideoEffects: present(ppro.VideoFilterFactory, "getMatchNames"),
      listAudioEffects: present(ppro.AudioFilterFactory, "getDisplayNames"),
      listVideoTransitions: present(ppro.TransitionFactory, "getVideoTransitionMatchNames"),
      exportFrame: present(ppro.Exporter, "exportSequenceFrame"),
      exportSequence: present(ppro.EncoderManager, "getManager"),
      exportTimelineInterchangeOTIO: present(ppro.ProjectConverter, "exportAsOpenTimelineIO"),
      exportTimelineInterchangeFCPXML: present(ppro.ProjectConverter, "exportAsFinalCutProXML"),
      exportTimelineInterchangeAAF: present(ppro.ProjectConverter, "exportAAF") && typeof ppro.AAFExportOptions === "function",
      transcribeProjectItem: present(ppro.Transcript, "transcribeClipProjectItem") && present(ppro.Transcript, "exportToJSON"),
      transcriptionLanguages: present(ppro.Transcript, "querySupportedLanguages")
    }).map(([operation, available]) => [operation, available ? "api_present" : "unavailable"]));
    const caps = {
      project: operationAvailability.projectState === "api_present",
      sequenceEditor: operationAvailability.insertProjectItem === "api_present",
      markers: operationAvailability.listMarkers === "api_present",
      videoFilters: operationAvailability.listVideoEffects === "api_present",
      audioFilters: operationAvailability.listAudioEffects === "api_present",
      transitions: operationAvailability.listVideoTransitions === "api_present",
      exporter: operationAvailability.exportFrame === "api_present",
      encoderManager: operationAvailability.exportSequence === "api_present",
      projectConverter: ["OTIO", "FCPXML", "AAF"].some(format => operationAvailability[`exportTimelineInterchange${format}`] === "api_present"),
      transcript: operationAvailability.transcribeProjectItem === "api_present",
      metadata: !!ppro.Metadata,
      hybridHostPossible: Number(String(host.version).split(".")[0]) >= 26,
      operationAvailability
    };
    if (present(ppro.Utils, "isAEInstalled")) {
      try { caps.isAEInstalled = await ppro.Utils.isAEInstalled(); }
      catch (error) { caps.aeDiscoveryError = String(error.message || error); }
    }
    return caps;
  },

  async createProject(args) {
    pathKey(args.path);
    const p = await ppro.Project.createProject(args.path);
    return describeProject(p, args.path);
  },
  async openProject(args) {
    pathKey(args.path);
    const p = await ppro.Project.open(args.path);
    return describeProject(p, args.path);
  },
  async saveProject(args) {
    const p = await activeProject(args);
    const path = p.path;
    const expected = pathKey(path);
    requireHostTrue(await p.save(), "Save project");
    verify(pathKey(p.path) === expected, "saved project identity");
    if (typeof ppro.Project.isProject === "function") verify(ppro.Project.isProject(path) === true, "saved project opens as a Premiere project");
    return { saved: true, path, guid: guidString(p.guid) };
  },
  async saveProjectAs(args) {
    const p = await activeProject(args);
    const expected = pathKey(args.path);
    requireHostTrue(await p.saveAs(args.path), "Save project as");
    verify(pathKey(p.path) === expected, "save-as project path");
    if (typeof ppro.Project.isProject === "function") verify(ppro.Project.isProject(p.path) === true, "project copy opens as a Premiere project");
    return { saved: true, path: p.path, guid: guidString(p.guid) };
  },
  async closeProject(args) {
    if (typeof args.projectGuid !== "string" || !args.projectGuid) {
      throw new Error("Closing a project requires an explicit projectGuid");
    }
    const project = await activeProject(args);
    verify(pathKey(project.path) === pathKey(args.expectedPath), "project path before close");
    const options = new ppro.CloseProjectOptions()
      .setPromptIfDirty(true)
      .setShowCancelButton(true)
      .setSaveWorkspace(false);
    if (args.saveBeforeClose === true) requireHostTrue(await project.save(), "Save project before close");
    requireHostTrue(await project.close(options), "Close project");
    verify(!await ppro.Project.getProject(ppro.Guid.fromString(args.projectGuid)), "closed project is no longer open");
    return { closed: true, guid: args.projectGuid };
  },

  async projectState(args) {
    const p = await activeProject(args);
    const seqs = await p.getSequences();
    const active = await p.getActiveSequence();
    return {
      project: { name: p.name, path: p.path, guid: guidString(p.guid) },
      activeSequenceGuid: active ? guidString(active.guid) : null,
      sequences: await Promise.all(seqs.map(async s => ({
        name: s.name, guid: guidString(s.guid),
        videoTracks: await s.getVideoTrackCount(), audioTracks: await s.getAudioTrackCount(),
        endSeconds: (await s.getEndTime()).seconds
      })))
    };
  },

  async listProjectItems(args) {
    const p = await activeProject(args); const out = [];
    await walkItems(await p.getRootItem(), out);
    return out;
  },

  async importFiles(args) {
    const p = await activeProject(args);
    const bin = await targetBin(p, args.targetBinId);
    if (!Array.isArray(args.paths) || !args.paths.length) throw new Error("Import requires at least one media path");
    const required = new Map();
    for (const path of args.paths) {
      const key = pathKey(path);
      required.set(key, (required.get(key) || 0) + 1);
    }
    const priorIds = await binItemIds(bin);
    requireHostTrue(await p.importFiles(args.paths, args.suppressUI !== false, bin, args.asNumberedStills === true), "Import media");
    const imported = [];
    for (const item of await newBinItems(bin, priorIds)) {
      const clip = ppro.ClipProjectItem.cast(item);
      if (!clip || await clip.isOffline()) continue;
      const path = await clip.getMediaFilePath();
      if (!path) continue;
      const key = pathKey(path);
      if (!required.has(key)) continue;
      const count = required.get(key);
      if (count === 1) required.delete(key);
      else required.set(key, count - 1);
      imported.push({ projectItemId: await itemId(item), mediaPath: path });
    }
    verify(required.size === 0, `new online imported media missing: ${Array.from(required.keys()).join(", ")}`);
    return { imported: true, items: imported };
  },

  async renameProjectItem(args) {
    const p = await activeProject(args); const item = await findProjectItem(p, args.projectItemId);
    if (typeof args.name !== "string" || !args.name) throw new Error("Project item name must be a nonempty string");
    transact(p, () => ppro.ProjectItem.cast(item).createSetNameAction(args.name), "Rename project item");
    const actual = await findProjectItem(p, args.projectItemId);
    verify(actual.name === args.name, "project item name");
    return { id: await itemId(actual), name: actual.name };
  },

  async setProjectItemLabel(args) {
    const p = await activeProject(args); const item = await findProjectItem(p, args.projectItemId);
    if (!Number.isInteger(args.colorLabelIndex) || args.colorLabelIndex < 0) throw new Error("Invalid color label index");
    transact(p, () => ppro.ProjectItem.cast(item).createSetColorLabelAction(args.colorLabelIndex), "Set project item label");
    const colorLabelIndex = await ppro.ProjectItem.cast(await findProjectItem(p, args.projectItemId)).getColorLabelIndex();
    verify(colorLabelIndex === args.colorLabelIndex, "project item label");
    return { id: await itemId(item), colorLabelIndex };
  },

  async moveProjectItem(args) {
    const p = await activeProject(args); const item = await findProjectItem(p, args.projectItemId); const dest = await targetBin(p, args.targetBinId);
    const parent = await ppro.ProjectItem.cast(item).getParentBin();
    transact(p, () => parent.createMoveItemAction(ppro.ProjectItem.cast(item), dest), "Move project item");
    verify((await binItemIds(dest)).has(await itemId(item)), "project item in requested destination bin");
    return { ok: true, projectItemId: await itemId(item), targetBinId: args.targetBinId ?? null };
  },

  async removeProjectItem(args) {
    const p = await activeProject(args); const item = await findProjectItem(p, args.projectItemId); const parent = await ppro.ProjectItem.cast(item).getParentBin();
    const id = await itemId(item);
    transact(p, () => parent.createRemoveItemAction(ppro.ProjectItem.cast(item)), "Remove project item");
    verify(!(await binItemIds(parent)).has(id), "project item removed from its parent");
    return { ok: true, removedProjectItemId: id };
  },

  async attachProxy(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    const expected = pathKey(args.mediaPath);
    const hiRes = args.isHiRes === true;
    requireHostTrue(await clip.attachProxy(args.mediaPath, hiRes, args.makeAlternateLinkInTeamProjects === true), "Attach proxy/media");
    const path = hiRes ? await clip.getMediaFilePath() : await clip.getProxyPath();
    verify(!!path && pathKey(path) === expected, "attached proxy/media path");
    return { attached: true, mediaPath: path };
  },

  async changeMediaPath(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    const expected = pathKey(args.newPath);
    requireHostTrue(await clip.changeMediaFilePath(args.newPath, args.overrideCompatibilityCheck === true), "Relink media");
    const path = await clip.getMediaFilePath();
    verify(!!path && pathKey(path) === expected && (await clip.isOffline()) === false, "online relinked media path");
    return { changed: true, mediaPath: path };
  },

  async refreshMedia(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    requireHostTrue(await clip.refreshMedia(), "Refresh media");
    return { refreshed: true, mediaPath: await clip.getMediaFilePath(), offline: await clip.isOffline(), verification: "media_state_read" };
  },

  async createSubclip(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    if (!clip.createSubClipAction) throw new Error("createSubClipAction requires Premiere 26.3+");
    transact(p, () => clip.createSubClipAction(String(args.name), tick(args.startSeconds), tick(args.endSeconds), args.hasHardBoundaries !== false, {takeVideo: args.takeVideo !== false, takeAudio: args.takeAudio !== false}), "Create subclip"); return { ok: true };
  },

  async transcribeProjectItem(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    if (!ppro.Transcript) throw new Error("Transcript API unavailable");
    const options = {};
    if (args.languageCode !== undefined) {
      if (typeof args.languageCode !== "string" || !/^[a-z]{2}-[A-Z]{2}$/.test(args.languageCode)) throw new Error("Invalid transcription language code");
      if (typeof ppro.Transcript.querySupportedLanguages === "function" &&
          !(await ppro.Transcript.querySupportedLanguages()).some(language => language.languageCode === args.languageCode)) {
        throw new Error(`Unsupported transcription language: ${args.languageCode}`);
      }
      if (typeof ppro.Transcript.isLanguagePackAvailable === "function" && !await ppro.Transcript.isLanguagePackAvailable(args.languageCode)) {
        throw new Error(`Transcription language pack is unavailable: ${args.languageCode}`);
      }
      options.language = args.languageCode;
    }
    requireHostTrue(await ppro.Transcript.transcribeClipProjectItem(clip, options), "Transcribe project item");
    const { json } = await transcriptJSON(clip);
    return { started: true, hasTranscript: true, requestedLanguage: options.language || null, json };
  },

  async exportTranscript(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    if (!ppro.Transcript) throw new Error("Transcript API unavailable");
    if (typeof ppro.Transcript.hasTranscript === "function" && !await ppro.Transcript.hasTranscript(clip)) {
      return { json: null, hasTranscript: false };
    }
    const { json } = await transcriptJSON(clip);
    return { json, hasTranscript: true };
  },

  async importTranscriptJSON(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    if (!ppro.Transcript) throw new Error("Transcript API unavailable");
    const segments = ppro.Transcript.importFromJSON(String(args.json));
    transact(p, () => ppro.Transcript.createImportTextSegmentsAction(segments, clip), "Import transcript");
    return { ok: true };
  },

  async transcriptionLanguages(args) {
    const transcript = ppro.Transcript;
    if (typeof transcript?.querySupportedLanguages !== "function") {
      throw new Error("Transcript.querySupportedLanguages unavailable");
    }
    const supported = transcript.querySupportedLanguages();
    if (!Array.isArray(supported)) throw new Error("Invalid transcription language catalog");
    if (args?.includePackAvailability !== true) return { supported };
    const packAvailability = typeof transcript.isLanguagePackAvailable === "function"
      ? Object.fromEntries(supported.map(({ languageCode }) => {
          const installed = transcript.isLanguagePackAvailable(languageCode);
          if (typeof installed !== "boolean") throw new Error("Invalid language pack availability");
          return [languageCode, installed];
        }))
      : null;
    return { supported, packAvailability };
  },

  async createBin(args) {
    const p = await activeProject(args); const bin = await targetBin(p, args.parentBinId);
    if (typeof args.name !== "string" || !args.name) throw new Error("Bin name must be a nonempty string");
    const before = await binItemIds(bin);
    transact(p, () => bin.createBinAction(args.name, args.makeUnique !== false), `Create bin ${args.name}`);
    const added = (await newBinItems(bin, before)).filter(item => ppro.FolderItem.cast(item));
    verify(added.length === 1 && (added[0].name === args.name || args.makeUnique !== false), "new bin under the requested parent");
    return { ok: true, id: await itemId(added[0]), name: added[0].name };
  },

  async createSequence(args) {
    const p = await activeProject(args);
    let seq;
    if (args.presetPath && p.createSequenceWithPresetPath) seq = await p.createSequenceWithPresetPath(args.name, args.presetPath);
    else seq = await p.createSequence(args.name, args.presetPath || "");
    return describeSequence(p, seq);
  },

  async createSequenceFromMedia(args) {
    const p = await activeProject(args); const bin = await targetBin(p, args.targetBinId);
    const clips = [];
    for (const id of (args.projectItemIds || [])) clips.push(ppro.ClipProjectItem.cast(await findProjectItem(p, id)));
    const seq = await p.createSequenceFromMedia(args.name, clips, bin);
    return describeSequence(p, seq);
  },

  async duplicateSequence(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const existing = new Set((await p.getSequences()).map(sequence => guidString(sequence.guid)));
    transact(p, () => s.createCloneAction(), "Duplicate sequence");
    const added = (await p.getSequences()).filter(sequence => !existing.has(guidString(sequence.guid)));
    verify(added.length === 1, "one new sequence after duplicate");
    return describeSequence(p, added[0]);
  },

  async openSequence(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    requireHostTrue(await p.openSequence(s), "Open sequence");
    verify(guidString((await p.getActiveSequence())?.guid) === guidString(s.guid), "opened sequence is active");
    return { opened: true, sequenceGuid: guidString(s.guid) };
  },
  async setActiveSequence(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    requireHostTrue(await p.setActiveSequence(s), "Set active sequence");
    verify(guidString((await p.getActiveSequence())?.guid) === guidString(s.guid), "active sequence identity");
    return { active: true, sequenceGuid: guidString(s.guid) };
  },
  async deleteSequence(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const guid = guidString(s.guid);
    requireHostTrue(await p.deleteSequence(s), "Delete sequence");
    verify(!(await p.getSequences()).some(sequence => guidString(sequence.guid) === guid), "deleted sequence is absent from the project");
    return { deleted: true, sequenceGuid: guid };
  },
  async closeSequence(args) {
    const p = await activeProject(args);
    if (!p.closeSequence) throw new Error("closeSequence requires Premiere 26.2+");
    const s = await sequenceByGuid(p, args.sequenceGuid);
    const guid = guidString(s.guid);
    const wasActive = guidString((await p.getActiveSequence())?.guid) === guid;
    requireHostTrue(await p.closeSequence(s), "Close sequence");
    if (wasActive) verify(guidString((await p.getActiveSequence())?.guid) !== guid, "closed sequence is no longer active");
    return { closed: true, sequenceGuid: guid, verification: wasActive ? "active_sequence_changed" : "host_acceptance_only" };
  },

  async getSequenceSettings(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid); const st = await s.getSettings();
    const rect = await st.getVideoFrameRect(); const fr = st.getVideoFrameRate ? await st.getVideoFrameRate() : null;
    return {
      editingMode: await st.getEditingMode(), maximumBitDepth: await st.getMaximumBitDepth(), maxRenderQuality: await st.getMaxRenderQuality(),
      compositeInLinearColor: await st.getCompositeInLinearColor(), videoFrameRect: rect ? {width:rect.width, height:rect.height} : null,
      videoPixelAspectRatio: await st.getVideoPixelAspectRatio(), videoFrameRate: fr ? fr.value : null,
      previewCodec: await st.getPreviewCodec(), previewFileFormat: await st.getPreviewFileFormat()
    };
  },

  async setSequenceQuality(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid); const st = await s.getSettings();
    const settings = [
      ["EditingMode", "editingMode", "string"],
      ["MaximumBitDepth", "maximumBitDepth", "boolean"],
      ["MaxRenderQuality", "maxRenderQuality", "boolean"],
      ["CompositeInLinearColor", "compositeInLinearColor", "boolean"]
    ].filter(([, field]) => args[field] !== undefined);
    if (!settings.length) throw new Error("No sequence quality settings supplied");
    for (const [suffix, field, type] of settings) {
      if (typeof args[field] !== type) throw new Error(`${field} must be a ${type}`);
      requireHostTrue(await st[`set${suffix}`](args[field]), `Set sequence quality ${field}`);
    }
    transact(p, () => s.createSetSettingsAction(st), "Set sequence quality");
    const actual = await s.getSettings();
    const values = {};
    for (const [suffix, field] of settings) {
      values[field] = await actual[`get${suffix}`]();
      verify(values[field] === args[field], `sequence quality ${field}`);
    }
    return { ok: true, settings: values };
  },

  async renameTrack(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const tr = args.mediaType === "audio" ? await s.getAudioTrack(Number(args.trackIndex)) : (args.mediaType === "caption" ? await s.getCaptionTrack(Number(args.trackIndex)) : await s.getVideoTrack(Number(args.trackIndex)));
    if (!tr.createSetNameAction) throw new Error("Track rename requires Premiere 26.3+");
    transact(p, () => tr.createSetNameAction(String(args.name)), "Rename track"); return { ok: true, name: tr.name };
  },

  async listCaptionTracks(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (typeof s.getCaptionTrackCount !== "function" || typeof s.getCaptionTrack !== "function") {
      return { supported: false, tracks: [] };
    }
    const tracks = [];
    const count = await s.getCaptionTrackCount();
    for (let index = 0; index < count; index++) {
      const tr = await s.getCaptionTrack(index);
      tracks.push({ index, id: tr.id, name: tr.name, muted: await tr.isMuted() });
    }
    return { supported: true, tracks };
  },

  async setCaptionTrackMute(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (typeof args.muted !== "boolean") throw new Error("Caption track mute requires a boolean state");
    const tr = await captionTrackAt(s, args.trackIndex);
    if (typeof tr.setMute !== "function") throw new Error("Caption track mute API is unavailable");
    requireHostTrue(await tr.setMute(args.muted), "Set caption track mute state");
    const readback = await captionTrackAt(s, args.trackIndex);
    verify((await readback.isMuted()) === args.muted, "caption track mute state");
    return { index: args.trackIndex, muted: args.muted };
  },

  async renameCaptionTrack(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (typeof args.name !== "string" || !args.name.trim()) throw new Error("Caption track name must be nonempty text");
    const tr = await captionTrackAt(s, args.trackIndex);
    if (typeof tr.createSetNameAction !== "function") throw new Error("Caption track rename API is unavailable");
    transact(p, () => tr.createSetNameAction(args.name), "Rename caption track");
    const readback = await captionTrackAt(s, args.trackIndex);
    verify(readback.name === args.name, "caption track name");
    return { ok: true, index: args.trackIndex, name: readback.name };
  },

  async listTimeline(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const videos = [], audios = [];
    for (let t = 0; t < await s.getVideoTrackCount(); t++) {
      const tr = await s.getVideoTrack(t); const items = tr.getTrackItems(ppro.Constants.TrackItemType.CLIP, false);
      videos.push({ index: t, name: tr.name, muted: await tr.isMuted(), items: await Promise.all(items.map((x, i) => summarizeTrackItem(x, i, tr.id))) });
    }
    for (let t = 0; t < await s.getAudioTrackCount(); t++) {
      const tr = await s.getAudioTrack(t); const items = tr.getTrackItems(ppro.Constants.TrackItemType.CLIP, false);
      audios.push({ index: t, name: tr.name, muted: await tr.isMuted(), items: await Promise.all(items.map((x, i) => summarizeTrackItem(x, i, tr.id))) });
    }
    return { sequence: { name: s.name, guid: guidString(s.guid) }, videoTracks: videos, audioTracks: audios };
  },

  async insertProjectItem(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const pi = await findProjectItem(p, args.projectItemId);
    if (args.timeTicks !== undefined && (typeof args.timeTicks !== "string" || !/^\d+$/.test(args.timeTicks))) {
      throw new Error("timeTicks must be a nonnegative integer string from native timeline readback");
    }
    if (args.timeTicks !== undefined && args.timeSeconds !== undefined) throw new Error("Supply one insertion time representation");
    const at = args.timeTicks === undefined ? tick(args.timeSeconds) : ppro.TickTime.createWithTicks(args.timeTicks);
    const { videoTrackIndex = 0, audioTrackIndex = 0 } = args;
    if (![videoTrackIndex, audioTrackIndex].every(index => Number.isInteger(index) && index >= 0)) throw new Error("Target track indexes must be nonnegative integers");
    if (args.mode !== undefined && !["overwrite", "insert"].includes(args.mode)) throw new Error("Unknown clip insertion mode");
    const before = await clipsAt(s, videoTrackIndex, audioTrackIndex, args.projectItemId, at);
    const action = () => {
      const editor = ppro.SequenceEditor.getEditor(s);
      return args.mode === "overwrite"
        ? editor.createOverwriteItemAction(pi, at, videoTrackIndex, audioTrackIndex)
        : editor.createInsertProjectItemAction(pi, at, videoTrackIndex, audioTrackIndex, args.limitShift === true);
    };
    transact(p, action, `${args.mode === "overwrite" ? "Overwrite" : "Insert"} project item`);
    const clips = await clipsAt(s, videoTrackIndex, audioTrackIndex, args.projectItemId, at);
    const videoAdded = clips.video.length > before.video.length;
    const audioAdded = clips.audio.length > before.audio.length;
    verify(videoAdded || audioAdded, "new clip at the source, timeline time and target track");
    if (args.requireVideo === true) verify(videoAdded, "new video clip on target track");
    if (args.requireAudio === true) verify(audioAdded, "new audio clip on target track");
    return { ok: true, clips, videoAdded, audioAdded };
  },

  async setProjectItemInOut(args) {
    const p = await activeProject(args); const clip = ppro.ClipProjectItem.cast(await findProjectItem(p, args.projectItemId));
    const start = tick(args.inSeconds);
    const end = tick(args.outSeconds);
    if (start.seconds < 0 || end.seconds <= start.seconds) throw new Error("Clip out point must follow its nonnegative in point");
    const mediaType = ppro.Constants.MediaType.ANY;
    if (!clip?.getInPoint || !clip.getOutPoint || mediaType === undefined) throw new Error("Clip in/out readback is unavailable");
    transact(p, () => clip.createSetInOutPointsAction(start, end), "Set project item in/out");
    const inPoint = timeSnapshot(await clip.getInPoint(mediaType));
    const outPoint = timeSnapshot(await clip.getOutPoint(mediaType));
    verify(inPoint.ticks === start.ticks && outPoint.ticks === end.ticks, "project item in and out points");
    return { inPoint, outPoint };
  },

  async editTrackItem(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const { track, item, index } = await timelineItem(s, args);
    const actions = [];
    const expected = {};
    const edits = [
      ["startSeconds", "start", "createSetStartAction"],
      ["endSeconds", "end", "createSetEndAction"],
      ["inSeconds", "inPoint", "createSetInPointAction"],
      ["outSeconds", "outPoint", "createSetOutPointAction"]
    ];
    for (const [field, name, method] of edits) {
      if (args[field] === undefined) continue;
      if (args.moveBySeconds !== undefined) throw new Error("A move must be requested separately from explicit start/end/in/out edits");
      const time = tick(args[field]);
      expected[name] = time.ticks;
      actions.push(() => item[method](time));
    }
    if (args.moveBySeconds !== undefined) {
      const delta = tick(args.moveBySeconds);
      expected.start = (await item.getStartTime()).add(delta).ticks;
      expected.end = (await item.getEndTime()).add(delta).ticks;
      expected.inPoint = (await item.getInPoint()).ticks;
      expected.outPoint = (await item.getOutPoint()).ticks;
      actions.push(() => item.createMoveAction(delta));
    }
    if (args.disabled !== undefined) {
      if (typeof args.disabled !== "boolean") throw new Error("disabled must be a boolean");
      actions.push(() => item.createSetDisabledAction(args.disabled));
    }
    if (args.name !== undefined) {
      if (typeof args.name !== "string" || !args.name) throw new Error("name must be a nonempty string");
      actions.push(() => item.createSetNameAction(args.name));
    }
    let preservedRanges = null;
    let originalRange = null;
    if (Object.keys(expected).length) {
      const original = await summarizeTrackItem(item, index, track.id);
      originalRange = { mediaType: args.mediaType || "video", trackId: track.id, projectItemId: original.projectItemId,
        startTicks: original.times.start.ticks, endTicks: original.times.end.ticks };
      const snapshots = await timelineRanges(s);
      const key = selectionKey(originalRange);
      verify(snapshots.filter(clip => selectionKey(clip) === key).length === 1, "stable clip range before editing");
      preservedRanges = snapshots.filter(clip => selectionKey(clip) !== key);
      if (preservedRanges.some(clip => synchronizedCandidate(originalRange, clip))) {
        throw new Error("A synchronized A/V candidate requires a verified linked edit");
      }
      assertClipRange(originalRange, preservedRanges, expected.start ?? originalRange.startTicks, expected.end ?? originalRange.endTicks);
    }
    transact(p, () => actions.map(create => create()), "Edit track item");
    const selector = args.itemSelector;
    const located = selector ? await timelineItem(s, {
      mediaType: args.mediaType, itemSelector: { ...selector, startTicks: expected.start ?? selector.startTicks }
    }) : { track, item, index };
    const actual = await summarizeTrackItem(located.item, located.index, located.track.id);
    for (const [key, ticks] of Object.entries(expected)) verify(actual.times[key].ticks === ticks, `clip ${key}`);
    if (preservedRanges) {
      const writtenRange = { ...originalRange, startTicks: actual.times.start.ticks, endTicks: actual.times.end.ticks };
      const key = selectionKey(writtenRange);
      const snapshots = await timelineRanges(s);
      verify(snapshots.filter(clip => selectionKey(clip) === key).length === 1, "stable edited clip range");
      verify(sameTimelineRanges(preservedRanges, snapshots.filter(clip => selectionKey(clip) !== key)), "unrelated timeline ranges");
      assertClipRange(writtenRange, preservedRanges, writtenRange.startTicks, writtenRange.endTicks);
    }
    if (args.disabled !== undefined) verify(actual.disabled === args.disabled, "clip disabled state");
    if (args.name !== undefined) verify(actual.name === args.name, "clip name");
    return actual;
  },

  async editTrackItems(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (typeof p.lockedAccess !== "function" || typeof p.executeTransaction !== "function") {
      throw new Error("Batch clip editing requires Premiere project lockedAccess and executeTransaction");
    }
    if (!Array.isArray(args.items) || !args.items.length || args.items.length > 1000) {
      throw new Error("Batch clip editing requires between 1 and 1000 explicit clip identities from listTimeline");
    }
    const edit = batchTrackItemEdit(args);
    const selected = new Map();
    for (const selector of args.items) {
      if (!selector || !["video", "audio"].includes(selector.mediaType)) throw new Error("Each clip identity must specify its media type");
      validateItemSelector(selector);
      if (typeof selector.endTicks !== "string" || !/^-?\d+$/.test(selector.endTicks)) {
        throw new Error("Each batch clip identity requires endTicks from listTimeline times.end.ticks");
      }
      const key = selectionKey(selector);
      if (selected.has(key)) throw new Error("Duplicate clip identity in batch edit");
      selected.set(key, { endTicks: selector.endTicks, matches: [] });
    }
    const before = await timelineRanges(s, (original, track, item) => {
      const target = selected.get(selectionKey(original));
      if (target) target.matches.push({ original, track, item });
    });
    const unrelated = before.filter(clip => !selected.has(selectionKey(clip)));
    const expected = [...unrelated];
    const changes = [];
    for (const { endTicks, matches } of selected.values()) {
      if (matches.length !== 1) throw new Error(`itemSelector resolved to ${matches.length} clips; refresh listTimeline`);
      const [{ original, track, item }] = matches;
      if (original.endTicks !== endTicks) throw new Error("The selected clip end changed; refresh listTimeline");
      if (unrelated.some(clip => synchronizedCandidate(original, clip))) {
        throw new Error("Batch edit must include overlapping same-source A/V candidates from listTimeline");
      }
      const result = await edit.range(original, item);
      assertClipRange(result, expected, result.startTicks, result.endTicks);
      expected.push(result);
      changes.push({ track, item, original, result });
    }
    const actionOrder = edit.order ? [...changes].sort(edit.order) : changes;
    transact(p, () => {
      if (actionOrder.some(({ track }) => track.locked === true)) throw new Error("Batch clip edit target track is locked");
      return actionOrder.flatMap(({ item, result }) => edit.actions(item, result));
    }, "Edit selected track items");
    const actual = await timelineRanges(s);
    verify(sameTimelineRanges(expected, actual), "selected and unrelated A/V clip timeline and source ranges");
    const actualByKey = new Map(actual.map(clip => [selectionKey(clip), clip]));
    return { editedCount: changes.length, items: changes.map(({ result }) => actualByKey.get(selectionKey(result))) };
  },

  async duplicateTrackItem(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const { track, item, index, trackIndex } = await timelineItem(s, args);
    const source = await summarizeTrackItem(item, index, track.id);
    if (!source.projectItemId) throw new Error("Clip has no verifiable project item identity");
    const offset = tick(args.timeOffsetSeconds);
    const shift = BigInt(offset.ticks);
    const destinationStart = BigInt(source.times.start.ticks) + shift;
    const destinationEnd = BigInt(source.times.end.ticks) + shift;
    if (destinationStart < 0) throw new Error("Duplicated clip must start on or after sequence zero");
    const { mediaType = "video", trackOffset = 0 } = args;
    if (!Number.isInteger(trackOffset) || trackIndex + trackOffset < 0) throw new Error("Invalid duplicate destination track offset");
    const destination = trackOffset === 0 ? track : mediaType === "video"
      ? await s.getVideoTrack(trackIndex + trackOffset) : await s.getAudioTrack(trackIndex + trackOffset);
    if (!destination) throw new Error("Duplicate destination track does not exist");
    for (const existing of destination.getTrackItems(ppro.Constants.TrackItemType.CLIP, false)) {
      if (BigInt((await existing.getStartTime()).ticks) < destinationEnd && BigInt((await existing.getEndTime()).ticks) > destinationStart) {
        throw new Error("Duplicated clip would overlap existing timeline media");
      }
    }
    const editor = ppro.SequenceEditor.getEditor(s);
    const action = () => ppro.SequenceEditor.getEditor(s).createCloneTrackItemAction(item, offset,
      mediaType === "video" ? trackOffset : 0, mediaType === "audio" ? trackOffset : 0, false, false);
    transact(p, action, "Duplicate track item");
    const original = await timelineItem(s, { mediaType, itemSelector: source.itemSelector });
    const located = await timelineItem(s, {
      mediaType, itemSelector: { trackId: destination.id, projectItemId: source.projectItemId, startTicks: String(destinationStart) }
    });
    const actual = await summarizeTrackItem(located.item, located.index, destination.id);
    verify((await original.item.getEndTime()).ticks === source.times.end.ticks &&
      actual.times.end.ticks === String(destinationEnd) && actual.times.inPoint.ticks === source.times.inPoint.ticks &&
      actual.times.outPoint.ticks === source.times.outPoint.ticks, "original and duplicate track item ranges");
    return { ok: true, clip: actual };
  },

  async removeTrackItems(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (!Array.isArray(args.items) || !args.items.length) throw new Error("Remove track items requires explicit clip identities");
    if (args.ripple !== undefined && typeof args.ripple !== "boolean") throw new Error("ripple must be a boolean");
    const selected = new Set();
    const clips = [];
    for (const selector of args.items) {
      if (!selector || !["video", "audio"].includes(selector.mediaType)) throw new Error("Each clip identity must specify its media type");
      const key = selectionKey(selector);
      if (selected.has(key)) throw new Error("Duplicate clip identity in removal request");
      const { item } = await timelineItem(s, { mediaType: selector.mediaType, itemSelector: selector });
      clips.push(item);
      selected.add(key);
    }
    const expected = timelineAfterRemoval(await timelineRanges(s), selected, args.ripple === true);
    const editor = ppro.SequenceEditor.getEditor(s);
    ppro.TrackItemSelection.createEmptySelection(selection => {
      for (const item of clips) requireHostTrue(selection.addItem(item, false), "Select track item for removal");
      const action = () => editor.createRemoveItemsAction(selection, args.ripple === true, ppro.Constants.MediaType.VIDEO, false);
      transact(p, action, "Remove track items");
    });
    verify(sameTimelineRanges(expected, await timelineRanges(s)), "clip removal and remaining timeline ranges");
    return { removedCount: clips.length, ripple: args.ripple === true };
  },

  async setTrackMute(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (typeof args.muted !== "boolean" || !Number.isInteger(args.trackIndex) || args.trackIndex < 0) throw new Error("Track mute requires a boolean state and a nonnegative track index");
    if (args.mediaType !== undefined && !["audio", "video"].includes(args.mediaType)) throw new Error("Unsupported track media type");
    const tr = args.mediaType === "audio" ? await s.getAudioTrack(Number(args.trackIndex)) : await s.getVideoTrack(Number(args.trackIndex));
    requireHostTrue(await tr.setMute(args.muted), "Set track mute state");
    const muted = await tr.isMuted();
    verify(muted === args.muted, "track mute state");
    return { muted };
  },

  async listMarkers(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    return (await ppro.Markers.getMarkers(s)).getMarkers().map(describeMarker);
  },

  async addMarker(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const markers = await ppro.Markers.getMarkers(s);
    const name = args.name ?? "Marker";
    const type = args.markerType ?? ppro.Marker?.MARKER_TYPE_COMMENT ?? "Comment";
    const comments = args.comments ?? "";
    const start = tick(args.startSeconds);
    const duration = tick(args.durationSeconds ?? 0);
    if (![name, type, comments].every(value => typeof value === "string") || start.seconds < 0 || duration.seconds < 0) throw new Error("Invalid marker properties");
    const matches = rows => rows.map(describeMarker).filter(row => row.name === name && row.type === type &&
      row.comments === comments && row.start.ticks === start.ticks && row.duration.ticks === duration.ticks);
    const before = matches(markers.getMarkers()).length;
    transact(p, () => markers.createAddMarkerAction(name, type, start, duration, comments), "Add marker");
    const actual = matches((await ppro.Markers.getMarkers(s)).getMarkers());
    verify(actual.length === before + 1, "new marker with requested properties");
    return { ok: true, marker: actual[actual.length - 1] };
  },

  async setSequenceRange(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const inTime = args.inSeconds === undefined ? null : tick(args.inSeconds);
    const outTime = args.outSeconds === undefined ? null : tick(args.outSeconds);
    if (inTime && outTime && inTime.seconds > outTime.seconds) throw new Error("Sequence in point must precede the out point");
    const actions = [];
    if (inTime) actions.push(() => s.createSetInPointAction(inTime));
    if (outTime) actions.push(() => s.createSetOutPointAction(outTime));
    transact(p, () => actions.map(create => create()), "Set sequence range");
    const actualIn = timeSnapshot(await s.getInPoint());
    const actualOut = timeSnapshot(await s.getOutPoint());
    if (inTime) verify(actualIn.ticks === inTime.ticks, "sequence in point");
    if (outTime) verify(actualOut.ticks === outTime.ticks, "sequence out point");
    return { ok: true, inPoint: actualIn, outPoint: actualOut };
  },
  async setPlayhead(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const expected = tick(args.seconds);
    requireHostTrue(await s.setPlayerPosition(expected), "Set sequence playhead");
    const position = timeSnapshot(await s.getPlayerPosition());
    verify(position.ticks === expected.ticks, "sequence playhead position");
    return { ok: true, position };
  },

  async listVideoEffects() { return { displayNames: await ppro.VideoFilterFactory.getDisplayNames(), matchNames: await ppro.VideoFilterFactory.getMatchNames() }; },
  async listAudioEffects() { return { displayNames: await ppro.AudioFilterFactory.getDisplayNames() }; },
  async listVideoTransitions() { return { matchNames: await ppro.TransitionFactory.getVideoTransitionMatchNames() }; },

  async getComponents(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const { item } = await timelineItem(s, args);
    return await componentSnapshot(await item.getComponentChain());
  },

  async addEffect(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const { item } = await timelineItem(s, args);
    const chain = await item.getComponentChain(); let component;
    if ((args.mediaType || "video") === "audio") component = await ppro.AudioFilterFactory.createComponentByDisplayName(args.displayName, item);
    else component = await ppro.VideoFilterFactory.createComponent(args.matchName);
    if (!component) throw new Error("Premiere did not create the requested effect");
    const matchName = (args.mediaType || "video") === "audio" ? null : args.matchName;
    const count = chain.getComponentCount();
    transact(p, () => chain.createAppendComponentAction(component), "Add effect");
    const components = await componentSnapshot(await item.getComponentChain());
    verify(components.length === count + 1 && (matchName ? components[count].matchName === matchName :
      components[count].displayName === args.displayName), "new effect at the end of the component chain");
    return { ok: true, components };
  },

  async setEffectParam(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const { item } = await timelineItem(s, args);
    if (!Number.isInteger(args.componentIndex) || !Number.isInteger(args.paramIndex) || args.componentIndex < 0 || args.paramIndex < 0) {
      throw new Error("Effect component and parameter indexes must be nonnegative integers");
    }
    const chain = await item.getComponentChain();
    const component = chain.getComponentAtIndex(args.componentIndex);
    if (!component || (args.componentMatchName && await component.getMatchName() !== args.componentMatchName)) throw new Error("Effect component changed; refresh getComponents");
    const param = component.getParam(args.paramIndex);
    if (!param || (args.paramDisplayName && param.displayName !== args.paramDisplayName)) throw new Error("Effect parameter changed; refresh getComponents");
    for (const field of ["timeVarying", "addKeyframe", "removeKeyframe"]) {
      if (args[field] !== undefined && typeof args[field] !== "boolean") throw new Error(`${field} must be a boolean`);
    }
    if (args.interpolation !== undefined && (args.value !== undefined || args.timeVarying !== undefined)) {
      throw new Error("Interpolation edits require a separate value or animation-state operation");
    }
    if (args.removeKeyframe === true && args.timeVarying !== undefined) throw new Error("Remove the keyframe separately from changing animation state");
    if (args.interpolation !== undefined && args.addKeyframe) throw new Error("Set interpolation after adding the keyframe");
    if (args.removeKeyframe === true || args.interpolation !== undefined && !args.addKeyframe) {
      if (args.removeKeyframe === true && (args.interpolation !== undefined || args.value !== undefined || args.addKeyframe)) {
        throw new Error("Keyframe removal cannot be combined with value or interpolation edits");
      }
      const position = tick(args.timeSeconds);
      const before = [...param.getKeyframeListAsTickTimes()];
      if (!before.some(time => time.ticks === position.ticks)) throw new Error("No keyframe at the requested native time");
      if (args.removeKeyframe === true) {
        transact(p, () => param.createRemoveKeyframeAction(position, true), "Remove effect keyframe");
        const after = param.getKeyframeListAsTickTimes();
        verify(after.length === before.length - 1 && !after.some(time => time.ticks === position.ticks), "effect keyframe removal");
        return { ok: true, removed: timeSnapshot(position) };
      }
      const mode = ppro.Constants.InterpolationMode?.[args.interpolation];
      if (!["LINEAR", "HOLD", "BEZIER"].includes(args.interpolation) || mode === undefined) throw new Error("Unsupported interpolation mode");
      transact(p, () => param.createSetInterpolationAtKeyframeAction(position, mode, true), "Set effect keyframe interpolation");
      const actual = await param.getKeyframePtr(position).getTemporalInterpolationMode();
      verify(actual === mode, "effect keyframe interpolation");
      return { ok: true, position: timeSnapshot(position), interpolation: actual };
    }
    if (args.timeVarying !== undefined && typeof args.timeVarying !== "boolean") throw new Error("timeVarying must be a boolean");
    if (args.addKeyframe !== undefined && typeof args.addKeyframe !== "boolean") throw new Error("addKeyframe must be a boolean");
    if (args.timeSeconds !== undefined && !args.addKeyframe) throw new Error("timeSeconds requires addKeyframe:true");
    const timeVarying = args.timeVarying ?? param.isTimeVarying();
    if (args.addKeyframe && !timeVarying) throw new Error("Adding a keyframe requires a time-varying parameter");
    const [nativeValue, expected] = effectInput(param, args.value, await param.getStartValue());
    let position = null;
    transact(p, () => {
      const actions = [];
      if (args.timeVarying !== undefined && args.timeVarying !== param.isTimeVarying()) {
        actions.push(param.createSetTimeVaryingAction(args.timeVarying));
      }
      const frame = param.createKeyframe(nativeValue);
      if (args.timeSeconds !== undefined) frame.position = tick(args.timeSeconds);
      position = args.addKeyframe ? frame.position : null;
      actions.push(args.addKeyframe ? param.createAddKeyframeAction(frame)
        : param.createSetValueAction(frame, args.safeForPlayback !== false));
      return actions;
    }, "Set effect parameter");
    verify(param.isTimeVarying() === timeVarying, "parameter time-varying state");
    if (position) verify(param.getKeyframeListAsTickTimes().some(time => time.ticks === position.ticks), "effect keyframe position");
    const value = serializeEffectValue(position ? param.getKeyframePtr(position) : await param.getStartValue());
    verify(effectValueMatches(expected, value), "effect parameter value");
    return { ok: true, value, position: position ? timeSnapshot(position) : null };
  },

  async addVideoTransition(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    const { item, track } = await timelineItem(s, { ...args, mediaType: "video" });
    if (args.position !== undefined && !["start", "end"].includes(args.position)) throw new Error("Invalid clip transition edge");
    const duration = tick(args.durationSeconds ?? 0.25);
    if (duration.seconds <= 0) throw new Error("Transition duration must be positive");
    const type = ppro.Constants.TrackItemType.TRANSITION;
    if (type === undefined) throw new Error("Transition item inspection is unavailable");
    const count = track.getTrackItems(type, false).length;
    const atStart = args.position !== "end";
    const boundary = BigInt((await (atStart ? item.getStartTime() : item.getEndTime())).ticks);
    const trans = ppro.TransitionFactory.createVideoTransition(args.matchName);
    const opts = new ppro.AddTransitionOptions()
      .setApplyToStart(atStart)
      .setDuration(duration)
      .setForceSingleSided(!!args.forceSingleSided)
      .setTransitionAlignment(Number(args.alignment || 0));
    transact(p, () => item.createAddVideoTransitionAction(trans, opts), "Add video transition");
    const transitions = track.getTrackItems(type, false);
    verify(transitions.length === count + 1, "new video transition in target track");
    let matchCount = 0;
    for (const transition of transitions) {
      const start = BigInt((await transition.getStartTime()).ticks);
      const end = BigInt((await transition.getEndTime()).ticks);
      if (start <= boundary && end >= boundary && end - start === BigInt(duration.ticks)) matchCount++;
    }
    verify(matchCount === 1, "transition span and edge");
    return { added: true, duration: timeSnapshot(duration), position: atStart ? "start" : "end",
      requestedMatchName: args.matchName, verification: "new_transition_span" };
  },

  async insertMogrt(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid); const ed = ppro.SequenceEditor.getEditor(s);
    const items = args.path
      ? ed.insertMogrtFromPath(args.path, tick(args.timeSeconds), Number(args.videoTrackIndex || 0), Number(args.audioTrackIndex || 0))
      : ed.insertMogrtFromLibrary(args.libraryName, args.elementName, tick(args.timeSeconds), Number(args.videoTrackIndex || 0), Number(args.audioTrackIndex || 0));
    verify(Array.isArray(items) && items.length > 0, "inserted MoGRT track items");
    return { insertedCount: items.length, verification: "native_items_returned" };
  },

  async importAEComps(args) {
    const p = await activeProject(args); const bin = await targetBin(p, args.targetBinId);
    const before = await binItemIds(bin);
    const ok = args.compNames ? await p.importAEComps(args.aepPath, args.compNames, bin) : await p.importAllAEComps(args.aepPath, bin);
    requireHostTrue(ok, "Import After Effects compositions");
    const added = await newBinItems(bin, before);
    verify(added.length > 0 && (!args.compNames || args.compNames.every(name => added.some(item => item.name === name))), "new After Effects items in target bin");
    return { imported: true, items: await Promise.all(added.map(async item => ({ id: await itemId(item), name: item.name }))) };
  },

  async exportFrame(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    pathKey(args.filename); pathKey(args.filepath);
    if (![args.width, args.height].every(dimension => Number.isInteger(dimension) && dimension > 0)) throw new Error("Export dimensions must be positive integers");
    requireHostTrue(await ppro.Exporter.exportSequenceFrame(s, tick(args.timeSeconds), args.filename, args.filepath, args.width, args.height), "Export frame");
    return { exported: true, filename: args.filename, directory: args.filepath, artifactVerification: "required" };
  },

  async exportSequence(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid); const em = ppro.EncoderManager.getManager();
    let exportType = ppro.Constants.ExportType.IMMEDIATELY;
    if (args.queueToAME) exportType = ppro.Constants.ExportType.QUEUE_TO_AME;
    if (args.queueToAME && em.isAMEInstalled !== true) throw new Error("Adobe Media Encoder is unavailable");
    requireHostTrue(await em.exportSequence(s, exportType, args.outputFile || "", args.presetFile || "", args.exportFull !== false), "Request sequence export");
    return {
      exported: true, ameInstalled: em.isAMEInstalled, path: args.outputFile || null,
      renderState: args.queueToAME ? "queued" : "accepted", artifactVerification: "required"
    };
  },

  async encoderStatus() {
    if (!ppro.EncoderManager || typeof ppro.EncoderManager.getManager !== "function") {
      return { available: false, ameInstalled: false };
    }
    const em = ppro.EncoderManager.getManager();
    if (!em) return { available: false, ameInstalled: false };
    return {
      available: true, ameInstalled: em.isAMEInstalled === true,
      supportsQueue: typeof em.exportSequence === "function",
      supportsBatchStart: typeof em.startBatchEncode === "function",
      supportsLaunch: typeof em.launchEncoder === "function"
    };
  },

  async launchEncoder(args) {
    const p = await activeProject(args); await sequenceByGuid(p, args.sequenceGuid);
    const em = encoderManager();
    if (typeof em.launchEncoder !== "function") throw new Error("Encoder launch API is unavailable on this version");
    requireHostTrue(await em.launchEncoder(), "Launch Adobe Media Encoder");
    return { launched: true, ameInstalled: em.isAMEInstalled === true };
  },

  async startEncoderBatch(args) {
    const p = await activeProject(args); await sequenceByGuid(p, args.sequenceGuid);
    const em = encoderManager();
    if (em.isAMEInstalled !== true) throw new Error("Adobe Media Encoder is unavailable");
    if (typeof em.startBatchEncode !== "function") throw new Error("Encoder batch start API is unavailable on this version");
    requireHostTrue(await em.startBatchEncode(), "Start Adobe Media Encoder batch");
    return { started: true, ameInstalled: true };
  },

  async exportTimelineInterchange(args) {
    const p = await activeProject(args); const s = await sequenceByGuid(p, args.sequenceGuid);
    if (!ppro.ProjectConverter) throw new Error("ProjectConverter unavailable on this Premiere version");
    pathKey(args.path);
    let result;
    if (args.format === "otio" && ppro.ProjectConverter.exportAsOpenTimelineIO) result = await ppro.ProjectConverter.exportAsOpenTimelineIO(s, args.path, args.suppressUI !== false);
    else if (args.format === "fcpxml" && ppro.ProjectConverter.exportAsFinalCutProXML) result = await ppro.ProjectConverter.exportAsFinalCutProXML(s, args.path, args.suppressUI !== false);
    else if (args.format === "aaf" && ppro.ProjectConverter.exportAAF && ppro.AAFExportOptions) result = await ppro.ProjectConverter.exportAAF(s, args.path, makeAAFOptions(args.options));
    else throw new Error(`Unsupported interchange format/API: ${args.format}`);
    requireHostTrue(result, `Export ${args.format} interchange`);
    return { exported: true, path: args.path, artifactVerification: "required" };
  }
};

const projectMutations = new Set([
  "saveProject", "saveProjectAs", "closeProject", "importFiles", "renameProjectItem", "setProjectItemLabel", "moveProjectItem",
  "removeProjectItem", "attachProxy", "changeMediaPath", "refreshMedia", "createSubclip", "transcribeProjectItem",
  "importTranscriptJSON", "createBin", "createSequence", "createSequenceFromMedia", "setProjectItemInOut", "importAEComps"
]);
const sequenceMutations = new Set([
  "openSequence", "setActiveSequence", "deleteSequence", "closeSequence", "setSequenceQuality", "renameTrack", "duplicateSequence",
  "setCaptionTrackMute", "renameCaptionTrack",
  "insertProjectItem", "editTrackItem", "editTrackItems", "duplicateTrackItem", "removeTrackItems", "setTrackMute", "addMarker", "setSequenceRange", "setPlayhead", "addEffect",
  "setEffectParam", "addVideoTransition", "insertMogrt", "exportFrame", "exportSequence", "exportTimelineInterchange",
  "launchEncoder", "startEncoderBatch"
]);
const clipMutations = new Set(["editTrackItem", "duplicateTrackItem", "addEffect", "setEffectParam", "addVideoTransition"]);

async function dispatch(message) {
  const { id, op, args = {} } = message || {};
  if (typeof op !== "string" || !Object.prototype.hasOwnProperty.call(handlers, op)) {
    return { id, ok: false, error: `Unsupported bridge operation: ${op}` };
  }
  try {
    if (!args || typeof args !== "object" || Array.isArray(args)) throw new Error("Bridge arguments must be an object");
    if ((projectMutations.has(op) || sequenceMutations.has(op)) && args.projectGuid === undefined && args.useActiveProject !== true) {
      throw new Error("projectGuid is required for this operation; use projectState to inspect the target");
    }
    if (sequenceMutations.has(op) && args.sequenceGuid === undefined && args.useActiveSequence !== true) {
      throw new Error("sequenceGuid is required for this operation; use projectState to inspect the target");
    }
    if (clipMutations.has(op) && args.itemSelector === undefined && args.useItemIndex !== true) {
      throw new Error("itemSelector is required for this operation; use listTimeline to inspect the target");
    }
    return { id, ok: true, result: await handlers[op](args) };
  }
  catch (e) { return { id, ok: false, error: e && e.message ? e.message : String(e), stack: e && e.stack ? e.stack : null }; }
}

// Preserve host ordering even if a transport timeout or reconnect occurs.
let dispatchQueue = Promise.resolve();

function connect() {
  if (socket && (socket.readyState === 0 || socket.readyState === 1)) return;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  if (connectTimer) clearTimeout(connectTimer);
  if (!/^ws:\/\/(127\.0\.0\.1|localhost):8765\/?$/.test(cfg.endpoint)) {
    setStatus("Bridge endpoint must be the local broker on port 8765");
    return;
  }
  setStatus(`Connecting to ${cfg.endpoint}…`);
  let connection;
  try {
    connection = new WebSocket(cfg.endpoint);
  } catch (error) {
    setStatus(`WebSocket unavailable: ${error && error.message ? error.message : String(error)}`);
    reconnectTimer = setTimeout(connect, 5000);
    return;
  }
  socket = connection;
  connectTimer = setTimeout(() => {
    if (socket === connection && connection.readyState === WebSocket.CONNECTING) {
      setStatus(`Connection to ${cfg.endpoint} is still pending; retrying…`);
      try { connection.close(); } catch (_) {}
    }
  }, 8000);
  let generation = null;
  const connected = () => socket === connection && connection.readyState === 1;
  connection.onopen = async () => {
    if (connectTimer) clearTimeout(connectTimer);
    if (!connected()) return;
    setStatus(`Authenticating — Premiere ${host.version}, UXP ${versions.uxp}`);
    connection.send(JSON.stringify({
      type: "hello", protocols: [2], secret: cfg.secret, premiereVersion: host.version,
      uxpVersion: versions.uxp, bridgeVersion: cfg.bridgeVersion, capabilities: []
    }));
  };
  connection.onmessage = event => {
    let message;
    try { message = JSON.parse(event.data); } catch (_) { return; }
    if (!message || typeof message !== "object" || !connected()) return;
    if (message.type === "helloAck") {
      if (generation === null && message.protocol === 2 && Number.isSafeInteger(message.generation)) {
        generation = message.generation;
        setStatus(`Connected — Premiere ${host.version}, UXP ${versions.uxp}`);
      }
      return;
    }
    if (typeof message.id !== "string" || typeof message.op !== "string") return;
    if (generation !== null && (message.protocol !== 2 || message.generation !== generation || typeof message.session !== "string")) return;
    if (generation === null && message.protocol !== undefined) return;
    const envelope = generation === null ? { id: message.id } : {
      id: message.id, protocol: 2, generation, session: message.session
    };
    dispatchQueue = dispatchQueue.then(async () => {
      if (!connected()) return;
      if (generation !== null && (!Number.isSafeInteger(message.dispatchDeadlineMs) || Date.now() >= message.dispatchDeadlineMs)) {
        connection.send(JSON.stringify({ ...envelope, ok: false, error: "Dispatch deadline expired before host action" }));
        return;
      }
      const result = await dispatch(message);
      if (connected()) connection.send(JSON.stringify({ ...result, ...envelope }));
    }).catch(error => {
      if (connected()) connection.close(4000, "Bridge could not deliver response");
      setStatus(`Bridge transport error: ${error.message}`);
    });
  };
  connection.onerror = () => {
    if (socket === connection) setStatus(`Bridge connection error to ${cfg.endpoint} (readyState ${connection.readyState}); retrying…`);
  };
  connection.onclose = event => {
    if (socket !== connection) return;
    if (connectTimer) clearTimeout(connectTimer);
    setStatus(`Disconnected from ${cfg.endpoint} (code ${event?.code || "unknown"}); retrying…`);
    reconnectTimer = setTimeout(connect, 1500);
  };
}

if (reconnectEl) reconnectEl.addEventListener("click", () => {
  if (socket) {
    const previous = socket;
    socket = null;
    try { previous.close(); } catch (_) {}
  }
  connect();
});

try {
  const { entrypoints } = require("uxp");
  entrypoints.setup({
    plugin: { create() { connect(); }, destroy() { try { if (socket) socket.close(); } catch (_) {} } },
    panels: {
      bridgePanel: {
        create() { connect(); },
        show() { connect(); }
      }
    }
  });
} catch (_) {}
connect();
