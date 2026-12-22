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
from media_evidence import LOCAL_INPUT, first_stream, probe_media, write_json
from platform_support import find_adobe_tool


# Reuse the ES3 JSON encoder used by the AE dispatcher.
SERIALIZER = JS_RUNTIME.split("  function esc(s)", 1)[1].split("  function writeResult()", 1)[0]
SERIALIZER = "function esc(s)" + SERIALIZER
TICKS_PER_SECOND = 254_016_000_000

SCRIPT = r'''
(function(){
var plan=__PLAN__, resultPath=__RESULT__, eventsPath=__EVENTS__;
__SERIALIZER__
function write(path,data){
  var file=new File(path);file.encoding="UTF-8";
  if(!file.open("w"))throw new Error("Cannot open AME evidence file");
  try{file.write(stringify(data));}finally{file.close();}
}
var finished=false,stopRequested=false,batchStarted=false,wrapper=null,host=null,frontend=null;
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
  if(state!=="UNKNOWN_OUTCOME"&&plan.closeOnFinish&&typeof app.scheduleTask==="function")app.scheduleTask("app.quit()",500,false);
}
function readSourceInfo(){
  try{
    var info=host.getSourceInfo(plan.source);
    if(!info)throw new Error("AME returned no source media info");
    result.sourceMediaInfo={};
    var fields=["importer","duration","durationInTicks","audioDuration","frameRate"];
    for(var i=0;i<fields.length;i++){
      try{
        var value=info[fields[i]];
        if(value!==undefined&&value!==null)result.sourceMediaInfo[fields[i]]=String(value);
      }catch(ignore){}
    }
  }catch(err){result.sourceMediaInfoError=String(err);}
}
function applyWorkArea(){
  if(!plan.workArea||plan.entireSource){
    if(plan.entireSource)result.nativeWorkArea={method:"AME default source range",type:"implicit_entire",accepted:true};
    return;
  }
  var area=plan.workArea;
  var type=plan.entireSource?0:3; // Entire or Custom
  var useTicks=typeof wrapper.setWorkAreaInTicks==="function";
  var method=useTicks?"setWorkAreaInTicks":"setWorkArea";
  var start=useTicks?plan.workAreaTicks.start:area.start;
  var end=useTicks?plan.workAreaTicks.end:area.end;
  result.nativeWorkArea={method:method,type:type,start:start,end:end};
  var accepted=useTicks?wrapper.setWorkAreaInTicks(type,start,end):wrapper.setWorkArea(type,start,end);
  result.nativeWorkArea.accepted=accepted===true;
  if(!result.nativeWorkArea.accepted)throw new Error("AME rejected the work area");
}
try{
  host=app.getEncoderHost();frontend=app.getFrontend();
  if(!host||!frontend)throw new Error("AME native scripting surfaces unavailable");
  var hasBatchStatus=typeof host.getBatchEncoderStatus==="function";
  if(plan.operation==="inspect"){
    result.batchStatus=hasBatchStatus?host.getBatchEncoderStatus():null;
    result.dynamicLinkItems=plan.project?frontend.getDLItemsAtRoot(plan.project):[];
    finish(true,"INSPECTED");return;
  }
  if(host.isBatchRunning()||(hasBatchStatus&&host.getBatchEncoderStatus()!=="stopped")){
    finish(false,"UNKNOWN_OUTCOME","AME batch is not stopped");return;
  }
  if(new File(plan.cancelFile).exists){finish(false,"CANCELLED","Cancellation requested before submission");return;}
  if(new File(plan.output).exists)throw new Error("Output already exists");
  if(plan.operation==="dynamic_link"){
    var ids=frontend.getDLItemsAtRoot(plan.source),found=false;
    for(var i=0;i<ids.length;i++)if(String(ids[i])===plan.itemGuid)found=true;
    if(!found)throw new Error("Dynamic Link target GUID is absent");
    wrapper=frontend.addDLToBatch(plan.source,"",plan.preset,plan.itemGuid,plan.output);
  }else{
    if(typeof host.getSourceInfo==="function")readSourceInfo();
    wrapper=frontend.addFileToBatch(plan.source,"",plan.preset,plan.output);
  }
  if(!wrapper)throw new Error("AME rejected job submission");
  applyWorkArea();
  wrapper.addEventListener("onEncodeFinished",function(e){
    record("onEncodeFinished",e);
    var file=new File(plan.output);
    if(stopRequested){result.stopEvent=e.result;return;}
    var ok=e.result==="Done!"&&file.exists&&file.length>0;
    finish(ok,"ENCODE_FINISHED",ok?null:"AME did not report a completed encode with a nonempty output");
  });
  wrapper.addEventListener("onEncodeProgress",function(e){
    if(!result.progressRecorded){result.progressRecorded=true;record("onEncodeProgress",e);}
  });
  record("submitted",{});
  if(new File(plan.cancelFile).exists){finish(false,"CANCELLED","Cancellation requested before batch start");return;}
  var start=new Date().getTime();
  batchStarted=true;host.runBatch();
  while(!finished){
    app.wait(100);
    if(!finished&&!stopRequested&&(new File(plan.cancelFile).exists||new Date().getTime()-start>=plan.timeoutMs)){
      stopRequested=true;result.stopRequested=true;
      result.stopReason=new File(plan.cancelFile).exists?"Cancellation requested":"Encode deadline reached";
      host.stopBatch();
      result.stopRequestedAt=new Date().getTime();
    }
    if(!finished&&stopRequested){
      if(!host.isBatchRunning()&&(!hasBatchStatus||host.getBatchEncoderStatus()==="stopped")){
        result.batchStopped=true;finish(false,"CANCELLED",result.stopReason);
      }else if(new Date().getTime()-result.stopRequestedAt>15000){
        finish(false,"UNKNOWN_OUTCOME","AME did not confirm batch stop");
      }
    }
  }
}catch(err){finish(false,batchStarted?"UNKNOWN_OUTCOME":"FAILED",err);}
})();
'''


def _fraction(value) -> Fraction:
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return Fraction(0)


def _media_duration(media: dict, stream: dict) -> Fraction:
    stream_duration = _fraction(stream.get("duration_ts")) * _fraction(stream.get("time_base"))
    for duration in (stream_duration, _fraction(stream.get("duration")),
                     _fraction(media.get("format", {}).get("duration"))):
        if duration > 0:
            return duration
    return Fraction(0)


def _work_area_ticks(start: Fraction, end: Fraction) -> dict:
    first, last = (round(value * TICKS_PER_SECOND) for value in (start, end))
    if not 0 <= first < last < 2**63:
        raise ValueError("workArea must span at least one Adobe tick and fit the native time range")
    return {"start": str(first), "end": str(last)}


def _verify_output(receipt: dict, output: Path, plan: dict) -> None:
    receipt["ok"] = False
    receipt["decoded"] = False
    if not output.is_file() or output.stat().st_size <= 0:
        receipt["error"] = "AME output is missing or empty"
        return
    receipt["outputSha256"] = sha256_file(output)
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        receipt["error"] = "FFmpeg and FFprobe are required to verify the encoded artifact"
        return
    probe = probe_media(ffprobe, output)
    if not probe["ok"]:
        receipt["error"] = f"Unable to inspect AME output: {probe['error']}"
        return
    media = receipt["media"] = probe["data"]
    video, audio = first_stream(media, "video"), first_stream(media, "audio")
    command = [ffmpeg, "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(output)]
    for stream in (video, audio):
        if stream is not None:
            command.extend(("-map", f"0:{stream['index']}"))
    if video:
        command.extend(("-fps_mode", "passthrough"))
    decoded = subprocess.run([*command, "-progress", "pipe:1", "-f", "null", "-"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    receipt["decoded"] = decoded.returncode == 0
    if not receipt["decoded"]:
        receipt["error"] = f"AME output failed to decode: {decoded.stderr.strip()[-4000:]}"
        return
    if video and (frames := re.findall(r"^frame=\s*(\d+)$", decoded.stdout, re.MULTILINE)):
        receipt["decodedVideoFrames"] = int(frames[-1])
    if video and (source_video := plan.get("sourceVideoTiming")):
        source_rate = _fraction(source_video["frameRate"])
        if _fraction(video.get("r_frame_rate")) == source_rate:
            receipt["expectedVideoFrames"] = source_video["frames"]
            receipt["frameCountMatches"] = receipt.get("decodedVideoFrames") == source_video["frames"]
    if "workArea" in plan:
        area = plan["workAreaTicks"]
        expected = Fraction(int(area["end"]) - int(area["start"]), TICKS_PER_SECOND)
        actual = _media_duration(media, video or audio)
        rate = _fraction((video or {}).get("avg_frame_rate"))
        tolerance = max(Fraction(1, 1000), 1 / (4 * rate)) if rate > 0 else Fraction(1, 20)
        receipt["expectedDurationSeconds"] = float(expected)
        receipt["actualDurationSeconds"] = float(actual)
        receipt["durationMatches"] = actual > 0 and abs(actual - expected) <= tolerance
        if not receipt["durationMatches"]:
            receipt["error"] = "Rendered duration differs from the requested work area"
            return
    if receipt.get("frameCountMatches") is False:
        receipt["error"] = "Rendered frame count differs from the same-rate full source"
        return
    receipt["ok"] = True


def run(plan: dict, work: Path, timeout: float = 300, executable: str | None = None) -> dict:
    lock = Path(tempfile.gettempdir()) / "aae-media-encoder-execution.lock"
    try:
        with _process_lock(lock):
            return _run(plan, work, timeout, executable)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc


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
    executable_path = Path(executable).resolve()
    ame_names = {"adobe media encoder", "adobe media encoder.exe", executable_path.name.casefold()}
    for process in psutil.process_iter(["name", "exe"]):
        try:
            running = process.info.get("exe")
            name = process.info.get("name") or ""
            if name.casefold() in ame_names or (running and Path(running).resolve() == executable_path):
                raise ValueError("AME command-line dispatch requires a fresh session; an AME process is already open")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    checked = {**plan, "executionId": uuid.uuid4().hex, "timeoutMs": int(timeout * 1000),
               "closeOnFinish": plan.get("closeOnFinish", True)}
    for field in ("entireSource", "workAreaTicks", "sourceVideoTiming"):
        checked.pop(field, None)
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
    if "workArea" in plan:
        area = plan["workArea"]
        if not isinstance(area, dict) or set(area) != {"start", "end"} or any(
            type(area[key]) not in (int, float) for key in ("start", "end")
        ) or not 0 <= area["start"] < area["end"] <= (2**63 - 1) / TICKS_PER_SECOND:
            raise ValueError("workArea requires finite start and end seconds with 0 <= start < end")
        checked["workAreaTicks"] = _work_area_ticks(_fraction(area["start"]), _fraction(area["end"]))
    elif plan["operation"] == "encode":
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            raise ValueError("FFprobe is required to determine the source range")
        source_probe = probe_media(ffprobe, Path(checked["source"]))
        if not source_probe["ok"]:
            raise ValueError("Cannot inspect the AME source range")
        source_video = first_stream(source_probe["data"], "video")
        stream = source_video or first_stream(source_probe["data"], "audio")
        duration = _media_duration(source_probe["data"], stream)
        if duration <= 0:
            raise ValueError("Source duration is unavailable")
        checked["workArea"] = {"start": 0, "end": float(duration)}
        checked["workAreaTicks"] = _work_area_ticks(Fraction(0), duration)
        checked["entireSource"] = True
        if source_video:
            rate = _fraction(source_video.get("avg_frame_rate"))
            frames = _fraction(source_video.get("nb_frames"))
            if rate > 0 and rate == _fraction(source_video.get("r_frame_rate")) and frames == duration * rate:
                checked["sourceVideoTiming"] = {"frameRate": str(rate), "frames": int(frames)}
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
                try:
                    _verify_output(receipt, Path(checked["output"]), checked)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    receipt["ok"] = False
                    receipt["error"] = f"Unable to verify AME output: {exc}"
            if checked["closeOnFinish"] and receipt.get("state") != "UNKNOWN_OUTCOME":
                try:
                    process.wait(timeout=15)
                    receipt["sessionClosed"] = True
                except subprocess.TimeoutExpired:
                    receipt["sessionClosed"] = False
            write_json(folder / "receipt.json", receipt)
            return receipt
        exit_code = process.poll()
        if exit_code not in (None, 0):
            break
        time.sleep(0.1)
    receipt = {"ok": False, "state": "UNKNOWN_OUTCOME", "workspace": str(folder),
               "executionId": checked["executionId"],
               "error": "AME returned no correlated result before exit or deadline"}
    try:
        (folder / "cancel").touch()
    except OSError as exc:
        receipt["cancelRequestError"] = str(exc)
    write_json(folder / "receipt.json", receipt)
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
