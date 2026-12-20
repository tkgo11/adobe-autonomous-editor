"""Execute AME callback code against a deterministic host contract fixture."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from ame_rpc import SCRIPT, SERIALIZER
from operation_contracts import is_read_only, validate_action


@unittest.skipUnless(shutil.which("node"), "Node is required")
class AMEScriptTests(unittest.TestCase):
    def test_plan_contract_requires_queue_ownership_and_artifact_verification(self):
        inspect = {"engine": "media_encoder", "args": {"operation": "inspect"}}
        self.assertTrue(is_read_only(inspect))
        validate_action(inspect, "test", strict=True)
        encode = {"engine": "media_encoder", "args": {"operation": "encode", "source": "source.mp4",
                  "preset": "preset.epr", "output": "out.mp4", "exclusiveSession": True}}
        self.assertFalse(is_read_only(encode))
        with self.assertRaises(SystemExit):
            validate_action(encode, "test", strict=True)
        encode["verify"] = {"engine": "artifact", "path": "out.mp4",
                            "assertions": [{"path": "/exists", "op": "eq", "value": True}]}
        validate_action(encode, "test", strict=True)

    def test_cancellation_waits_for_native_stopped_state(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            plan = {"executionId": "cancel-fixture", "operation": "encode", "source": "source.mp4",
                    "preset": "preset.epr", "output": "output.mp4", "cancelFile": "cancel",
                    "timeoutMs": 1000}
            source = SCRIPT.replace("__SERIALIZER__", SERIALIZER)
            for placeholder, value in (("__PLAN__", plan), ("__RESULT__", str(work / "result.json")),
                                       ("__EVENTS__", str(work / "events.json"))):
                source = source.replace(placeholder, json.dumps(value))
            fixture = r'''
const fs=require('node:fs');let running=false,stopping=false,waits=0;
class File {
 constructor(path){this.path=path;}
 get exists(){return this.path==='cancel';}
 open(){return true;}write(value){fs.writeFileSync(this.path,value);}close(){}
}
const wrapper={outputFiles:[],getLogOutput(){return '';},addEventListener(){}};
const host={isBatchRunning(){return running;},runBatch(){running=true;},
 stopBatch(){stopping=true;}};
const app={buildNumber:'fixture',getEncoderHost(){return host;},
 getFrontend(){return {addFileToBatch(){return wrapper;}};},
 wait(){waits++;if(stopping&&waits>2)running=false;}};
'''
            script = work / "test.js"
            script.write_text(fixture + source + "\nif(waits<3)throw Error('Stop was not awaited');", encoding="utf-8")
            subprocess.run(["node", str(script)], check=True, capture_output=True, timeout=10)
            result = json.loads((work / "result.json").read_text())
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"], "CANCELLED")
            self.assertTrue(result["batchStopped"])

    def test_native_string_completion_and_error_results(self):
        for status in ("Done!", "Failed!", "Stopped!"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                plan = {"executionId": "fixture", "operation": "encode", "source": "source.mp4",
                        "preset": "preset.epr", "output": "output.mp4", "cancelFile": "cancel",
                        "timeoutMs": 1000}
                source = SCRIPT.replace("__SERIALIZER__", SERIALIZER)
                for placeholder, value in (("__PLAN__", plan), ("__RESULT__", str(work / "result.json")),
                                           ("__EVENTS__", str(work / "events.json"))):
                    source = source.replace(placeholder, json.dumps(value))
                fixture = r'''
const fs=require('node:fs');let complete,done=false;
class File {
  constructor(path){this.path=path;}
  get exists(){return this.path==='output.mp4'?done:fs.existsSync(this.path);}
  get length(){return 100;}
  open(){return true;}write(value){fs.writeFileSync(this.path,value);}close(){}
}
const wrapper={outputFiles:['output.mp4'],getLogOutput(){return '';},
 addEventListener(name,callback){if(name==='onEncodeFinished')complete=callback;}};
const host={isBatchRunning(){return false;},runBatch(){},stopBatch(){}};
const app={buildNumber:'fixture',getEncoderHost(){return host;},
 getFrontend(){return {addFileToBatch(){return wrapper;}};},
 wait(){done=true;complete({result:STATUS});}};
'''.replace("STATUS", json.dumps(status))
                script = work / "test.js"
                script.write_text(fixture + source, encoding="utf-8")
                subprocess.run(["node", str(script)], check=True, capture_output=True, timeout=10)
                result = json.loads((work / "result.json").read_text())
                self.assertEqual(result["ok"], status == "Done!")
                self.assertEqual(result["events"][-1]["result"], status)
