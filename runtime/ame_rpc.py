#!/usr/bin/env python3
"""Run a single job-owned AME encode with native callbacks and durable evidence."""
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
from pathlib import Path
import subprocess
import tempfile
import time
import uuid
from fractions import Fraction

import psutil

from ae_rpc import JS_RUNTIME, js_string
from execution_journal import _process_lock
from managed_release import sha256_file
from media_evidence import first_stream, probe_media
from platform_support import find_adobe_tool


# Reuse the ES3 JSON encoder used by the AE dispatcher.
SERIALIZER = JS_RUNTIME.split("  function esc(s)", 1)[1].split("  function writeResult()", 1)[0]
SERIALIZER = "function esc(s)" + SERIALIZER

SCRIPT = r'''
(function(){
var plan=__PLAN__, resultPath=__RESULT__, eventsPath=__EVENTS__;
__SERIALIZER__
function write(path,data){
  var file=new File(path);file.encoding="UTF-8";
  if(!file.open("w"))throw new Error("Cannot open AME evidence file");
  try{file.write(stringify(data));}finally{file.close();}
}
var finished=false,stopRequested=false,wrapper=null,host=app.getEncoderHost(),frontend=app.getFrontend();
var result={ok:false,executionId:plan.executionId,build:app.buildNumber,events:[]};
function record(type,event){
  var row={type:type};
  var fields=["result","sourceFilePath","outputFilePath","status","progress","error"];
  for(var i=0;i<fields.length;i++){
    try{var value=event[fields[i]];if(value!==undefined)row[fields[i]]=value;}catch(ignore){}
  }
  result.events.push(row);write(eventsPath,result);
}
function finish(ok,state,error){
  if(finished)return;finished=true;result.ok=ok;result.state=state;
  if(error)result.error=String(error);
  try{result.outputs=wrapper?wrapper.outputFiles:[];result.log=wrapper?wrapper.getLogOutput():null;}catch(ignore){}
  write(resultPath,result);
  if(plan.closeOnFinish&&typeof app.scheduleTask==="function")app.scheduleTask("app.quit()",500,false);
}
try{
  if(!host||!frontend)throw new Error("AME native scripting surfaces unavailable");
  if(host.isBatchRunning())throw new Error("AME batch is already running");
  if(plan.operation==="inspect"){
    result.batchStatus=host.getBatchEncoderStatus();
    result.dynamicLinkItems=plan.project?frontend.getDLItemsAtRoot(plan.project):[];
    finish(true,"INSPECTED");return;
  }
  if(new File(plan.output).exists)throw new Error("Output already exists");
  if(plan.operation==="dynamic_link"){
    var ids=frontend.getDLItemsAtRoot(plan.source),found=false;
    for(var i=0;i<ids.length;i++)if(String(ids[i])===plan.itemGuid)found=true;
    if(!found)throw new Error("Dynamic Link target GUID is absent");
    wrapper=frontend.addDLToBatch(plan.source,"",plan.preset,plan.itemGuid,plan.output);
  }else wrapper=frontend.addFileToBatch(plan.source,"",plan.preset,plan.output);
  if(!wrapper)throw new Error("AME rejected job submission");
  if(plan.workArea&&wrapper.setWorkArea(3,plan.workArea.start,plan.workArea.end)!==true)
    throw new Error("AME rejected the explicit work area");
  wrapper.addEventListener("onEncodeFinished",function(e){
    record("onEncodeFinished",e);
    var file=new File(plan.output);
    if(stopRequested){result.stopEvent=e.result;return;}
    finish(e.result==="Done!"&&file.exists&&file.length>0,"ENCODE_FINISHED");
  });
  wrapper.addEventListener("onEncodeProgress",function(e){
    if(!result.progressRecorded){result.progressRecorded=true;record("onEncodeProgress",e);}
  });
  record("submitted",{});
  host.runBatch();
  var start=new Date().getTime();
  while(!finished){
    app.wait(100);
    if(!finished&&!stopRequested&&(new File(plan.cancelFile).exists||new Date().getTime()-start>=plan.timeoutMs)){
      stopRequested=true;result.stopRequested=true;
      result.stopReason=new File(plan.cancelFile).exists?"Cancellation requested":"Encode deadline reached";
      host.stopBatch();
      result.stopRequestedAt=new Date().getTime();
    }
    if(!finished&&stopRequested){
      if(!host.isBatchRunning()){
        result.batchStopped=true;finish(false,"CANCELLED",result.stopReason);
      }else if(new Date().getTime()-result.stopRequestedAt>15000){
        finish(false,"UNKNOWN_OUTCOME","AME did not confirm batch stop");
      }
    }
  }
}catch(err){finish(false,"FAILED",err);}
})();
'''


def run(plan: dict, work: Path, timeout: float = 300, executable: str | None = None) -> dict:
    lock = Path(tempfile.gettempdir()) / "aae-media-encoder-execution.lock"
    with _process_lock(lock):
        return _run(plan, work, timeout, executable)


def _run(plan: dict, work: Path, timeout: float, executable: str | None) -> dict:
    """Use an explicitly dedicated AME session, retaining partial outputs on failure."""
    if not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise ValueError("timeout must be within (0, 3600] seconds")
    if plan.get("operation") not in {"inspect", "encode", "dynamic_link"}:
        raise ValueError("Unknown AME operation")
    if plan["operation"] != "inspect" and plan.get("exclusiveSession") is not True:
        raise ValueError("Queue execution requires an explicitly dedicated AME session")
    work = work.resolve(strict=True)
    if not work.is_dir():
        raise ValueError("work must be a directory")
    executable = executable or find_adobe_tool("media_encoder")
    if not executable:
        raise ValueError("Adobe Media Encoder is unavailable")
    for process in psutil.process_iter(["name", "exe"]):
        try:
            running = process.info.get("exe")
            if running and Path(running).resolve() == Path(executable).resolve():
                raise ValueError("AME command-line dispatch requires a fresh session. Close the idle AME session before dispatch")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    checked = {**plan, "executionId": uuid.uuid4().hex, "timeoutMs": int(timeout * 1000),
               "closeOnFinish": plan.get("closeOnFinish", True)}
    if type(checked["closeOnFinish"]) is not bool:
        raise ValueError("closeOnFinish must be boolean")
    for field in ("source", "preset", "project"):
        if field in checked:
            path = Path(checked[field]).resolve(strict=True)
            if not path.is_file():
                raise ValueError(f"{field} must be a regular file")
            checked[field] = str(path)
    if plan["operation"] != "inspect":
        if not all(field in checked for field in ("source", "preset", "output")):
            raise ValueError("Encode requires source, preset and output")
        output = Path(checked["output"]).resolve()
        if not output.is_relative_to(work) or output.exists():
            raise ValueError("Encode output must be new and inside work")
        checked["output"] = str(output)
    if plan["operation"] == "dynamic_link" and not isinstance(plan.get("itemGuid"), str):
        raise ValueError("Dynamic Link requires an explicit itemGuid")
    if plan["operation"] == "encode" and "workArea" not in checked:
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            raise ValueError("FFprobe is required to determine the source range")
        source_probe = probe_media(ffprobe, Path(checked["source"]))
        if not source_probe["ok"]:
            raise ValueError("Cannot inspect the AME source range")
        source_video = first_stream(source_probe["data"], "video")
        stream = source_video or first_stream(source_probe["data"], "audio") or {}
        duration = float(stream.get("duration") or source_probe["data"].get("format", {}).get("duration") or 0)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Source duration is unavailable")
        checked["workArea"] = {"start": 0, "end": duration}
    if "workArea" in plan:
        area = plan["workArea"]
        if not isinstance(area, dict) or set(area) != {"start", "end"} or any(
            type(area[key]) not in (int, float) or not math.isfinite(area[key]) for key in ("start", "end")
        ) or not 0 <= area["start"] < area["end"]:
            raise ValueError("workArea requires finite start and end seconds with 0 <= start < end")
    folder = Path(tempfile.mkdtemp(prefix="ame-", dir=work))
    result, events, script = folder / "result.json", folder / "events.json", folder / "dispatch.jsx"
    checked["cancelFile"] = str(folder / "cancel")
    source = SCRIPT.replace("__SERIALIZER__", SERIALIZER)
    replacements = {"__PLAN__": json.dumps(checked, ensure_ascii=True, allow_nan=False),
                    "__RESULT__": js_string(str(result)), "__EVENTS__": js_string(str(events))}
    source = re.sub("__PLAN__|__RESULT__|__EVENTS__", lambda match: replacements[match[0]], source)
    script.write_text(source, encoding="utf-8")
    (folder / "plan.json").write_text(json.dumps(checked, indent=2), encoding="utf-8")
    process = subprocess.Popen([executable, "--console", "es.processFile", str(script)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout + 30
    while time.monotonic() < deadline:
        if result.is_file():
            try:
                receipt = json.loads(result.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                time.sleep(0.1)
                continue
            if receipt.get("executionId") != checked["executionId"]:
                raise ValueError("AME execution ID mismatch")
            receipt["workspace"] = str(folder)
            if receipt.get("ok") and plan["operation"] != "inspect":
                output = Path(checked["output"])
                receipt["ok"] = output.is_file() and output.stat().st_size > 0
                if receipt["ok"]:
                    receipt["outputSha256"] = sha256_file(output)
                    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
                    if ffmpeg and ffprobe:
                        probe = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-show_format",
                                                "-of", "json", str(output)], capture_output=True, text=True, timeout=60)
                        decoded = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i",
                                                  str(output), "-f", "null", "-"], capture_output=True, timeout=120)
                        receipt["decoded"] = probe.returncode == decoded.returncode == 0
                        if probe.returncode == 0:
                            receipt["media"] = json.loads(probe.stdout)
                        receipt["ok"] = receipt["decoded"]
                        if receipt["ok"] and "workArea" in checked:
                            media = receipt["media"]
                            stream = first_stream(media, "video") or first_stream(media, "audio") or {}
                            rate = Fraction(stream.get("avg_frame_rate") or "0")
                            tolerance = max(0.001, float(1 / rate) / 4) if rate > 0 else 0.05
                            expected_duration = checked["workArea"]["end"] - checked["workArea"]["start"]
                            actual_duration = float(stream.get("duration") or media["format"].get("duration") or 0)
                            receipt["durationMatches"] = abs(actual_duration - expected_duration) <= tolerance
                            receipt["expectedDurationSeconds"] = expected_duration
                            receipt["ok"] = receipt["durationMatches"]
                            if not receipt["ok"]:
                                receipt["error"] = "Rendered duration differs from the requested work area"
                    else:
                        receipt["decoded"] = False
                        receipt["ok"] = False
                        receipt["error"] = "FFmpeg and FFprobe are required to verify the encoded artifact"
            (folder / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
            if checked["closeOnFinish"]:
                try:
                    process.wait(timeout=15)
                    receipt["sessionClosed"] = True
                except subprocess.TimeoutExpired:
                    receipt["sessionClosed"] = False
                (folder / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
            return receipt
        exit_code = process.poll()
        if exit_code not in (None, 0):
            break
        time.sleep(0.1)
    receipt = {"ok": False, "state": "UNKNOWN_OUTCOME", "workspace": str(folder),
               "error": "AME returned no correlated result before exit or deadline"}
    (folder / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args()
    try:
        result = run(json.loads(args.plan.read_text(encoding="utf-8")), args.work, args.timeout)
    except (OSError, ValueError) as exc:
        result = {"ok": False, "state": "NOT_DISPATCHED", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
