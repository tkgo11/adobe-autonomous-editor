"""Offline regression tests of the real generated JSX and dispatch result contract."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import ae_rpc


@unittest.skipUnless(shutil.which("node"), "Node is needed to execute generated JSX")
class GeneratedJSXTests(unittest.TestCase):
    def run_plan(self, actions, host, *, result_name="result.json", managed=False, fixture_scope=False, **plan):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve(strict=True)
            result = base / result_name
            script = base / "runner.js"
            if managed:
                plan["jobRoot"] = str(base)
            if fixture_scope:
                plan["expectedProjectPath"] = str(base / "fixture.aep")
            script.write_text(
                """
const fs = require("node:fs");
const path = require("node:path");
class File {
  constructor(name) { this.fsName = name; this.name = path.basename(name); }
  get exists() { return fs.existsSync(this.fsName); }
  get length() { return fs.statSync(this.fsName).size; }
  open(mode) { this.fd = fs.openSync(this.fsName, mode); return true; }
  write(text) { return fs.writeSync(this.fd, text) > 0; }
  close() { fs.closeSync(this.fd); return true; }
  rename(name) { fs.renameSync(this.fsName, path.join(path.dirname(this.fsName), name)); return true; }
}
class CompItem {
  constructor(name, id, layers = []) { this.name = name; this.id = id; this.layers = layers; this.numLayers = layers.length; }
  layer(index) { return typeof index === "number" ? this.layers[index - 1] : this.layers.find(l => l.name === index); }
}
const $ = {os: process.platform === "win32" ? "Windows fixture" : "Macintosh fixture"};
const CloseOptions = {DO_NOT_SAVE_CHANGES: 1, PROMPT_TO_SAVE_CHANGES: 2};
const KeyframeInterpolationType = { LINEAR: 1, BEZIER: 2, HOLD: 3 };
const TrackMatteType = { ALPHA: 1, ALPHA_INVERTED: 2, LUMA: 3, LUMA_INVERTED: 4, NO_TRACK_MATTE: 5 };
const PropertyValueType = { SHAPE: 1, MARKER: 2, TEXT_DOCUMENT: 3, CUSTOM_VALUE: 4, OneD: 5 };
const RQItemStatus = { QUEUED: 1, DONE: 2 };
class Shape {}
const state = {};
const base = __dirname;
const app = {beginUndoGroup() {}, endUndoGroup() {}};
function withItems(items) {
  app.project = {file: {fsName: path.join(base, "fixture.aep")}, numItems: items.length, item(i) { return items[i-1]; }};
}
""" + host + "\n" + ae_rpc.compile_jsx({**plan, "actions": actions}, result)
                + "\nprocess.stdout.write(JSON.stringify(state));\n",
                encoding="utf-8",
            )
            process = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8")
            if process.returncode:
                raise AssertionError(process.stderr or process.stdout)
            return json.loads(result.read_text(encoding="utf-8")), json.loads(process.stdout)

    def test_dirty_untitled_project_never_closes(self):
        output, state = self.run_plan([{"op": "newProject"}], """
app.project = {numItems: 0, dirty: true, file: null, close() { state.closed = true; }};
app.newProject = function() { state.created = true; return app.project; };
""")
        self.assertFalse(output["ok"])
        self.assertEqual(state, {})

    def test_property_tree_pages_typed_values_and_unsupported_controls(self):
        output, _ = self.run_plan([{"op": "inspectPropertyTree", "comp": 1, "layerId": 5,
                                    "offset": 1, "limit": 2}], """
const children = [
  {name:'Skip', matchName:'skip'},
  {name:'Amount', matchName:'amount', propertyValueType:PropertyValueType.OneD,
   value:25, numKeys:0, canVaryOverTime:true, hasMin:true, minValue:0, hasMax:true, maxValue:100},
  {name:'Custom', matchName:'custom', propertyValueType:PropertyValueType.CUSTOM_VALUE}
];
const layer = {id:5, numProperties:3, property(i){return children[i-1];}};
withItems([new CompItem('Comp', 1, [layer])]);
""")
        self.assertTrue(output["ok"], output)
        tree = output["actions"][0]["properties"]
        self.assertEqual(tree["total"], 3)
        self.assertEqual(tree["items"][0]["path"], [2])
        self.assertEqual(tree["items"][0]["snapshot"]["value"], 25)
        self.assertEqual(tree["items"][0]["maxValue"], 100)
        self.assertIn("valueUnavailable", tree["items"][1])

    def test_video_switch_uses_native_enabled_property(self):
        output, state = self.run_plan([{"op":"setLayerSwitches", "comp":1, "layerId":5,
                                        "videoEnabled":False}], """
const layer = {id:5, enabled:true};
Object.defineProperty(layer, 'videoEnabled', {set(){throw new Error('Unsupported native setter');}});
withItems([new CompItem('Comp',1,[layer])]);
Object.defineProperty(layer,'enabled',{get(){return true;},set(v){state.videoEnabled=v;}});
""", fixture_scope=True)
        self.assertTrue(output["ok"], output)
        self.assertFalse(state["videoEnabled"])

    def test_renderer_selection_rejects_unavailable_renderer(self):
        for requested, expected in (("Classic 3D", True), ("Missing", False)):
            output, _ = self.run_plan([{"op":"setCompProperties", "comp":1, "renderer":requested,
                                            "shutterAngle":180,"shutterPhase":-90}], """
const comp = new CompItem('Comp',1,[]);
comp.renderers=['Classic 3D'];comp.renderer='Classic 3D';comp.shutterAngle=0;comp.shutterPhase=0;
withItems([comp]);
""", fixture_scope=True)
            self.assertEqual(output["ok"], expected, output)

    def test_project_color_reads_native_values_and_detects_ignored_setter(self):
        host = """
withItems([]);
Object.assign(app.project, {workingSpace:'Rec.709 Gamma 2.4', bitsPerChannel:16,
  linearizeWorkingSpace:true, linearBlending:false,
  listColorProfiles(){return ['Rec.709 Gamma 2.4'];}});
"""
        output, _ = self.run_plan([
            {"op": "setProjectColor", "bitsPerChannel": 32},
            {"op": "projectInfo", "includeColorProfiles": True},
        ], host, fixture_scope=True)
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["actions"][0]["color"], {
            "workingSpace": "Rec.709 Gamma 2.4", "bitsPerChannel": 32,
            "linearizeWorkingSpace": True, "linearBlending": False,
        })
        self.assertEqual(output["actions"][1]["colorProfiles"], ["Rec.709 Gamma 2.4"])
        output, _ = self.run_plan(
            [{"op": "setProjectColor", "linearBlending": True}],
            host + "Object.defineProperty(app.project,'linearBlending',{get(){return false;},set(v){}});",
            fixture_scope=True,
        )
        self.assertFalse(output["ok"])
        self.assertIn("linearBlending readback mismatch", output["error"])

    def test_track_matte_round_trip_and_no_op_detection(self):
        host = """
const matte={id:7,name:'Matte'};
const target={id:5,name:'Target',hasTrackMatte:false,trackMatteLayer:null,
  setTrackMatte(layer,type){this.hasTrackMatte=true;this.trackMatteLayer=layer;this.trackMatteType=type;},
  removeTrackMatte(){this.hasTrackMatte=false;this.trackMatteLayer=null;}};
withItems([new CompItem('Comp',1,[target,matte])]);
"""
        attach = {"op": "setTrackMatte", "comp": 1, "layerId": 5, "matteLayerId": 7, "matteType": "luma_inverted"}
        output, _ = self.run_plan([
            attach,
            {"op": "inspectComp", "comp": 1},
            {"op": "removeTrackMatte", "comp": 1, "layerId": 5},
        ], host, fixture_scope=True)
        self.assertTrue(output["ok"], output)
        attached = {"present": True, "layerId": 7, "type": "LUMA_INVERTED"}
        self.assertEqual(output["actions"][0]["trackMatte"], attached)
        self.assertEqual(output["actions"][1]["composition"]["layers"][0]["trackMatte"], attached)
        self.assertEqual(output["actions"][2]["trackMatte"], {"present": False, "layerId": None, "type": None})
        output, _ = self.run_plan([attach], host + "target.setTrackMatte=function(){};", fixture_scope=True)
        self.assertFalse(output["ok"])
        self.assertIn("Track matte readback mismatch", output["error"])

    def test_effect_probe_batches_installed_controls_and_caps_page_size(self):
        host="""
const parameters=[
 {name:'Amount',matchName:'amount',propertyValueType:PropertyValueType.OneD,value:10,numKeys:0,canVaryOverTime:true,
  setValue(value){this.value=value;},setValueAtTime(time,value){this.keys=[time,value];this.numKeys=1;},
  nearestKeyIndex(){return 1;},keyTime(){return this.keys[0];},keyValue(){return this.keys[1];},removeKey(){this.numKeys=0;}},
 {name:'Mode',matchName:'mode',propertyValueType:PropertyValueType.CUSTOM_VALUE,value:null,numKeys:0}
];
const effectParade={canAddProperty(){return true;},addProperty(name){
 return {name,matchName:name,numProperties:2,property(i){return parameters[i-1];},remove(){state.removed=true;}};
}};
const probeLayer={property(){return effectParade;}};
const probeComposition={layers:{addSolid(){return probeLayer;}}};
app.project={file:{fsName:path.join(base,'fixture.aep')},numItems:0,
 items:{addComp(){return probeComposition;}}};
app.effects=[{matchName:'effect.a',displayName:'Effect A',category:'Test'}];
"""
        output,state=self.run_plan([{"op":"probeEffectControls","offset":0,"limit":1}],host,managed=True)
        self.assertTrue(output["ok"],output)
        self.assertEqual(output["actions"][0]["effectProbe"]["items"][0]["state"],"ATTACHED")
        self.assertEqual(output["actions"][0]["effectProbe"]["items"][0]["parameters"][0]["probeState"],"NUMERIC_MUTATION_NOT_RUN")
        self.assertEqual(output["actions"][0]["effectProbe"]["items"][0]["parameters"][1]["probeState"],"READ_ONLY_ONLY")
        self.assertEqual(output["actions"][0]["effectProbe"]["mutationState"],"NOT_RUN")
        self.assertTrue(state["removed"])
        with self.assertRaises(ValueError):
            ae_rpc.compile_jsx({"actions":[{"op":"probeEffectControls","limit":21}]},Path("result.json"))

    def test_comp_audio_gain_snapshot_uses_plan_channel_order(self):
        output, _ = self.run_plan([{"op": "inspectComp", "comp": 1}], """
const layer={id:5,name:'Audio',enabled:false,audioEnabled:true,
 property(name){if(name==='ADBE Audio Group')return {property(){return {value:[-6,-3]};}};return null;}};
withItems([new CompItem('Comp',1,[layer])]);
""")
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["actions"][0]["composition"]["layers"][0]["audioGainDb"], [-3, -6])

    def test_missing_dirty_state_fails_closed(self):
        output, state = self.run_plan([{"op": "newProject"}], """
app.project = {numItems: 0, file: null, close() { state.closed = true; }};
app.newProject = function() { state.created = true; return app.project; };
""")
        self.assertFalse(output["ok"])
        self.assertEqual(state, {})

    def test_clean_empty_project_can_be_replaced_and_identity_reported(self):
        output, state = self.run_plan([{"op": "newProject"}], """
app.project = {numItems: 0, dirty: false, file: null};
app.newProject = function() { state.created = true; return app.project = {numItems: 0, dirty: false, file: null}; };
""")
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["actions"][0]["project"]["path"], None)
        self.assertEqual(state, {"created": True})

    def test_opening_another_project_preserves_current_project(self):
        output, state = self.run_plan([{"op": "openProject", "path": "/other.aep"}], """
app.project = {numItems: 0, dirty: false, file: {fsName: "/user.aep"}};
app.open = function() { state.opened = true; };
""")
        self.assertFalse(output["ok"])
        self.assertEqual(state, {})

    def test_project_identity_mismatch_precedes_mutation(self):
        output, state = self.run_plan([{"op": "createFolder", "name": "Title"}], """
app.project = {file: {fsName: "/user.aep"}, items: {addFolder() { state.changed = true; }}};
""", expectedProjectPath="/job.aep")
        self.assertFalse(output["ok"])
        self.assertEqual(state, {})

    def test_standalone_mutation_cannot_modify_unowned_dirty_project(self):
        output, state = self.run_plan([{"op": "createFolder", "name": "Title"}], """
app.project = {dirty:true, file: {fsName: path.join(base, 'unrelated.aep')},
  items: {addFolder() { state.changed = true; }}};
""")
        self.assertFalse(output["ok"], output)
        self.assertEqual(state, {})

    def test_standalone_created_project_is_owned_by_followup_actions(self):
        output, state = self.run_plan([{"op": "newProject"}, {"op": "createFolder", "name": "Title"}], """
app.project = {numItems: 0, dirty: false, file: null};
app.newProject = () => (app.project = {numItems: 0, dirty: false, file: null,
    items: {addFolder(name) { state.created = name; }}});
""")
        self.assertTrue(output["ok"], output)
        self.assertEqual(state, {"created": "Title"})

    def test_standalone_explicitly_opened_project_is_owned_by_followup_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "test.aep"
            target.write_text("fixture", encoding="utf-8")
            output, state = self.run_plan([{"op": "openProject", "path": str(target)},
                                           {"op": "createFolder", "name": "Title"}], """
app.project = {numItems: 0, dirty: false, file: null};
app.open = file => (app.project = {numItems: 0, dirty: false, file,
    items: {addFolder(name) { state.created = name; }}});
""")
        self.assertTrue(output["ok"], output)
        self.assertEqual(state, {"created": "Title"})

    def test_confirming_an_already_open_project_does_not_confer_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "already-open.aep"
            encoded = json.dumps(str(target), ensure_ascii=False)
            output, state = self.run_plan([{"op": "openProject", "path": str(target)},
                                           {"op": "createFolder", "name": "Title"}], f"""
app.project = {{numItems: 0, dirty: true, file: new File({encoded}),
  items: {{addFolder() {{ state.changed = true; }}}}}};
app.open = () => {{ state.opened = true; }};
""")
        self.assertFalse(output["ok"], output)
        self.assertEqual([result["op"] for result in output["actions"]], ["openProject"])
        self.assertEqual(state, {})

    def test_name_only_effect_mask_and_property_selectors_reject_duplicates(self):
        host = """
function property() { return {name: 'Amount', matchName: 'ADBE Amount', propertyValueType: PropertyValueType.OneD, value: 0,
  setValue(value) { state.changed = value; this.value = value; }}; }
function group(name, matchName, entries) { return {name, matchName, numProperties: entries.length,
  property(selector) { return typeof selector === 'number' ? entries[selector - 1] :
    entries.find(entry => entry.name === selector || entry.matchName === selector); }}; }
const first = group('Blur', 'ADBE Blur', [property(), property()]);
const effects = group('Effects', 'ADBE Effect Parade', [first, group('Blur', 'ADBE Blur', [property()])]);
const masks = group('Masks', 'ADBE Mask Parade', [group('Mask', 'ADBE Mask Atom', []), group('Mask', 'ADBE Mask Atom', [])]);
const layer = {...group('Layer', 'ADBE AV Layer', [effects, masks]), id: 5};
withItems([new CompItem('Comp', 1, [layer])]);
"""
        attempts = [
            {"op": "setEffectProperty", "effectName": "BLUR", "property": 1, "value": 4},
            {"op": "setEffectProperty", "effectIndex": 1, "property": "Amount", "value": 4},
            {"op": "setMaskProperties", "maskName": "Mask", "inverted": True},
            {"op": "setProperty", "path": ["ADBE Effect Parade", "ADBE Blur", 1], "value": 4},
        ]
        for action in attempts:
            with self.subTest(action=action):
                output, state = self.run_plan([{**action, "comp": 1, "layerId": 5}], host, fixture_scope=True)
                self.assertFalse(output["ok"], output)
                self.assertIn("Ambiguous", output["error"])
                self.assertEqual(state, {})
        output, state = self.run_plan([{"op": "setEffectProperty", "comp": 1, "layerId": 5,
                                        "effectName": "Blur", "effectIndex": 2, "property": 1, "value": 4}],
                                      host, fixture_scope=True)
        self.assertTrue(output["ok"], output)
        self.assertEqual(state, {"changed": 4})

    def test_managed_action_requires_job_owned_project(self):
        output, state = self.run_plan([{"op": "createFolder", "name": "Title"}], """
app.project = {file: {fsName: path.join(base, '..', 'personal.aep')}, items: {addFolder() { state.changed = true; }}};
""", managed=True)
        self.assertFalse(output["ok"], output)
        self.assertEqual(state, {})

    def test_close_requires_clean_owned_project_and_checks_postcondition(self):
        output, state = self.run_plan([{"op": "closeProject"}], """
app.project = {file: {fsName: path.join(base, 'checkpoint.aep')}, dirty: false, numItems: 3,
  close(option) { state.option = option; app.project = {file: null, numItems: 0, dirty: false}; return true; }
};
""", managed=True)
        self.assertTrue(output["ok"], output)
        self.assertEqual(state, {"option": 2})

    def test_host_catalogs_enumerate_native_effect_and_font_metadata_without_app_changes(self):
        output, state = self.run_plan([
            {"op": "listEffects", "limit": 1, "offset": 1},
            {"op": "listFonts", "limit": 1},
        ], """
app.beginUndoGroup = () => { state.opened = true; };
app.effects = [
  {displayName: "First", matchName: "ADBE First", category: "Color", version: "1.0"},
  {displayName: "Second", matchName: "ADBE Second", category: "Color", version: "2.0"}
];
app.fonts = {allFonts: [[{familyName: "Fixture", styleName: "Regular", postScriptName: "Fixture-Regular"}]]};
""")
        self.assertTrue(output["ok"], output)
        effects, fonts = output["actions"]
        self.assertEqual(effects["effects"]["total"], 2)
        self.assertEqual(effects["effects"]["items"][0]["matchName"], "ADBE Second")
        self.assertEqual(fonts["fonts"]["items"][0]["postScriptName"], "Fixture-Regular")
        self.assertEqual(state, {})

    def test_render_queue_list_requires_explicit_project_and_reads_templates(self):
        host = """
app.project = {file: {fsName: "/job.aep"}, renderQueue: {numItems: 1, item() {
  return {status: 1, render: true, comp: {id: 11, name: "Fixture"},
    templates: ["Best Settings"], numOutputModules: 1, outputModule() {
      return {file: null, templates: ["Lossless"]};
    }};
}}};
"""
        rejected, _ = self.run_plan([{"op": "inspectRenderQueue"}], host)
        self.assertFalse(rejected["ok"])
        report, _ = self.run_plan([{"op": "inspectRenderQueue"}], host, expectedProjectPath="/job.aep")
        self.assertTrue(report["ok"], report)
        item = report["actions"][0]["renderQueue"]["items"][0]
        self.assertEqual(item["compId"], 11)
        self.assertEqual(item["outputModules"][0]["templates"], ["Lossless"])

    def test_comp_snapshot_contains_native_id_and_layer_identity(self):
        output, _ = self.run_plan([{"op": "inspectComp", "comp": 41}], """
withItems([new CompItem("Comp", 41, [{name: "Title", id: 52, inPoint: 0, outPoint: 1}])]);
""")
        self.assertTrue(output["ok"], output)
        comp = output["actions"][0]["composition"]
        self.assertEqual(comp["id"], 41)
        self.assertEqual(comp["layers"][0]["id"], 52)

    def test_property_snapshot_contains_key_times_and_expression_state(self):
        output, _ = self.run_plan([{ "op":"inspectProperty", "comp":"Comp", "name":"Layer", "path":["Opacity"]}], """
const property = {propertyValueType: PropertyValueType.OneD, value: 25, canSetExpression: true,
    expression: "value", expressionEnabled: true, expressionError: "", numKeys: 1,
    keyTime() { return 0.5; }, keyValue() { return 75; }};
withItems([new CompItem("Comp", 1, [{name: "Layer", property() { return property; }}])]);
""")
        self.assertTrue(output["ok"], output)
        inspected = output["actions"][0]["property"]
        self.assertEqual(inspected["value"], 25)
        self.assertEqual(inspected["keys"], [{"index": 1, "time": 0.5, "value": 75}])
        self.assertEqual(inspected["expression"], {"source": "value", "enabled": True, "error": ""})

    def test_render_requires_declared_output_and_verifies_written_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "render.mov"
            output, _ = self.run_plan([
                {"op": "queueRender", "comp": "Comp", "outputPath": str(artifact)},
                {"op": "renderQueueRender"},
            ], """
const comp = new CompItem("Comp", 41), rows = [], outputModule = {};
withItems([comp]);
app.project.renderQueue = {
  get numItems() { return rows.length; },
  item(index) { return rows[index - 1]; },
  items: {add(c) {const row = {comp:c, render: true, status: RQItemStatus.QUEUED,
    numOutputModules: 1, outputModule() { return outputModule; }}; rows.push(row); return row;}},
  render() {rows[0].status = RQItemStatus.DONE; fs.writeFileSync(outputModule.file.fsName, 'rendered');}
};
""", fixture_scope=True)
            self.assertTrue(output["ok"], output)
            self.assertEqual(output["actions"][1]["artifacts"], [{
                "queueIndex": 1, "compId": 41, "path": str(artifact), "size": 8,
            }])

    def test_render_without_explicit_output_cannot_use_host_default_path(self):
        output, state = self.run_plan([{"op": "queueRender", "comp": "Comp"}, {"op": "renderQueueRender"}], """
const comp = new CompItem("Comp", 41), rows = [];
withItems([comp]);
app.project.renderQueue = {
  get numItems() { return rows.length; },
  item(index) { return rows[index - 1]; },
  items: {add(c) {const row = {comp:c, render: true, status: RQItemStatus.QUEUED,
    numOutputModules: 1, outputModule() { return {file: new File(path.join(base, 'default.mov'))}; }};
    rows.push(row); return row;}},
  render() {state.started = true;}
};
""", fixture_scope=True)
        self.assertFalse(output["ok"], output)
        self.assertEqual(state, {})

    def test_duplicate_composition_or_layer_names_require_stable_identity(self):
        host = """
const layers = [{name: "Layer", id: 5}, {name: "Layer", id: 6}];
withItems([new CompItem("Comp", 1), new CompItem("Comp", 2, layers)]);
"""
        for comp in ("Comp", {"id": 2}):
            with self.subTest(comp=comp):
                output, _ = self.run_plan([{"op": "setLayerTiming", "comp": comp, "name": "Layer", "inPoint": 1}], host, fixture_scope=True)
                self.assertIn("ambiguous", output["error"].lower())
        output, state = self.run_plan(
            [{"op": "setLayerTiming", "comp": {"id": 2}, "layerId": 6, "inPoint": 1}],
            host + "Object.defineProperty(layers[1], 'inPoint', {set(v) {state.inPoint = v;}});",
            fixture_scope=True,
        )
        self.assertTrue(output["ok"], output)
        self.assertEqual(state, {"inPoint": 1})

    def test_invalid_interpolation_leaves_existing_keyframe_alone(self):
        host = """
const property = {setInterpolationTypeAtKey(index, a, b) { state.changed = [index, a, b]; }};
withItems([new CompItem("Comp", 1, [{name: "Layer", property() { return property; }}])]);
"""
        output, state = self.run_plan([{"op":"setKeyframeInterpolation", "comp":"Comp", "name":"Layer", "path":["Position"],
                                        "keyIndex":1, "inType":"TYPO"}], host, fixture_scope=True)
        self.assertFalse(output["ok"])
        self.assertIn("interpolation", output["error"].lower())
        self.assertEqual(state, {})

    def test_invalid_expression_restores_previous_expression(self):
        output, state = self.run_plan([{"op": "setExpression", "comp": "Comp", "name": "Layer", "path": ["Position"],
                                        "expression": "bad("}], """
state.expression = "value";
state.enabled = true;
const property = {
  canSetExpression: true,
  get expression() { return state.expression; },
  set expression(value) { state.expression = value; },
  get expressionEnabled() { return state.enabled; },
  set expressionEnabled(value) { state.enabled = value; },
  get expressionError() { return state.expression === "bad(" ? "SyntaxError" : ""; }
};
withItems([new CompItem("Comp", 1, [{name: "Layer", property() { return property; }}])]);
""", fixture_scope=True)
        self.assertFalse(output["ok"])
        self.assertIn("SyntaxError", output["error"])
        self.assertEqual(state, {"expression": "value", "enabled": True})

    def test_generic_set_property_converts_native_shape(self):
        output, state = self.run_plan([{"op": "setProperty", "comp": "Comp", "name": "Layer", "path": ["Path"],
                                        "value": {"vertices": [[1, 2]], "inTangents": [[0, 0]], "outTangents": [[0, 0]]}}], """
const property = {
  propertyValueType: PropertyValueType.SHAPE,
  setValue(value) { state.nativeShape = value instanceof Shape; this.value = value; }
};
withItems([new CompItem("Comp", 1, [{name: "Layer", property() { return property; }}])]);
""", fixture_scope=True)
        self.assertTrue(output["ok"], output)
        self.assertEqual(state, {"nativeShape": True})

    def test_render_refuses_unrelated_armed_queue_row(self):
        output, state = self.run_plan([{"op": "renderQueueRender"}], """
app.project = {file: {fsName: path.join(base, "fixture.aep")}, renderQueue: {numItems: 1, item() { return {render: true, status: RQItemStatus.QUEUED}; },
    render() { state.started = true; }
}};
""", fixture_scope=True)
        self.assertFalse(output["ok"])
        self.assertEqual(state, {})

    def test_menu_without_verifier_does_not_run(self):
        output, state = self.run_plan([{"op": "executeMenuCommand", "commandId": 42}], """
withItems([]);
app.executeCommand = id => { state.command = id; };
""", fixture_scope=True)
        self.assertFalse(output["ok"])
        self.assertEqual(state, {})

    @unittest.skipIf(sys.platform == "win32", "fixture uses a POSIX filename")
    def test_unicode_quoted_backslash_result_path_round_trips(self):
        output, _ = self.run_plan([], "", result_name='클립 "A"\\후반.json')
        self.assertTrue(output["ok"])


class DispatchTests(unittest.TestCase):
    def test_managed_plan_cannot_publish_receipt_outside_job(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "job"
            root.mkdir()
            with self.assertRaisesRegex(ValueError, "result file escapes jobRoot"):
                ae_rpc.compile_jsx({"actions": [], "jobRoot": str(root)}, root.parent / "outside.json")

    def test_malformed_job_root_is_a_validation_error(self):
        with self.assertRaisesRegex(ValueError, "jobRoot"):
            ae_rpc.compile_jsx({"actions": [], "jobRoot": None}, Path("result.json"))

    def test_compile_rejects_unknown_operations_before_prior_actions_can_run(self):
        with self.assertRaisesRegex(ValueError, "Unsupported AE action"):
            ae_rpc.compile_jsx({"actions": [{"op": "save"}, {"op": "toString"}]}, Path("result.json"))

    def test_add_keyframe_requires_explicit_time(self):
        with self.assertRaisesRegex(ValueError, "time"):
            ae_rpc.compile_jsx({"actions": [{"op": "addKeyframe", "comp": 2, "layerId": 4,
                                            "path": ["Opacity"], "value": 20}]}, Path("result.json"))

    def test_a_plan_field_alone_cannot_authorize_a_menu_command(self):
        with self.assertRaisesRegex(ValueError, "operator authorization"):
            ae_rpc.compile_jsx({"actions": [{"op": "executeMenuCommand", "authorized": True,
                                            "commandId": 12, "expect": {"activeItemId": 4}}]}, Path("result.json"))

    def test_managed_destination_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "job"
            root.mkdir()
            outside = Path(directory) / "elsewhere"
            outside.mkdir()
            try:
                (root / "redirect").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("Current account cannot create directory symlinks")
            with self.assertRaisesRegex(ValueError, "escapes jobRoot"):
                ae_rpc.compile_jsx({"jobRoot": str(root), "actions": [
                    {"op": "saveAs", "path": str(root / "redirect" / "work.aep")},
                ]}, root / "result.json")

    def test_wrong_execution_result_never_becomes_success(self):
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.json"
            jsx = Path(directory) / "job.jsx"
            jsx.write_text(ae_rpc.compile_jsx({"actions": []}, result), encoding="utf-8")

            def dispatcher(*args, **kwargs):
                result.write_text('{"ok":true,"executionId":"other","actions":[]}', encoding="utf-8")
                return Mock(poll=Mock(return_value=0))

            with patch.object(ae_rpc.platform, "system", return_value="Windows"), patch.object(
                ae_rpc.subprocess, "Popen", side_effect=dispatcher
            ):
                output = ae_rpc.dispatch("AfterFX.exe", jsx, result, timeout=0.02)
            self.assertFalse(output["ok"], output)
            self.assertEqual(output["outcome"], "UNKNOWN_OUTCOME")

    def test_dispatch_uses_private_validated_script_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory).resolve() / "result.json"
            source = result.with_suffix(".jsx")
            original = ae_rpc.compile_jsx({"actions": []}, result)
            source.write_text(original, encoding="utf-8")

            def observe(command, **kwargs):
                dispatched = Path(command[-1])
                self.assertNotEqual(dispatched, source)
                source.write_text("replaced after validation", encoding="utf-8")
                self.assertEqual(dispatched.read_text(encoding="utf-8"), original)
                return Mock(poll=Mock(return_value=1))

            with patch.object(ae_rpc.platform, "system", return_value="Windows"), patch.object(
                ae_rpc.subprocess, "Popen", side_effect=observe
            ):
                report = ae_rpc.dispatch("AfterFX.exe", source, result, timeout=0.1)
            self.assertEqual(report["outcome"], "UNKNOWN_OUTCOME")

    def test_mac_dispatch_uses_documented_script_event_and_separate_jsx_argument(self):
        bundle = PurePosixPath('/Applications/Adobe After Effects 2025/Adobe After Effects 2025.app')
        binary = bundle / "Contents/MacOS/After Effects"
        with tempfile.TemporaryDirectory() as directory:
            jsx = Path(directory) / '타이틀 1.jsx'
            self.check_mac_dispatch(binary, bundle, jsx)

    def check_mac_dispatch(self, binary, bundle, jsx):
        command = ae_rpc.dispatch_command(str(binary), jsx, system="Darwin")
        self.assertEqual(command[0], "/usr/bin/osascript")
        self.assertEqual(command[-1], str(jsx.resolve()))
        self.assertTrue(any("DoScriptFile" in argument for argument in command))
        self.assertTrue(any(str(bundle) in argument for argument in command))


if __name__ == "__main__":
    unittest.main()
