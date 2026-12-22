const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");
const path = require("node:path");

const bridge = readFileSync(path.join(__dirname, "../templates/premiere-uxp/index.js"), "utf8");
const projectGuid = "project-a";
const sequenceGuid = "sequence-a";

function time(seconds) {
  return { seconds, ticks: String(Math.round(seconds * 254016000000)), add: other => time(seconds + other.seconds) };
}

function loadBridge(premiere = {}, project = null, websocket = class {}) {
  const context = vm.createContext({
    require(name) {
      if (name === "premierepro") {
        return {
          Guid: { fromString: value => value },
          Project: { getActiveProject: async () => project, getProject: value => value === project?.guid ? project : null },
          Constants: { TrackItemType: { CLIP: 1 } },
          TickTime: { createWithSeconds: time, createWithTicks: ticks => ({ ticks, seconds: Number(ticks) / 254016000000 }) },
          ClipProjectItem: { cast: item => item },
          ...premiere
        };
      }
      if (name === "uxp") return { host: { version: "26.3" }, versions: { uxp: "8.2" } };
      if (name === "./runtime-config.js") return { bridgeVersion: "test", endpoint: "ws://127.0.0.1:8765" };
      throw new Error("Unknown module " + name);
    },
    document: { getElementById: () => null },
    WebSocket: websocket,
    setTimeout,
    clearTimeout
  });
  vm.runInContext(bridge, context);
  const dispatch = vm.runInContext("dispatch", context);
  return (op, args) => dispatch({ id: "request", op, args });
}

function projectWith(fields = {}) {
  return {
    guid: projectGuid,
    path: "/job/a.prproj",
    executeTransaction(addActions) {
      const actions = [];
      addActions({ addAction(action) { actions.push(action); return true; } });
      for (const action of actions) action();
      return true;
    },
    ...fields
  };
}

function projectItems(items) {
  const root = { getItems: async () => items };
  return projectWith({ getRootItem: async () => root });
}

function mediaItem(id = "source-a", initialPath = "/job/source.mov") {
  return { getId: () => id, getMediaFilePath: async () => initialPath, isOffline: async () => false };
}

function sequenceWith(fields = {}) {
  const sequence = { guid: sequenceGuid, ...fields };
  return projectWith({ getSequences: async () => [sequence], getActiveSequence: async () => sequence });
}

function clipAt(id, seconds, fields = {}) {
  return {
    getProjectItem: async () => mediaItem(id),
    getStartTime: async () => time(seconds),
    getEndTime: async () => time(seconds + 2),
    getInPoint: async () => time(0),
    getOutPoint: async () => time(2),
    getName: async () => id,
    getSpeed: async () => 1,
    isDisabled: async () => false,
    ...fields
  };
}

function timelineWith(items) {
  const track = { id: 7, getTrackItems: () => items };
  return sequenceWith({ getVideoTrack: async () => track, getVideoTrackCount: async () => 1, getAudioTrackCount: async () => 0 });
}

function clipArguments(expectedStart = 0) {
  return {
    projectGuid, sequenceGuid,
    itemSelector: { trackId: 7, projectItemId: "target", startTicks: time(expectedStart).ticks }
  };
}

test("dispatch rejects inherited operation names", async () => {
  for (const op of ["toString", "constructor", "__proto__"]) {
    const result = await loadBridge()(op);
    assert.equal(result.ok, false, op);
    assert.match(result.error, /Unsupported bridge operation/);
  }
});

test("project mutation rejects an implicit active project", async () => {
  let saved = false;
  const invoke = loadBridge({}, projectWith({ save: async () => { saved = true; return true; } }));
  const result = await invoke("saveProject");
  assert.equal(result.ok, false);
  assert.equal(saved, false);
  assert.match(result.error, /projectGuid/);
});

test("explicit project GUID never mutates the unrelated active project", async () => {
  let activeSaves = 0;
  const target = projectWith({ save: async () => true });
  const active = projectWith({ guid: "unrelated", save: async () => { activeSaves++; return true; } });
  const invoke = loadBridge({
    Project: { getActiveProject: async () => active, getProject: guid => guid === projectGuid ? target : null }
  }, active);
  const result = await invoke("saveProject", { projectGuid });
  assert.equal(result.ok, true);
  assert.equal(result.result.path, "/job/a.prproj");
  assert.equal(activeSaves, 0);
});

test("save false and save-as unchanged path fail the bridge operation", async () => {
  const invoke = loadBridge({}, projectWith({ save: async () => false, saveAs: async () => true }));
  assert.equal((await invoke("saveProject", { projectGuid })).ok, false);
  assert.equal((await invoke("saveProjectAs", { projectGuid, path: "/job/b.prproj" })).ok, false);
});

test("import requires new project items for every requested source", async () => {
  const items = [mediaItem("old-a", "/job/source-a.mov")];
  const project = projectItems(items);
  project.importFiles = async () => {
    items.push(mediaItem("new-a", "/job/source-a.mov"));
    return true;
  };
  const invoke = loadBridge({}, project);
  const result = await invoke("importFiles", { projectGuid, paths: ["/job/source-a.mov", "/job/source-b.mov"] });
  assert.equal(result.ok, false);
  assert.match(result.error, /import/i);
});

test("false proxy attachment and ineffective relink fail the bridge operation", async () => {
  const clip = mediaItem();
  clip.attachProxy = async () => false;
  clip.changeMediaFilePath = async () => true;
  const invoke = loadBridge({}, projectItems([clip]));
  assert.equal((await invoke("attachProxy", { projectGuid, projectItemId: "source-a", mediaPath: "/job/proxy.mov" })).ok, false);
  assert.equal((await invoke("changeMediaPath", { projectGuid, projectItemId: "source-a", newPath: "/job/relinked.mov" })).ok, false);
});

test("sequence settings reject a false setter before committing", async () => {
  let applied = false;
  const settings = { setMaximumBitDepth: async () => false, getMaximumBitDepth: async () => false };
  const invoke = loadBridge({}, sequenceWith({
    getSettings: async () => settings,
    createSetSettingsAction: () => () => { applied = true; }
  }));
  const result = await invoke("setSequenceQuality", { projectGuid, sequenceGuid, maximumBitDepth: true });
  assert.equal(result.ok, false);
  assert.equal(applied, false);
});

test("sequence settings verify a new snapshot after a successful transaction", async () => {
  const invoke = loadBridge({}, sequenceWith({
    getSettings: async () => ({ setMaximumBitDepth: async () => true, getMaximumBitDepth: async () => false }),
    createSetSettingsAction: () => () => {}
  }));
  const result = await invoke("setSequenceQuality", { projectGuid, sequenceGuid, maximumBitDepth: true });
  assert.equal(result.ok, false);
  assert.match(result.error, /postcondition/i);
});

test("compound action false is rejected even when the host transaction returns true", async () => {
  const settings = { setMaximumBitDepth: async () => true, getMaximumBitDepth: async () => true };
  const project = sequenceWith({ getSettings: async () => settings, createSetSettingsAction: () => () => {} });
  project.executeTransaction = add => { add({ addAction: () => false }); return true; };
  const result = await loadBridge({}, project)("setSequenceQuality", { projectGuid, sequenceGuid, maximumBitDepth: true });
  assert.equal(result.ok, false);
  assert.match(result.error, /action rejected/i);
});

test("transcription sends the language option expected by Premiere and reads the result", async () => {
  let transcript;
  const invoke = loadBridge({ Transcript: {
    querySupportedLanguages: () => [{ displayString: "Korean", languageCode: "ko-KR", locale: "ko-KR" }],
    isLanguagePackAvailable: language => language === "ko-KR",
    async transcribeClipProjectItem(clip, options) {
      if (options.language !== "ko-KR") return false;
      transcript = JSON.stringify({ segments: [{ text: "안녕하세요" }] });
      return true;
    },
    exportToJSON: async () => transcript,
    hasTranscript: () => Boolean(transcript)
  } }, projectItems([mediaItem()]));
  const result = await invoke("transcribeProjectItem", { projectGuid, projectItemId: "source-a", languageCode: "ko-KR" });
  assert.equal(result.ok, true);
  assert.equal(result.result.started, true);
  assert.equal(result.result.hasTranscript, true);
});

test("AAF export constructs and populates native options and rejects a host false result", async () => {
  class AAFExportOptions {
    setEmbedAudio(value) { this.embedAudio = value; return this; }
  }
  const invoke = loadBridge({
    AAFExportOptions,
    ProjectConverter: {
      exportAAF: async (_sequence, _path, options) => options instanceof AAFExportOptions && options.embedAudio === true,
      exportAsOpenTimelineIO: async () => false
    }
  }, sequenceWith());
  const result = await invoke("exportTimelineInterchange", { projectGuid, sequenceGuid, format: "aaf", path: "/job/a.aaf", options: { embedAudio: true } });
  assert.equal(result.ok, true);
  assert.equal(result.result.exported, true);
  assert.equal((await invoke("exportTimelineInterchange", { projectGuid, sequenceGuid, format: "otio", path: "/job/a.otio" })).ok, false);
});

test("edit re-resolves a clip by track ID and source time after item order changes", async () => {
  let disabled = false;
  const decoy = clipAt("different", 5, { createSetDisabledAction: () => () => {} });
  const target = clipAt("target", 0, {
    createSetDisabledAction: value => () => { disabled = value; },
    isDisabled: async () => disabled
  });
  const result = await loadBridge({}, timelineWith([decoy, target]))("editTrackItem", { ...clipArguments(), disabled: true });
  assert.equal(result.ok, true);
  assert.equal(result.result.projectItemId, "target");
  assert.equal(result.result.index, 1);
  assert.equal(result.result.disabled, true);
});

test("edit rejects unchanged requested postcondition after a true transaction", async () => {
  const target = clipAt("target", 0, { createSetDisabledAction: () => () => {} });
  const result = await loadBridge({}, timelineWith([target]))("editTrackItem", { ...clipArguments(), disabled: true });
  assert.equal(result.ok, false);
  assert.match(result.error, /postcondition/i);
});

test("component snapshots serialize native keyframe values explicitly", async () => {
  const keyframe = { get value() { return { value: [0.25, 0.5] }; }, get position() { return time(1.5); } };
  const param = {
    displayName: "Position",
    getStartValue: async () => keyframe,
    isTimeVarying: () => true,
    getKeyframeListAsTickTimes: () => [time(1.5)],
    getKeyframePtr: () => keyframe
  };
  const component = { getParamCount: () => 1, getParam: () => param, getDisplayName: async () => "Motion", getMatchName: async () => "AE.ADBE Motion" };
  const target = clipAt("target", 0, { getComponentChain: async () => ({ getComponentCount: () => 1, getComponentAtIndex: () => component }) });
  const result = await loadBridge({}, timelineWith([target]))("getComponents", clipArguments());
  const serialized = JSON.parse(JSON.stringify(result.result));
  assert.deepEqual(serialized[0].params[0].value, { type: "point", x: 0.25, y: 0.5 });
  assert.equal(serialized[0].params[0].keyframes[0].position.ticks, "381024000000");
});

test("effect parameter converts a point into native PointF and verifies read-back", async () => {
  class PointF { constructor(x, y) { this.x = x; this.y = y; } }
  let current = [0.25, 0.5];
  const param = {
    displayName: "Position",
    isTimeVarying: () => false,
    getStartValue: async () => ({ value: { value: current }, position: time(0) }),
    createKeyframe(value) {
      assert.ok(value instanceof PointF);
      return { value: { value: [value.x, value.y] } };
    },
    createSetValueAction: frame => () => { current = frame.value.value; }
  };
  const component = { getParam: () => param, getMatchName: async () => "AE.ADBE Motion" };
  const target = clipAt("target", 0, { getComponentChain: async () => ({ getComponentAtIndex: () => component }) });
  const result = await loadBridge({ PointF }, timelineWith([target]))("setEffectParam", {
    ...clipArguments(), componentIndex: 0, componentMatchName: "AE.ADBE Motion", paramIndex: 0,
    value: { type: "point", x: 0.4, y: 0.8 }
  });
  assert.equal(result.ok, true);
  assert.deepEqual(current, [0.4, 0.8]);
});

test("null sequence GUID cannot fall back to the active sequence for a mutation", async () => {
  let deleted = false;
  const project = sequenceWith();
  project.deleteSequence = async () => { deleted = true; return true; };
  const result = await loadBridge({}, project)("deleteSequence", { projectGuid, sequenceGuid: null });
  assert.equal(result.ok, false);
  assert.equal(deleted, false);
});

test("createProject verifies that Premiere returned the requested project", async () => {
  const invoke = loadBridge({ Project: { createProject: async () => projectWith() } });
  const result = await invoke("createProject", { path: "/job/different.prproj" });
  assert.equal(result.ok, false);
  assert.match(result.error, /postcondition/i);
});

test("setting an unmuted track returns the mute state, not the setter acceptance", async () => {
  const track = { setMute: async () => true, isMuted: async () => false };
  const invoke = loadBridge({}, sequenceWith({ getVideoTrack: async () => track }));
  const result = await invoke("setTrackMute", { projectGuid, sequenceGuid, trackIndex: 0, muted: false });
  assert.equal(result.ok, true);
  assert.equal(result.result.muted, false);
});

test("insert requires a new clip on the target tracks instead of an existing match", async () => {
  const track = { id: 7, getTrackItems: () => [clipAt("source-a", 0)] };
  const items = [mediaItem()];
  const project = sequenceWith({
    getVideoTrack: async () => track, getAudioTrack: async () => null,
    getVideoTrackCount: async () => 1, getAudioTrackCount: async () => 0
  });
  project.getRootItem = async () => ({ getItems: async () => items });
  const invoke = loadBridge({ SequenceEditor: { getEditor: () => ({ createInsertProjectItemAction: () => () => {} }) } }, project);
  const result = await invoke("insertProjectItem", { projectGuid, sequenceGuid, projectItemId: "source-a", timeSeconds: 0 });
  assert.equal(result.ok, false);
  assert.match(result.error, /postcondition/i);
});

test("insert preserves explicit native tick positions and rejects ambiguous time arguments", async () => {
  const clips = [];
  const track = { id: 7, getTrackItems: () => clips };
  const project = sequenceWith({getVideoTrack:async()=>track,getVideoTrackCount:async()=>1,
    getAudioTrack:async()=>null,getAudioTrackCount:async()=>0});
  project.getRootItem = async () => ({getItems:async()=>[mediaItem()]});
  const ticks = '1133493480000';
  const invoke = loadBridge({SequenceEditor:{getEditor:()=>({createInsertProjectItemAction:(source,at)=>{
    assert.equal(at.ticks,ticks);
    return ()=>clips.push(clipAt('source-a',0,{getStartTime:async()=>at}));
  }})}},project);
  const result=await invoke('insertProjectItem',{projectGuid,sequenceGuid,projectItemId:'source-a',timeTicks:ticks});
  assert.equal(result.ok,true,result.error);
  const ambiguous=await invoke('insertProjectItem',{projectGuid,sequenceGuid,projectItemId:'source-a',timeTicks:ticks,timeSeconds:1});
  assert.equal(ambiguous.ok,false);
  assert.match(ambiguous.error,/one insertion time representation/);
});

test("marker addition verifies its requested properties via the public marker list", async () => {
  const markers = [];
  const project = sequenceWith();
  const invoke = loadBridge({ Markers: { getMarkers: async () => ({
    getMarkers: () => markers,
    createAddMarkerAction: (name, type, start, duration, comments) => () => markers.push({
      getName: () => name, getType: () => type, getStart: () => start,
      getDuration: () => duration, getComments: () => comments
    })
  }) } }, project);
  const result = await invoke("addMarker", { projectGuid, sequenceGuid, name: "장면", comments: "첫 번째", startSeconds: 1.5 });
  assert.equal(result.ok, true);
  const listed = await invoke("listMarkers", { projectGuid, sequenceGuid });
  assert.equal(listed.ok, true);
  assert.equal(listed.result.length, 1);
  assert.equal(listed.result[0].name, "장면");
  assert.equal(listed.result[0].start.ticks, "381024000000");
});

test("sequence clone verifies a new sequence GUID rather than reusing the source GUID", async () => {
  const clone = { guid: "sequence-b", name: "Example copy" };
  const source = { guid: sequenceGuid, name: "Example", createCloneAction: () => () => sequences.push(clone) };
  const sequences = [source];
  const project = projectWith({ getSequences: async () => sequences.slice() });
  const result = await loadBridge({}, project)("duplicateSequence", { projectGuid, sequenceGuid });
  assert.equal(result.ok, true);
  assert.equal(result.result.guid, "sequence-b");
});

test("false immediate and queued export cannot become successful bridge results", async () => {
  const invoke = loadBridge({
    Constants: { ExportType: { IMMEDIATELY: 1, QUEUE_TO_AME: 2 } },
    EncoderManager: { getManager: () => ({ exportSequence: async () => false, isAMEInstalled: true }) },
    Exporter: { exportSequenceFrame: async () => false }
  }, sequenceWith());
  for (const queueToAME of [false, true]) {
    const result = await invoke("exportSequence", { projectGuid, sequenceGuid, queueToAME, outputFile: "/job/out.mp4" });
    assert.equal(result.ok, false);
  }
  const frame = await invoke("exportFrame", { projectGuid, sequenceGuid, timeSeconds: 0, filename: "frame.png", filepath: "/job", width: 640, height: 360 });
  assert.equal(frame.ok, false);
});

test("capability reports distinguish usable method surfaces from completed host tests", async () => {
  const invoke = loadBridge({ Transcript: {}, ProjectConverter: { exportAsOpenTimelineIO: async () => true } });
  const result = await invoke("capabilities");
  assert.equal(result.ok, true);
  assert.equal(result.result.transcript, false);
  assert.equal(result.result.operationAvailability.transcribeProjectItem, "unavailable");
  assert.equal(result.result.operationAvailability.exportTimelineInterchangeOTIO, "api_present");
  assert.equal(result.result.operationAvailability.exportTimelineInterchangeAAF, "unavailable");
});

test("a false host return for an otherwise unobservable refresh is rejected", async () => {
  const item = mediaItem();
  item.refreshMedia = async () => false;
  const result = await loadBridge({}, projectItems([item]))("refreshMedia", { projectGuid, projectItemId: "source-a" });
  assert.equal(result.ok, false);
});

test("closeProject checks the expected path, preserves dirty prompts and verifies closure without silently saving", async () => {
  let closed = false;
  let saved = false;
  const project = projectWith({
    save: async () => { saved = true; return true; },
    close: async options => {
      assert.equal(saved, false);
      assert.equal(options.promptIfDirty, true);
      assert.equal(options.showCancelButton, true);
      closed = true;
      return true;
    }
  });
  class CloseProjectOptions {
    setPromptIfDirty(value) { this.promptIfDirty = value; return this; }
    setShowCancelButton(value) { this.showCancelButton = value; return this; }
    setSaveWorkspace(value) { this.saveWorkspace = value; return this; }
  }
  const invoke = loadBridge({
    CloseProjectOptions,
    Project: { getProject: () => closed ? null : project }
  }, project);
  const unsafe = await invoke("closeProject", { projectGuid, expectedPath: "/job/unrelated.prproj" });
  assert.equal(unsafe.ok, false);
  assert.equal(saved, false);
  const result = await invoke("closeProject", { projectGuid, expectedPath: "/job/a.prproj" });
  assert.equal(result.ok, true);
  assert.equal(result.result.closed, true);
});

test("bin, project item and sequence mutations check read-back after accepted transactions", async () => {
  const item = {
    ...mediaItem(), name: "original",
    createSetNameAction: () => () => {},
    createSetColorLabelAction: () => () => {},
    getColorLabelIndex: async () => 0
  };
  const project = sequenceWith();
  const bin = {
    getItems: async () => [item],
    createBinAction: () => () => {},
    createRemoveItemAction: () => () => {}
  };
  item.getParentBin = () => bin;
  project.getRootItem = async () => bin;
  project.deleteSequence = async () => true;
  const invoke = loadBridge({ ProjectItem: { cast: value => value }, FolderItem: { cast: () => null } }, project);
  for (const [operation, args] of [
    ["renameProjectItem", { projectItemId: "source-a", name: "changed" }],
    ["setProjectItemLabel", { projectItemId: "source-a", colorLabelIndex: 4 }],
    ["createBin", { name: "missing" }],
    ["removeProjectItem", { projectItemId: "source-a" }],
    ["deleteSequence", { sequenceGuid }]
  ]) {
    const result = await invoke(operation, { projectGuid, ...args });
    assert.equal(result.ok, false, operation);
    assert.match(result.error, /postcondition/i, operation);
  }
});

test("only confirmed sequence range and playhead updates pass", async () => {
  const invoke = loadBridge({}, sequenceWith({
    createSetInPointAction: () => () => {},
    getInPoint: async () => time(0),
    getOutPoint: async () => time(3),
    setPlayerPosition: async () => true,
    getPlayerPosition: async () => time(0)
  }));
  for (const [operation, args] of [
    ["setSequenceRange", { inSeconds: 1 }],
    ["setPlayhead", { seconds: 1 }]
  ]) {
    const result = await invoke(operation, { projectGuid, sequenceGuid, ...args });
    assert.equal(result.ok, false);
    assert.match(result.error, /postcondition/i);
  }
});

test("false active and close sequence methods fail without reporting success", async () => {
  const project = sequenceWith();
  project.setActiveSequence = async () => false;
  project.closeSequence = async () => false;
  const invoke = loadBridge({}, project);
  for (const operation of ["setActiveSequence", "closeSequence"]) {
    assert.equal((await invoke(operation, { projectGuid, sequenceGuid })).ok, false);
  }
});

test("an accepted effect addition requires the new native component", async () => {
  const chain = { getComponentCount: () => 0, createAppendComponentAction: () => () => {} };
  const item = clipAt("target", 0, { getComponentChain: async () => chain });
  const invoke = loadBridge({ VideoFilterFactory: { createComponent: async () => ({ getMatchName: async () => "native.effect" }) } }, timelineWith([item]));
  const result = await invoke("addEffect", { ...clipArguments(), matchName: "native.effect" });
  assert.equal(result.ok, false);
  assert.match(result.error, /postcondition/i);
});

test("MOGRT insert and linked comp import must provide newly inserted items", async () => {
  const project = sequenceWith();
  project.getRootItem = async () => ({ getItems: async () => [] });
  project.importAllAEComps = async () => true;
  const invoke = loadBridge({ SequenceEditor: { getEditor: () => ({ insertMogrtFromPath: () => [] }) } }, project);
  assert.equal((await invoke("insertMogrt", { projectGuid, sequenceGuid, path: "/job/template.mogrt", timeSeconds: 0 })).ok, false);
  assert.equal((await invoke("importAEComps", { projectGuid, aepPath: "/job/template.aep" })).ok, false);
});

test("timeline duplication uses a native clone and verifies original and copied ranges", async () => {
  const original = clipAt("target", 0);
  const items = [original];
  const invoke = loadBridge({ SequenceEditor: { getEditor: () => ({
    createCloneTrackItemAction(item, offset, verticalVideo, verticalAudio, align, insert) {
      assert.equal(item, original);
      assert.equal(offset.seconds, 3);
      assert.deepEqual([verticalVideo, verticalAudio, align, insert], [0, 0, false, false]);
      return () => items.push(clipAt("target", 3));
    }
  }) } }, timelineWith(items));
  const result = await invoke("duplicateTrackItem", { ...clipArguments(), timeOffsetSeconds: 3 });
  assert.equal(result.ok, true);
  assert.equal(result.result.clip.start, 3);
  assert.equal(result.result.clip.end, 5);
  assert.equal(items.length, 2);
});

test("timeline deletion rejects unintended clip removal after a native action", async () => {
  const target = clipAt("target", 0);
  const other = clipAt("other", 3);
  const items = [target, other];
  const project = timelineWith(items);
  const actual = await project.getActiveSequence();
  actual.getAudioTrackCount = async () => 0;
  const invoke = loadBridge({
    Constants: { TrackItemType: { CLIP: 1 }, MediaType: { VIDEO: 1 } },
    TrackItemSelection: { createEmptySelection(create) {
      const selected = [];
      create({ selected, addItem(item, skipDuplicate) { assert.equal(skipDuplicate, false); selected.push(item); return true; } });
      return true;
    } },
    SequenceEditor: { getEditor: () => ({ createRemoveItemsAction(selection, ripple, mediaType, overlap) {
      assert.deepEqual(selection.selected, [target]);
      assert.deepEqual([ripple, mediaType, overlap], [false, 1, false]);
      return () => items.splice(0);
    } }) }
  }, project);
  const result = await invoke("removeTrackItems", {
    projectGuid, sequenceGuid, items: [{ mediaType: "video", ...clipArguments().itemSelector }]
  });
  assert.equal(result.ok, false);
  assert.match(result.error, /postcondition/i);
});

test("an expired broker request cannot execute a native mutation after entering the bridge queue", async () => {
  let connection;
  let runs = 0;
  const replies = [];
  class Transport {
    constructor() { connection = this; this.readyState = 1; }
    send(message) { replies.push(JSON.parse(message)); }
  }
  loadBridge({ Project: { createProject: async () => { runs++; return null; } } }, null, Transport);
  const feed = data => connection.onmessage({ data: JSON.stringify(data) });
  feed({ type: "helloAck", protocol: 2, generation: 4 });
  const transport = { protocol: 2, generation: 4, session: "session" };
  feed({ ...transport, id: "expired", op: "createProject", args: { path: "/job/file.prproj" }, dispatchDeadlineMs: 0 });
  feed({ ...transport, id: "probe", op: "ping", dispatchDeadlineMs: Date.now() + 30000 });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(runs, 0);
  assert.equal(replies[0].id, "expired");
  assert.match(replies[0].error, /deadline expired/);
  assert.equal(replies[1].id, "probe");
  assert.equal(replies[1].result.pong, true);
});

test("moving an identified clip into an occupied interval is rejected before the transaction", async () => {
  let mutated = false;
  const target = clipAt("target", 0, { createMoveAction: () => () => { mutated = true; } });
  const other = clipAt("other", 4);
  const result = await loadBridge({}, timelineWith([target, other]))("editTrackItem", { ...clipArguments(), moveBySeconds: 3 });
  assert.equal(result.ok, false);
  assert.match(result.error, /overlap/);
  assert.equal(mutated, false);
});

test("effect factory wrappers are inspected only after attaching to the native chain", async () => {
  const components=[];
  const created={filterToken:'native.factory.wrapper'};
  const chain={getComponentCount:()=>components.length,getComponentAtIndex:i=>components[i],
    createAppendComponentAction:value=>()=>{
      assert.equal(value,created);
      components.push({getMatchName:async()=>"native.effect",getDisplayName:async()=>"Effect",getParamCount:()=>0});
    }};
  const item=clipAt('target',0,{getComponentChain:async()=>chain});
  const invoke=loadBridge({VideoFilterFactory:{createComponent:async()=>created}},timelineWith([item]));
  const result=await invoke('addEffect',{...clipArguments(),matchName:'native.effect'});
  assert.equal(result.ok,true,result.error);
  assert.equal(result.result.components[0].matchName,'native.effect');
});

test("existing effect keys support verified interpolation edits and removal", async () => {
  const keys=[time(.25),time(1)];let mode=0;
  const param={displayName:'Blur',getKeyframeListAsTickTimes:()=>keys,
    getKeyframePtr:()=>({getTemporalInterpolationMode:async()=>mode}),
    createSetInterpolationAtKeyframeAction:(position,value)=>()=>{mode=value;},
    createRemoveKeyframeAction:position=>()=>{keys.splice(keys.findIndex(t=>t.ticks===position.ticks),1);}};
  const component={getMatchName:async()=>'native.effect',getParam:()=>param};
  const item=clipAt('target',0,{getComponentChain:async()=>({getComponentAtIndex:()=>component})});
  const invoke=loadBridge({Constants:{TrackItemType:{CLIP:1},InterpolationMode:{LINEAR:0,HOLD:4,BEZIER:5}}},timelineWith([item]));
  const args={...clipArguments(),componentIndex:0,paramIndex:0,timeSeconds:.25};
  const changed=await invoke('setEffectParam',{...args,interpolation:'HOLD'});
  assert.equal(changed.ok,true,changed.error);
  assert.equal(changed.result.interpolation,4);
  const removed=await invoke('setEffectParam',{...args,removeKeyframe:true});
  assert.equal(removed.ok,true,removed.error);
  assert.equal(keys.length,1);
  const stale=await invoke('setEffectParam',{...args,removeKeyframe:true});
  assert.equal(stale.ok,false);
  assert.match(stale.error,/No keyframe/);
});

function batchTimeline({ noOpAudio = false, changeUnrelated = false } = {}) {
  let locked = false;
  let transactions = 0;
  const actions = [];
  const createClip = (mediaType, projectItemId, start, end, sourceIn = 1) => {
    let sourceOut = sourceIn + end - start;
    const createAction = (operation, target, apply) => {
      assert.equal(locked, true, "construct native actions inside lockedAccess");
      return () => {
        assert.equal(locked, true, "execute the compound transaction inside lockedAccess");
        actions.push([mediaType, projectItemId, operation, target]);
        if (!(noOpAudio && mediaType === "audio")) apply();
        if (changeUnrelated) other.range.end++;
      };
    };
    return {
      ...clipAt(projectItemId, start),
      getStartTime: async () => time(start), getEndTime: async () => time(end),
      getInPoint: async () => time(sourceIn), getOutPoint: async () => time(sourceOut),
      isSpeedReversed: async () => false,
      createMoveAction: delta => createAction("move", delta.seconds, () => { start += delta.seconds; end += delta.seconds; }),
      createSetStartAction: target => createAction("head", target.seconds, () => { sourceIn += target.seconds - start; start = target.seconds; }),
      createSetEndAction: target => createAction("tail", target.seconds, () => { sourceOut += target.seconds - end; end = target.seconds; })
    };
  };
  const video = createClip("video", "target", 0, 3);
  const audio = createClip("audio", "target", 0, 3, 0);
  const neighbor = createClip("video", "neighbor", 3, 5);
  const other = { range: { end: 9 }, ...clipAt("unrelated", 7, { getEndTime: async () => time(other.range.end) }) };
  const videoItems = [video, neighbor, other];
  const audioItems = [audio];
  // Return fresh wrappers on every enumeration; readback must not rely on object identity.
  const videoTrack = { id: 7, getTrackItems: () => videoItems.map(item => ({ ...item })) };
  const audioTrack = { id: 7, getTrackItems: () => audioItems.map(item => ({ ...item })) };
  const project = sequenceWith({
    getVideoTrack: async () => videoTrack, getVideoTrackCount: async () => 1,
    getAudioTrack: async () => audioTrack, getAudioTrackCount: async () => 1
  });
  project.lockedAccess = callback => {
    assert.equal(locked, false);
    locked = true;
    try { callback(); } finally { locked = false; }
  };
  const execute = project.executeTransaction;
  project.executeTransaction = (callback, label) => {
    assert.equal(locked, true);
    assert.equal(label, "Edit selected track items");
    transactions++;
    return execute(callback);
  };
  const args = { projectGuid, sequenceGuid, items: [
    { mediaType: "video", ...clipArguments().itemSelector, endTicks: time(3).ticks },
    { mediaType: "audio", ...clipArguments().itemSelector, endTicks: time(3).ticks }
  ] };
  return { invoke: loadBridge({}, project), project, actions, args, videoItems, audioItems, audioTrack, get transactions() { return transactions; } };
}

test("batch move edits explicit A/V clips in one locked transaction and reads back their new selectors", async () => {
  const fixture = batchTimeline();
  const { args, actions, invoke } = fixture;
  args.items.push({ mediaType: "video", trackId: 7, projectItemId: "neighbor", startTicks: time(3).ticks, endTicks: time(5).ticks });
  const result = await invoke("editTrackItems", { ...args, moveBySeconds: 1 });
  assert.equal(result.ok, true, result.error);
  assert.equal(fixture.transactions, 1);
  assert.deepEqual(actions, [["video", "neighbor", "move", 1], ["video", "target", "move", 1], ["audio", "target", "move", 1]]);
  assert.equal(result.result.editedCount, 3);
  assert.deepEqual(JSON.parse(JSON.stringify(result.result.items)), [
    { mediaType: "video", trackId: 7, projectItemId: "target", startTicks: time(1).ticks, endTicks: time(4).ticks, inTicks: time(1).ticks, outTicks: time(4).ticks },
    { mediaType: "audio", trackId: 7, projectItemId: "target", startTicks: time(1).ticks, endTicks: time(4).ticks, inTicks: time(0).ticks, outTicks: time(3).ticks },
    { mediaType: "video", trackId: 7, projectItemId: "neighbor", startTicks: time(4).ticks, endTicks: time(6).ticks, inTicks: time(1).ticks, outTicks: time(3).ticks }
  ]);
  const replay = await invoke("editTrackItems", { ...args, moveBySeconds: 1 });
  assert.equal(replay.ok, false);
  assert.match(replay.error, /resolved to 0 clips/);
  assert.equal(fixture.transactions, 1);
});

test("batch trim uses the same edge offsets while preserving each clip's source mapping", async () => {
  const fixture = batchTimeline();
  const result = await fixture.invoke("editTrackItems", { ...fixture.args, trimStartBySeconds: 0.5, trimEndBySeconds: 1 });
  assert.equal(result.ok, true, result.error);
  assert.equal(fixture.transactions, 1);
  assert.deepEqual(fixture.actions, [["video", "target", "head", 0.5], ["video", "target", "tail", 2],
    ["audio", "target", "head", 0.5], ["audio", "target", "tail", 2]]);
  const [video, audio] = result.result.items;
  assert.equal(video.inTicks, time(1.5).ticks);
  assert.equal(video.outTicks, time(3).ticks);
  assert.equal(audio.inTicks, time(0.5).ticks);
  assert.equal(audio.outTicks, time(2).ticks);
  const replay = await fixture.invoke("editTrackItems", { ...fixture.args, items: result.result.items, trimEndBySeconds: 0.5 });
  assert.equal(replay.ok, true, replay.error);
  const stale = await fixture.invoke("editTrackItems", { ...fixture.args, items: result.result.items, trimEndBySeconds: 0.5 });
  assert.equal(stale.ok, false);
  assert.match(stale.error, /selected clip end changed/);
  assert.equal(fixture.transactions, 2);
});

test("batch editing rejects invalid ranges, missing A/V candidates, and unsafe selectors before committing", async () => {
  const fixture = batchTimeline();
  const { args, invoke } = fixture;
  for (const [changes, error] of [
    [{ items: [args.items[0]], trimEndBySeconds: 1 }, /include overlapping same-source A\/V/],
    [{ items: [args.items[0], args.items[0]], moveBySeconds: 1 }, /duplicate clip identity/i],
    [{ items: [{ ...args.items[0], startTicks: "invalid" }], moveBySeconds: 1 }, /from listTimeline/],
    [{ moveBySeconds: 1 }, /overlap another clip/],
    [{ moveBySeconds: -1 }, /positive interval/],
    [{ trimStartBySeconds: 2, trimEndBySeconds: 1 }, /positive interval/],
    [{ trimStartBySeconds: -1 }, /nonnegative/],
    [{ trimStartBySeconds: null, trimEndBySeconds: 1 }, /finite number/],
    [{ moveBySeconds: 1, trimEndBySeconds: 1 }, /either moveBySeconds/],
    [{ sequenceGuid: undefined, trimEndBySeconds: 1 }, /sequenceGuid is required/]
  ]) {
    const result = await invoke("editTrackItems", { ...args, ...changes });
    assert.equal(result.ok, false);
    assert.match(result.error, error);
  }
  assert.equal(fixture.transactions, 0);
  assert.deepEqual(fixture.actions, []);
});

test("batch editing rejects ambiguous clips, locked tracks, and unverified retimed trims", async () => {
  const fixture = batchTimeline();
  const { args, invoke, videoItems, audioItems, audioTrack } = fixture;
  videoItems.push(videoItems[0]);
  const ambiguous = await invoke("editTrackItems", { ...args, trimEndBySeconds: 1 });
  assert.match(ambiguous.error, /resolved to 2 clips/);
  videoItems.pop();
  audioTrack.locked = true;
  const locked = await invoke("editTrackItems", { ...args, trimEndBySeconds: 1 });
  assert.match(locked.error, /target track is locked/);
  audioTrack.locked = false;
  audioItems[0].isSpeedReversed = async () => true;
  const reversed = await invoke("editTrackItems", { ...args, trimEndBySeconds: 1 });
  assert.match(reversed.error, /forward 1x clips/);
  fixture.project.lockedAccess = undefined;
  const noLock = await invoke("editTrackItems", { ...args, trimEndBySeconds: 1 });
  assert.match(noLock.error, /requires Premiere project lockedAccess/);
  assert.equal(fixture.transactions, 0);
  assert.deepEqual(fixture.actions, []);
});

test("batch edit readback rejects a silent audio no-op and unrelated mutations", async () => {
  for (const behavior of [{ noOpAudio: true }, { changeUnrelated: true }]) {
    const fixture = batchTimeline(behavior);
    const result = await fixture.invoke("editTrackItems", { ...fixture.args, trimEndBySeconds: 1 });
    assert.equal(result.ok, false);
    assert.match(result.error, /postcondition.*selected and unrelated A\/V clip timeline and source ranges/i);
    assert.equal(fixture.transactions, 1);
  }
});

test("setting a source range requires native in and out readback", async () => {
  const clip = {
    ...mediaItem("range"),
    createSetInOutPointsAction: () => () => {},
    getInPoint: async () => time(0),
    getOutPoint: async () => time(4)
  };
  const run = loadBridge({ Constants: { MediaType: { ANY: 0 } } }, projectItems([clip]));
  const failed = await run("setProjectItemInOut", { projectGuid, projectItemId: "range", inSeconds: 1, outSeconds: 3 });
  assert.equal(failed.ok, false);
  clip.createSetInOutPointsAction = (start, end) => () => {
    clip.getInPoint = async () => start;
    clip.getOutPoint = async () => end;
  };
  const passed = await run("setProjectItemInOut", { projectGuid, projectItemId: "range", inSeconds: 1, outSeconds: 3 });
  assert.equal(passed.ok, true);
  assert.equal(passed.result.outPoint.seconds, 3);
});

test("a transition is verified only after a new item spans the intended boundary", async () => {
  const effects = [];
  const target = clipAt("target", 0, { createAddVideoTransitionAction: () => () => {} });
  const track = { id: 7, getTrackItems: type => type === 1 ? [target] : effects };
  const project = sequenceWith({ getVideoTrack: async () => track, getVideoTrackCount: async () => 1 });
  class AddTransitionOptions {
    setApplyToStart() { return this; }
    setDuration() { return this; }
    setForceSingleSided() { return this; }
    setTransitionAlignment() { return this; }
  }
  const run = loadBridge({
    Constants: { TrackItemType: { CLIP: 1, TRANSITION: 2 } },
    TransitionFactory: { createVideoTransition: () => ({}) }, AddTransitionOptions
  }, project);
  const args = { ...clipArguments(), matchName: "test transition", durationSeconds: 0.5 };
  const missing = await run("addVideoTransition", args);
  assert.equal(missing.ok, false);
  target.createAddVideoTransitionAction = () => () => effects.push({
    getStartTime: () => time(0), getEndTime: () => time(0.5)
  });
  const passed = await run("addVideoTransition", args);
  assert.equal(passed.ok, true);
  assert.equal(passed.result.verification, "new_transition_span");
});

function captionSequence(tracks) {
  return sequenceWith({
    getCaptionTrackCount: async () => tracks.length,
    getCaptionTrack: async index => tracks[index]
  });
}

test("caption tracks are listed read-only and unavailable hosts report no support", async () => {
  const tracks = [
    { id: 21, name: "Captions 1", muted: false, isMuted: async () => false },
    { id: 22, name: "Captions 2", muted: true, isMuted: async () => true }
  ];
  const project = captionSequence(tracks);
  const listed = await loadBridge({}, project)("listCaptionTracks", { projectGuid, sequenceGuid });
  assert.equal(listed.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(listed.result)), { supported: true, tracks: [
    { index: 0, id: 21, name: "Captions 1", muted: false },
    { index: 1, id: 22, name: "Captions 2", muted: true }
  ] });
  const old = await loadBridge({}, sequenceWith({}))("listCaptionTracks", { projectGuid, sequenceGuid });
  assert.equal(old.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(old.result)), { supported: false, tracks: [] });
});

test("caption track mute requires a confirmed change and postcondition readback", async () => {
  let reject = false, stale = false;
  const track = {
    id: 21, name: "Captions 1", muted: false,
    isMuted: async () => stale ? false : track.muted,
    setMute: async value => { if (reject) return false; track.muted = value; return true; }
  };
  const project = captionSequence([track]);
  const args = { projectGuid, sequenceGuid, trackIndex: 0, muted: true };
  reject = true;
  const refused = await loadBridge({}, project)("setCaptionTrackMute", args);
  assert.equal(refused.ok, false);
  assert.equal(track.muted, false);
  reject = false;
  stale = true;
  const unverified = await loadBridge({}, project)("setCaptionTrackMute", args);
  assert.equal(unverified.ok, false);
  assert.match(unverified.error, /postcondition/i);
  stale = false;
  track.muted = false;
  const passed = await loadBridge({}, project)("setCaptionTrackMute", args);
  assert.equal(passed.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(passed.result)), { index: 0, muted: true });
  const outOfRange = await loadBridge({}, project)("setCaptionTrackMute", { ...args, trackIndex: 3 });
  assert.equal(outOfRange.ok, false);
  assert.match(outOfRange.error, /not found/i);
});

test("caption track rename commits a native action and rejects empty names", async () => {
  const track = {
    id: 21, name: "Captions 1",
    createSetNameAction: name => () => { track.name = name; }
  };
  const project = captionSequence([track]);
  const empty = await loadBridge({}, project)("renameCaptionTrack", { projectGuid, sequenceGuid, trackIndex: 0, name: "  " });
  assert.equal(empty.ok, false);
  assert.equal(track.name, "Captions 1");
  const passed = await loadBridge({}, project)("renameCaptionTrack", { projectGuid, sequenceGuid, trackIndex: 0, name: "한국어 자막" });
  assert.equal(passed.ok, true);
  assert.equal(track.name, "한국어 자막");
  const unchanged = {
    id: 21, name: "Captions 1", createSetNameAction: () => () => {}
  };
  const stale = await loadBridge({}, captionSequence([unchanged]))("renameCaptionTrack", {
    projectGuid, sequenceGuid, trackIndex: 0, name: "Edited"
  });
  assert.equal(stale.ok, false);
  assert.match(stale.error, /postcondition/i);
});

test("encoder status reports availability without requiring an installed encoder", async () => {
  const old = await loadBridge({}, sequenceWith({}))("encoderStatus", {});
  assert.equal(old.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(old.result)), { available: false, ameInstalled: false });
  const manager = { isAMEInstalled: true, exportSequence: async () => true, startBatchEncode: async () => true, launchEncoder: async () => true };
  const current = await loadBridge({ EncoderManager: { getManager: () => manager } }, sequenceWith({}))("encoderStatus", {});
  assert.equal(current.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(current.result)), { available: true, ameInstalled: true, supportsQueue: true, supportsBatchStart: true, supportsLaunch: true });
});

test("encoder launch and batch start are confirmed and scoped to an inspected target", async () => {
  let launchResult = true, startResult = true, installed = true;
  const manager = {
    isAMEInstalled: installed, launchEncoder: async () => launchResult, startBatchEncode: async () => startResult
  };
  const run = loadBridge({ EncoderManager: { getManager: () => manager } }, sequenceWith({}));
  const args = { projectGuid, sequenceGuid };
  const unscoped = await run("startEncoderBatch", { projectGuid });
  assert.equal(unscoped.ok, false);
  assert.match(unscoped.error, /sequenceGuid/);
  launchResult = false;
  const launchFailed = await run("launchEncoder", args);
  assert.equal(launchFailed.ok, false);
  launchResult = true;
  const launched = await run("launchEncoder", args);
  assert.equal(launched.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(launched.result)), { launched: true, ameInstalled: true });
  startResult = false;
  const startFailed = await run("startEncoderBatch", args);
  assert.equal(startFailed.ok, false);
  startResult = true;
  installed = false;
  manager.isAMEInstalled = false;
  const missing = await run("startEncoderBatch", args);
  assert.equal(missing.ok, false);
  assert.match(missing.error, /unavailable/i);
  const launchedOnly = await loadBridge({}, sequenceWith({}))("launchEncoder", args);
  assert.equal(launchedOnly.ok, false);
  assert.match(launchedOnly.error, /EncoderManager/);
});

test("transcription language enumeration fails explicitly when the host lacks the API", async () => {
  const invoke = loadBridge({ Transcript: {} });
  const result = await invoke("transcriptionLanguages");
  assert.equal(result.ok, false);
  assert.match(result.error, /querySupportedLanguages/);
});

test("transcription language packs distinguish installed, missing and unavailable status", async () => {
  const languages = [{ displayString: "Korean", languageCode: "ko-KR", locale: "ko" },
    { displayString: "English", languageCode: "en-US", locale: "en" }];
  const invoke = loadBridge({ Transcript: {
    querySupportedLanguages: () => languages,
    isLanguagePackAvailable: code => code === "ko-KR",
  } });
  const reply = await invoke("transcriptionLanguages", { includePackAvailability: true });
  assert.equal(reply.ok, true);
  assert.deepEqual(JSON.parse(JSON.stringify(reply.result)), {
    supported: languages, packAvailability: { "ko-KR": true, "en-US": false },
  });
  assert.deepEqual(JSON.parse(JSON.stringify((await invoke("transcriptionLanguages")).result)), { supported: languages });
  const unobservable = await loadBridge({ Transcript: { querySupportedLanguages: () => languages } })(
    "transcriptionLanguages", { includePackAvailability: true });
  assert.equal(unobservable.ok, true);
  assert.equal(unobservable.result.packAvailability, null);
});
