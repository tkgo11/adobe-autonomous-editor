#!/usr/bin/env python3
"""Compile explicit After Effects actions to ExtendScript and optionally dispatch them.

This is intentionally an action DSL, not an arbitrary-eval endpoint. For an operation
not expressible here, the parent skill may generate a reviewed one-off JSX or use the
UI fallback, then verify the rendered result.
"""
from __future__ import annotations
import argparse, json, math, os, platform, re, subprocess, tempfile, time, uuid
from pathlib import Path, PurePosixPath

JS_RUNTIME = r'''
(function () {
  var PAYLOAD = __PAYLOAD__;
  var RESULT_FILE = __RESULT_FILE__;
  var EXECUTION_ID = "__EXECUTION_ID__";
  var result = {ok:true, executionId:EXECUTION_ID, actions:[], error:null};
  var ownedQueue = {};
  var invocationProject = null, invocationSavedPath = null;

  function esc(s){return String(s).replace(/\\/g,"\\\\").replace(/\"/g,'\\"').replace(/[\x00-\x1f]/g,function(c){var n=c.charCodeAt(0);return n===10?"\\n":n===13?"\\r":n===9?"\\t":"\\u"+("0000"+n.toString(16)).slice(-4);}).replace(/\u2028/g,"\\u2028").replace(/\u2029/g,"\\u2029");}
  function stringify(x){
    if(x===null) return "null";
    var t=typeof x;
    if(t==="string") return '"'+esc(x)+'"';
    if(t==="number") return isFinite(x)?String(x):"null";
    if(t==="boolean") return String(x);
    if(t==="undefined") return "null";
    if(x instanceof Array){var a=[];for(var i=0;i<x.length;i++)a.push(stringify(x[i]));return "["+a.join(",")+"]";}
    var p=[];for(var k in x){if(x.hasOwnProperty(k))p.push('"'+esc(k)+'":'+stringify(x[k]));}return "{"+p.join(",")+"}";
  }
  function writeResult(){
    var target=new File(RESULT_FILE), staging=new File(RESULT_FILE+".part-"+EXECUTION_ID);
    if(target.exists||staging.exists)throw new Error("Result path already exists");
    staging.encoding="UTF-8";
    if(!staging.open("w"))throw new Error("Could not open result staging file");
    var written;
    try{written=staging.write(stringify(result));}finally{if(!staging.close())throw new Error("Could not close result staging file");}
    if(!written||target.exists||!staging.rename(target.name))throw new Error("Could not publish result file");
  }
  function projectIdentity(){
    var p=app.project;
    if(!p)return null;
    return {path:p.file?p.file.fsName:null, revision:p.revision, itemCount:p.numItems, dirty:typeof p.dirty==="boolean"?p.dirty:null};
  }
  function projectColor(){
    var p=app.project;
    return {workingSpace:p.workingSpace,bitsPerChannel:p.bitsPerChannel,
      linearizeWorkingSpace:p.linearizeWorkingSpace,linearBlending:p.linearBlending};
  }
  function setProjectColor(a){
    var p=app.project, space=a.workingSpace;
    if(space!==undefined){
      var profiles=p.listColorProfiles(), profileFound=space==="";
      for(var i=0;i<profiles.length;i++)if(profiles[i]===space)profileFound=true;
      if(!profileFound)throw new Error("Color profile is unavailable: "+space);
    }
    if(a.bitsPerChannel!==undefined&&a.bitsPerChannel!==p.bitsPerChannel)p.bitsPerChannel=a.bitsPerChannel;
    if(space!==undefined&&!(p.workingSpace===space||(space===""&&p.workingSpace==="None")))p.workingSpace=space;
    var fields=["linearizeWorkingSpace","linearBlending"];
    for(var j=0;j<fields.length;j++){
      var field=fields[j];
      if(a[field]!==undefined&&a[field]!==p[field])p[field]=a[field];
    }
    var actual=projectColor();
    if(space!==undefined&&actual.workingSpace!==space&&!(space===""&&actual.workingSpace==="None"))
      throw new Error("Working color space readback mismatch");
    fields.push("bitsPerChannel");
    for(var k=0;k<fields.length;k++){
      var checked=fields[k];
      if(a[checked]!==undefined&&actual[checked]!==a[checked])throw new Error(checked+" readback mismatch");
    }
    return actual;
  }
  function pathKey(path){
    var key=String(path);
    return typeof $!=="undefined"&&/^Windows/i.test($.os)?key.replace(/\\/g,"/").toLowerCase():key;
  }
  function checkActiveProject(path){
    var current=projectIdentity();
    if(!current||!current.path||pathKey(current.path)!==pathKey(new File(path).fsName))throw new Error("Active AE project identity mismatch");
    return current;
  }
  function requireReplaceableProject(){
    var p=app.project;
    // Project.dirty is undocumented and unavailable in some host versions. An unknown value cannot authorize a switch.
    if(p&&(p.file||p.numItems!==0||p.dirty!==false||Number(p.renderQueue&&p.renderQueue.numItems||0)!==0)){
      throw new Error("Project switch requires an empty, clean, untitled After Effects project");
    }
  }
  function authorizedProject(){
    var p=app.project;
    if(!p)return false;
    if(!p.file)return p===invocationProject;
    var file=p.file;
    if(file.alias){file=file.resolve();if(!file)return false;}
    var active=pathKey(file.fsName);
    if(PAYLOAD.jobRoot){
      var root=pathKey(new File(PAYLOAD.jobRoot).fsName).replace(/\/$/,"");
      return active.indexOf(root+"/")===0;
    }
    return (invocationSavedPath!==null&&active===invocationSavedPath)||
      (PAYLOAD.expectedProjectPath&&active===pathKey(new File(PAYLOAD.expectedProjectPath).fsName));
  }
  function requireProjectScope(op){
    if(op==="projectInfo"||op==="listEffects"||op==="listFonts"||op==="newProject"||op==="openProject")return;
    if(!PAYLOAD.jobRoot&&(op==="inspectComp"||op==="inspectProperty"||op==="inspectPropertyTree"))return;
    if(!authorizedProject())throw new Error("Active project is outside the authorized AE job or project identity");
  }
  function closeProject(){
    var current=app.project;
    if(!current||!current.file||current.dirty!==false)throw new Error("Project close requires a saved, clean checkpoint");
    if(!current.close(CloseOptions.PROMPT_TO_SAVE_CHANGES))throw new Error("Project close was not confirmed");
    if(app.project&&(app.project.file||app.project.numItems!==0))throw new Error("Project close postcondition failed");
    invocationProject=null;invocationSavedPath=null;ownedQueue={};
    return projectIdentity();
  }
  function projectItem(spec, onlyComp){
    var wantedName, wantedId;
    if(typeof spec==="string")wantedName=spec;
    else if(typeof spec==="number")wantedId=spec;
    else if(spec){wantedName=spec.name;wantedId=spec.id;}
    if(wantedId===undefined&&!wantedName)throw new Error("Project item identity required");
    var found=null;
    for(var i=1;i<=app.project.numItems;i++){
      var x=app.project.item(i);
      if(onlyComp&&!(x instanceof CompItem))continue;
      if(wantedId!==undefined&&x.id!==wantedId)continue;
      if(wantedName!==undefined&&x.name!==wantedName)continue;
      if(found)throw new Error("Ambiguous "+(onlyComp?"composition":"project item")+": "+wantedName);
      found=x;
    }
    if(!found)throw new Error((onlyComp?"Composition":"Project item")+" not found: "+(wantedName||wantedId));
    return found;
  }
  function comp(spec){return projectItem(spec,true);}
  function item(spec){return projectItem(spec,false);}
  function inspectComp(c){
    var layers=[];
    for(var i=1;i<=c.numLayers;i++){
      var l=c.layer(i), effects=l.property?l.property("ADBE Effect Parade"):null, names=[];
      if(effects)for(var j=1;j<=effects.numProperties;j++){
        var effect=effects.property(j);
        names.push({name:effect.name,matchName:effect.matchName,enabled:effect.enabled});
      }
      var src=l.source;
      var audioGain=null;
      if(typeof l.audioEnabled==="boolean"&&l.property){
        try{
          var nativeAudioGain=l.property("ADBE Audio Group").property("ADBE Audio Levels").value;
          audioGain=[nativeAudioGain[1],nativeAudioGain[0]];
        }catch(ignore){}
      }
      layers.push({id:l.id,index:i,name:l.name,inPoint:l.inPoint,outPoint:l.outPoint,startTime:l.startTime,
        enabled:l.enabled,videoEnabled:l.enabled,
        audioEnabled:typeof l.audioEnabled==="boolean"?l.audioEnabled:null,audioGainDb:audioGain,
        threeDLayer:typeof l.threeDLayer==="boolean"?l.threeDLayer:null,trackMatte:inspectTrackMatte(l),
        parentId:l.parent?l.parent.id:null,effects:names,
        sourceId:src?src.id:null,sourcePath:src&&src.file?src.file.fsName:null});
    }
    return {id:c.id,name:c.name,width:c.width,height:c.height,pixelAspect:c.pixelAspect,duration:c.duration,
      frameDuration:c.frameDuration,renderer:c.renderer,renderers:c.renderers,
      activeCameraId:c.activeCamera?c.activeCamera.id:null,layers:layers};
  }
  function layer(c,spec){
    var index=spec.index===undefined?null:Number(spec.index), found=null;
    if(spec.layerId===undefined&&index===null&&!spec.name)throw new Error("Layer identity required");
    if(index!==null&&(!isFinite(index)||Math.floor(index)!==index||index<1||index>c.numLayers))throw new Error("Layer index out of range");
    for(var i=index||1;i<=(index||c.numLayers);i++){
      var candidate=c.layer(i);
      if(spec.layerId!==undefined&&candidate.id!==spec.layerId)continue;
      if(spec.name!==undefined&&candidate.name!==spec.name)continue;
      if(found)throw new Error("Ambiguous layer: "+spec.name);
      found=candidate;
    }
    if(!found)throw new Error("Layer not found");
    return found;
  }
  function propertyNamed(property,name){
    if(typeof name!=="string")return false;
    var key=name.toLowerCase();
    return (typeof property.name==="string"&&property.name.toLowerCase()===key)||
      (typeof property.matchName==="string"&&property.matchName.toLowerCase()===key);
  }
  function propertySelection(parent,selector,label,expectedName){
    if(!parent||!parent.property)throw new Error(label+" has no matching property group");
    var found=null;
    if(typeof selector==="number"){
      if(!isFinite(selector)||Math.floor(selector)!==selector||selector<1)throw new Error(label+" index out of range");
      found=parent.property(selector);
      if(found&&expectedName!==undefined&&!propertyNamed(found,expectedName)){
        throw new Error(label+" index no longer matches the expected name");
      }
    }else if(typeof selector==="string"&&selector){
      for(var i=1;i<=parent.numProperties;i++){
        var child=parent.property(i);
        if(!child||(!propertyNamed(child,selector)))continue;
        if(found)throw new Error("Ambiguous "+label+": "+selector);
        found=child;
      }
      // AE exposes native named groups such as Layer Transform outside the index enumeration.
      if(!found)found=parent.property(selector);
    }
    if(!found)throw new Error(label+" not found: "+selector);
    return found;
  }
  function prop(root,path){
    var p=root;
    for(var i=0;i<path.length;i++)p=propertySelection(p,path[i],"property "+path.slice(0,i+1).join(" / "));
    return p;
  }
  function arr(v){return v instanceof Array?v:[v];}
  function shapeFrom(a){
    var sh=new Shape(); sh.vertices=a.vertices||[]; sh.inTangents=a.inTangents||[]; sh.outTangents=a.outTangents||[]; sh.closed=a.closed!==false; return sh;
  }
  function targetMask(l,a){
    var masks=l.property("ADBE Mask Parade");
    return propertySelection(masks,a.maskIndex===undefined?a.maskName:Number(a.maskIndex),"mask",a.maskName);
  }
  function interpolation(name){
    var n=String(name===undefined?"LINEAR":name).toUpperCase();
    if(n==="HOLD")return KeyframeInterpolationType.HOLD;
    if(n==="BEZIER")return KeyframeInterpolationType.BEZIER;
    if(n==="LINEAR")return KeyframeInterpolationType.LINEAR;
    throw new Error("Invalid keyframe interpolation: "+name);
  }
  function easeArray(v){
    var src=v instanceof Array?v:[v]; var out=[]; for(var i=0;i<src.length;i++){var x=src[i];out.push(new KeyframeEase(Number(x.speed||0),Number(x.influence||33.333)));}return out;
  }
  function textJustification(name){
    if(name===undefined)return null; var n=String(name).toUpperCase();
    if(ParagraphJustification[n]!==undefined)return ParagraphJustification[n];
    if(ParagraphJustification[n+"_JUSTIFY"]!==undefined)return ParagraphJustification[n+"_JUSTIFY"];
    throw new Error("Invalid text justification: "+name);
  }
  function maskMode(name){
    if(name===undefined)return null; var n=String(name).toUpperCase();
    if(MaskMode[n]!==undefined)return MaskMode[n];
    throw new Error("Invalid mask mode: "+name);
  }
  function trackMatteType(name){
    var n=String(name).toUpperCase();
    return /^(ALPHA|ALPHA_INVERTED|LUMA|LUMA_INVERTED)$/.test(n)&&typeof TrackMatteType!=="undefined"&&
      TrackMatteType[n]!==undefined?TrackMatteType[n]:null;
  }
  function inspectTrackMatte(l){
    if(typeof l.hasTrackMatte!=="boolean"||typeof l.trackMatteLayer==="undefined")return null;
    if(!l.hasTrackMatte)return {present:false,layerId:null,type:null};
    var types=["ALPHA","ALPHA_INVERTED","LUMA","LUMA_INVERTED"], type=null;
    for(var i=0;i<types.length;i++)if(l.trackMatteType===trackMatteType(types[i]))type=types[i];
    return {present:true,layerId:l.trackMatteLayer?l.trackMatteLayer.id:null,type:type};
  }
  function setTextDoc(l,a){
    var tp=l.property("ADBE Text Properties").property("ADBE Text Document"); var td=tp.value;
    if(a.text!==undefined)td.text=String(a.text); if(a.font!==undefined)td.font=String(a.font); if(a.fontSize!==undefined)td.fontSize=Number(a.fontSize);
    if(a.fillColor!==undefined)td.fillColor=a.fillColor; if(a.strokeColor!==undefined)td.strokeColor=a.strokeColor;
    if(a.applyFill!==undefined)td.applyFill=!!a.applyFill; if(a.applyStroke!==undefined)td.applyStroke=!!a.applyStroke;
    if(a.strokeWidth!==undefined)td.strokeWidth=Number(a.strokeWidth); if(a.tracking!==undefined)td.tracking=Number(a.tracking);
    if(a.leading!==undefined){td.autoLeading=false;td.leading=Number(a.leading);} if(a.autoLeading!==undefined)td.autoLeading=!!a.autoLeading;
    if(a.fauxBold!==undefined)td.fauxBold=!!a.fauxBold; if(a.fauxItalic!==undefined)td.fauxItalic=!!a.fauxItalic;
    if(a.baselineShift!==undefined)td.baselineShift=Number(a.baselineShift); if(a.horizontalScale!==undefined)td.horizontalScale=Number(a.horizontalScale); if(a.verticalScale!==undefined)td.verticalScale=Number(a.verticalScale);
    var j=textJustification(a.justification); if(j!==null)td.justification=j;
    tp.setValue(td);
  }
  function nativeValue(p,v){
    var kind=p.propertyValueType;
    if(kind===PropertyValueType.SHAPE){
      if(!v||!(v.vertices instanceof Array))throw new Error("Shape value requires vertices");
      return shapeFrom(v);
    }
    if(kind===PropertyValueType.TEXT_DOCUMENT){
      if(typeof v==="string")return new TextDocument(v);
      if(!v||typeof v.text!=="string")throw new Error("TextDocument value requires text");
      var doc=new TextDocument(v.text), fields=["font","fontSize","fillColor","strokeColor","applyFill","applyStroke","strokeWidth","tracking"];
      for(var i=0;i<fields.length;i++)if(v[fields[i]]!==undefined)doc[fields[i]]=v[fields[i]];
      var j=textJustification(v.justification);
      if(j!==null)doc.justification=j;
      return doc;
    }
    if(kind===PropertyValueType.MARKER){
      if(!v||typeof v.comment!=="string")throw new Error("MarkerValue requires a comment string");
      var marker=new MarkerValue(v.comment), fields=["chapter","url","frameTarget","cuePointName","duration","eventCuePoint"];
      for(var i=0;i<fields.length;i++)if(v[fields[i]]!==undefined)marker[fields[i]]=v[fields[i]];
      return marker;
    }
    if(kind===PropertyValueType.CUSTOM_VALUE||kind===PropertyValueType.NO_VALUE)throw new Error("Unsupported native property value type");
    return v;
  }
  function equalValue(a,b){
    // Native coordinates may be rounded to single precision even though JSX uses doubles.
    if(typeof a==="number"&&typeof b==="number")return Math.abs(a-b)<=Math.max(0.00001,Math.abs(b)*0.000000059604644775390625);
    if(a instanceof Array&&b instanceof Array){
      if(a.length!==b.length)return false;
      for(var i=0;i<a.length;i++)if(!equalValue(a[i],b[i]))return false;
      return true;
    }
    return a===b;
  }
  function checkNativeValue(p,actual,expected,input){
    var fields, kind=p.propertyValueType;
    if(kind===PropertyValueType.SHAPE)fields=["vertices","inTangents","outTangents","closed"];
    else if(kind===PropertyValueType.TEXT_DOCUMENT)fields=["text","font","fontSize","fillColor","strokeColor","applyFill","applyStroke","strokeWidth","tracking","justification"];
    else if(kind===PropertyValueType.MARKER)fields=["comment","chapter","url","frameTarget","cuePointName","duration","eventCuePoint"];
    else return equalValue(actual,expected);
    if(!actual)return false;
    for(var i=0;i<fields.length;i++){
      var field=fields[i];
      if((field==="text"||field==="comment"||field==="vertices"||typeof input==="object"&&input[field]!==undefined)&&!equalValue(actual[field],expected[field]))return false;
    }
    return true;
  }
  function serializeValue(kind,value){
    if(kind===PropertyValueType.SHAPE)return {vertices:value.vertices,inTangents:value.inTangents,outTangents:value.outTangents,closed:value.closed};
    if(kind===PropertyValueType.TEXT_DOCUMENT)return {text:value.text,font:value.font,fontSize:value.fontSize};
    if(kind===PropertyValueType.MARKER)return {comment:value.comment,chapter:value.chapter,url:value.url,frameTarget:value.frameTarget,cuePointName:value.cuePointName,duration:value.duration,eventCuePoint:value.eventCuePoint};
    return value;
  }
  function inspectProperty(p){
    var kind=p.propertyValueType;
    if(kind===undefined||kind===PropertyValueType.NO_VALUE||kind===PropertyValueType.CUSTOM_VALUE)throw new Error("Property snapshot does not support this value type");
    var keys=[];
    for(var i=1;i<=p.numKeys;i++)keys.push({index:i,time:p.keyTime(i),value:serializeValue(kind,p.keyValue(i))});
    return {name:p.name,matchName:p.matchName,valueType:String(kind),value:serializeValue(kind,p.value),keys:keys,
      expression:p.canSetExpression?{source:p.expression,enabled:p.expressionEnabled,error:p.expressionError}:null};
  }
  function writeValue(p,input,time){
    var value=nativeValue(p,input), actual;
    if(time!==undefined){
      var seconds=Number(time);
      if(!isFinite(seconds))throw new Error("Invalid property time");
      p.setValueAtTime(seconds,value);
      actual=p.keyValue(keyIndex(p,{time:seconds}));
    }else{
      p.setValue(value);
      actual=p.valueAtTime?p.valueAtTime(0,true):p.value;
    }
    if(!checkNativeValue(p,actual,value,input))throw new Error("Property value did not match readback");
  }
  function inspectPropertyTree(root,a){
    var rows=[], offset=a.offset||0, limit=a.limit||100, total=root.numProperties||0;
    var basePath=a.path||[];
    for(var i=offset+1;i<=total&&rows.length<limit;i++){
      var p=root.property(i), row={index:i,name:p.name,matchName:p.matchName,
        path:basePath.concat([i]),numProperties:p.numProperties||0};
      if(!row.numProperties){
        try{row.snapshot=inspectProperty(p);}catch(err){row.valueUnavailable=String(err);}
        row.canVaryOverTime=p.canVaryOverTime===true;
        row.canSetExpression=p.canSetExpression===true;
        row.hasMin=p.hasMin===true;row.hasMax=p.hasMax===true;
        if(row.hasMin)row.minValue=p.minValue;
        if(row.hasMax)row.maxValue=p.maxValue;
      }
      rows.push(row);
    }
    return {total:total,offset:offset,limit:limit,items:rows};
  }
  function keyIndex(p,spec){
    var key=spec.keyIndex!==undefined?Number(spec.keyIndex):p.nearestKeyIndex(Number(spec.time));
    if(!isFinite(key)||Math.floor(key)!==key||key<1||key>p.numKeys)throw new Error("Keyframe index out of range");
    if(spec.keyIndex===undefined&&!equalValue(p.keyTime(key),Number(spec.time)))throw new Error("No keyframe at the requested time");
    return key;
  }
  function setExpression(p,a){
    if(!p.canSetExpression||typeof a.expression!=="string")throw new Error("Property does not accept an expression string");
    var previous=p.expression, wasEnabled=p.expressionEnabled, desired=a.enabled!==false&&a.expression!=="";
    try{
      p.expression=a.expression;
      if(p.expressionError)throw new Error(p.expressionError);
      p.expressionEnabled=desired;
      if(p.expressionError||p.expression!==a.expression||p.expressionEnabled!==desired)throw new Error(p.expressionError||"Expression readback mismatch");
    }catch(err){
      try{
        p.expression=previous;
        p.expressionEnabled=wasEnabled;
        if(p.expression!==previous||p.expressionEnabled!==wasEnabled)throw new Error("Expression restoration readback mismatch");
      }catch(restoreError){throw new Error(String(err)+"; expression restoration failed: "+String(restoreError));}
      throw err;
    }
  }
  function setTransform(l,a){
    var tr=l.property("ADBE Transform Group");
    if(a.anchorPoint!==undefined)tr.property("ADBE Anchor Point").setValue(a.anchorPoint);
    if(a.position!==undefined)tr.property("ADBE Position").setValue(a.position);
    if(a.scale!==undefined)tr.property("ADBE Scale").setValue(a.scale);
    if(a.rotation!==undefined){var r=tr.property("ADBE Rotate Z")||tr.property("ADBE Rotation");if(!r)throw new Error("Rotation property not found");r.setValue(a.rotation);}
    if(a.opacity!==undefined)tr.property("ADBE Opacity").setValue(a.opacity);
  }
  function setTimeRemapFrames(c,l,a){
    var frames=a.sourceFrames,inPoint=a.inPoint,outPoint=a.outPoint;
    if(!(frames instanceof Array)||frames.length<2||frames.length>600)
      throw new Error("Time Remap requires between 2 and 600 source frames");
    if(!l.canSetTimeRemapEnabled||l.timeRemapEnabled||!l.source||!l.hasVideo||
       l.startTime!==0||l.stretch!==100)
      throw new Error("Time Remap requires a new unstretched video layer with startTime zero");
    if(typeof inPoint!=="number"||typeof outPoint!=="number"||!isFinite(inPoint)||!isFinite(outPoint)||
       inPoint<0||outPoint<=inPoint)
      throw new Error("Time Remap requires explicit increasing target inPoint and outPoint");
    var step=c.frameDuration, sourceStep=l.source.frameDuration;
    var tolerance=step/10000, first=Math.round(inPoint/step);
    if(!isFinite(sourceStep)||Math.abs(sourceStep-step)>tolerance||
       Math.abs(first*step-inPoint)>tolerance||Math.abs((first+frames.length)*step-outPoint)>tolerance||
       outPoint>c.duration+tolerance)
      throw new Error("Time Remap target must match the source cadence and layer frame range");
    var times=[], values=[];
    for(var i=0;i<frames.length;i++){
      var value=frames[i], jump=i?value-frames[i-1]:0;
      if(typeof value!=="number"||!isFinite(value)||value!==Math.floor(value)||value<0||
         value*sourceStep>=l.source.duration-tolerance||jump<0||jump>3)
        throw new Error("Time Remap source frame is outside the forward source range");
      times.push((first+i)*step);
      values.push(value*sourceStep);
    }
    l.timeRemapEnabled=true;
    l.outPoint=outPoint;
    l.inPoint=inPoint;
    var property=l.property("ADBE Time Remapping");
    if(!property||!l.timeRemapEnabled)throw new Error("Native Time Remap unavailable");
    property.setValuesAtTimes(times,values);
    for(var k=property.numKeys;k>0;k--){
      var keyTime=property.keyTime(k), offset=Math.round(keyTime/step)-first;
      if(offset<0||offset>=times.length||Math.abs(keyTime-times[offset])>tolerance)property.removeKey(k);
    }
    if(property.numKeys!==frames.length||Math.abs(l.inPoint-inPoint)>tolerance||
       Math.abs(l.outPoint-outPoint)>tolerance)
      throw new Error("Native Time Remap changed the layer span or key count");
    var linear=KeyframeInterpolationType.LINEAR;
    for(var n=1;n<=property.numKeys;n++){
      property.setInterpolationTypeAtKey(n,linear,linear);
      if(Math.abs(property.keyTime(n)-times[n-1])>tolerance||
         Math.abs(property.keyValue(n)-values[n-1])>tolerance||
         property.keyInInterpolationType(n)!==linear||property.keyOutInterpolationType(n)!==linear)
        throw new Error("Native Time Remap key differs from the frame map");
    }
    return inspectProperty(property);
  }
  function selectQueueItem(index){
    var queue=app.project.renderQueue, n=Number(index===undefined?1:index);
    if(!isFinite(n)||Math.floor(n)!==n||n<1||n>queue.numItems)throw new Error("Render queue index out of range");
    var entry=queue.item(n), identity=ownedQueue[n];
    if(!identity||identity.compId!==entry.comp.id)throw new Error("Queued item is outside this execution");
    return entry;
  }
  function setRenderOutput(rq,moduleNumber,path){
    var target=new File(path), om=rq.outputModule(moduleNumber);
    om.file=target;
    if(!om.file||pathKey(om.file.fsName)!==pathKey(target.fsName))throw new Error("Render output path not applied");
    return pathKey(target.fsName);
  }
  function renderOwnedQueue(){
    var queue=app.project.renderQueue, pending=[], paths={}, i,j;
    for(i=1;i<=queue.numItems;i++){
      var rq=queue.item(i);
      // After Effects may leave the render flag set on completed saved items.
      if(rq.status===RQItemStatus.DONE||(!rq.render&&rq.status!==RQItemStatus.QUEUED))continue;
      selectQueueItem(i);
      if(rq.status!==RQItemStatus.QUEUED)throw new Error("Job render item is not ready");
      var outputs=[];
      for(j=1;j<=rq.numOutputModules;j++){
        var file=rq.outputModule(j).file, key=file?pathKey(file.fsName):null;
        var approved=ownedQueue[i].paths[j];
        if(!file||!key||key!==approved||file.exists||/\[#+\]/.test(file.name)||paths["$"+key])throw new Error("Render requires a distinct, explicit, new single-file output per module");
        paths["$"+key]=true;
        outputs.push(file.fsName);
      }
      if(!outputs.length)throw new Error("Queued item has no output module");
      pending.push({index:i,compId:rq.comp.id,paths:outputs});
    }
    if(!pending.length)throw new Error("No execution-owned render items are ready");
    queue.render();
    var evidence=[];
    for(i=0;i<pending.length;i++){
      var row=pending[i];
      if(selectQueueItem(row.index).status!==RQItemStatus.DONE)throw new Error("Render queue item did not complete: "+row.index);
      for(j=0;j<row.paths.length;j++){
        var artifact=new File(row.paths[j]);
        if(!artifact.exists||artifact.length<=0)throw new Error("Rendered artifact missing or empty: "+row.paths[j]);
        evidence.push({queueIndex:row.index,compId:row.compId,path:artifact.fsName,size:artifact.length});
      }
    }
    return evidence;
  }
  function saveProject(file){
    var current=projectIdentity();
    if(!file&&!current.path)throw new Error("Untitled project requires an explicit saveAs path");
    var target=file||new File(current.path);
    if(file&&target.exists&&(!current.path||pathKey(target.fsName)!==pathKey(current.path)))throw new Error("Refusing to overwrite another project");
    if(file)app.project.save(target);else app.project.save();
    var verified=checkActiveProject(target.fsName);
    if(!target.exists||target.length<=0||verified.dirty===true)throw new Error("Project save did not produce a usable checkpoint");
    invocationProject=app.project;invocationSavedPath=pathKey(verified.path);
    return verified;
  }
  function executeVerifiedMenu(a){
    if(a.authorized!==true||!a.expect||a.expect.activeItemId===undefined)throw new Error("Menu command requires operator authorization and expected active item ID");
    var before=app.project.activeItem;
    if(before&&before.id===a.expect.activeItemId)throw new Error("Menu command success state already exists");
    var id=a.commandId!==undefined?Number(a.commandId):app.findMenuCommandId(a.commandName);
    if(!isFinite(id)||Math.floor(id)!==id||id<=0)throw new Error("Menu command not found: "+a.commandName);
    app.executeCommand(id);
    var active=app.project.activeItem;
    if(!active||active.id!==a.expect.activeItemId)throw new Error("Menu command postcondition did not match");
    return {activeItemId:active.id};
  }
  function catalogPage(action, total){
    var offset=action.offset===undefined?0:action.offset;
    var limit=action.limit===undefined?100:action.limit;
    return {available:true, offset:offset, limit:limit, total:total, items:[]};
  }
  function inspectEffects(action){
    var effects=app.effects;
    if(!effects||typeof effects.length!=="number")return {available:false, reason:"Host does not report the installed effect catalog"};
    var page=catalogPage(action,effects.length);
    for(var i=page.offset;i<effects.length&&page.items.length<page.limit;i++){
      var effect=effects[i];
      page.items.push({matchName:effect.matchName,displayName:effect.displayName,category:effect.category,version:effect.version});
    }
    return page;
  }
  function probeEffectControls(action){
    if(!PAYLOAD.jobRoot||!authorizedProject()||app.project.numItems!==0)
      throw new Error("Effect probing requires an empty owned disposable AE project");
    var catalog=app.effects, rows=[], offset=Number(action.offset||0), limit=Number(action.limit||10);
    if(!catalog||typeof catalog.length!=="number")return {available:false,items:[]};
    var composition=app.project.items.addComp("Effect Probe",64,64,1,1,24);
    var layer=composition.layers.addSolid([0.5,0.5,0.5],"Probe Layer",64,64,1,1);
    for(var index=offset;index<Math.min(catalog.length,offset+limit);index++){
      var entry=catalog[index], row={index:index,matchName:entry.matchName,displayName:entry.displayName,
        category:entry.category,state:"UNTESTED",parameters:[]}, effect=null;
      try{
        var parade=layer.property("ADBE Effect Parade");
        if(!parade.canAddProperty(row.matchName))throw new Error("canAddProperty returned false");
        effect=parade.addProperty(row.matchName);
        if(!effect||effect.matchName!==row.matchName)throw new Error("Attached effect identity differs");
        for(var parameterIndex=1;parameterIndex<=effect.numProperties;parameterIndex++){
          var parameter=effect.property(parameterIndex), item={index:parameterIndex,name:parameter.name,
            matchName:parameter.matchName,valueType:String(parameter.propertyValueType),state:"INSPECTED",
            canVaryOverTime:parameter.canVaryOverTime===true,canSetExpression:parameter.canSetExpression===true};
          try{
            var value=parameter.value;
            item.snapshot=serializeValue(parameter.propertyValueType,value);
            item.keyCount=parameter.numKeys;
            if(typeof value==="number"&&isFinite(value)&&parameter.propertyValueType===PropertyValueType.OneD){
              item.probeState="NUMERIC_MUTATION_NOT_RUN";
            }else item.probeState="READ_ONLY_ONLY";
          }catch(parameterError){item.state="INSPECTION_ERROR";item.error=String(parameterError);}
          row.parameters.push(item);
        }
        row.state="ATTACHED";
      }catch(error){row.state="FAILED";row.error=String(error);}
      try{if(effect)effect.remove();}catch(cleanupError){row.cleanupError=String(cleanupError);}
      rows.push(row);
    }
    return {available:true,offset:offset,limit:limit,total:catalog.length,items:rows,
      mutationState:"NOT_RUN",reason:"Attached only to a disposable scratch layer. Parameter mutation requires a separately rendered verification fixture."};
  }
  function inspectFonts(action){
    if(!app.fonts||!app.fonts.allFonts)return {available:false, reason:"Fonts API requires a compatible After Effects host"};
    var families=app.fonts.allFonts, total=0;
    for(var i=0;i<families.length;i++)total+=families[i].length;
    var page=catalogPage(action,total), index=0;
    for(i=0;i<families.length&&page.items.length<page.limit;i++){
      for(var j=0;j<families[i].length&&page.items.length<page.limit;j++,index++){
        if(index<page.offset)continue;
        var font=families[i][j];
        page.items.push({postScriptName:font.postScriptName,familyName:font.familyName,styleName:font.styleName});
      }
    }
    return page;
  }
  function inspectRenderQueue(action){
    var queue=app.project.renderQueue, page=catalogPage(action,queue.numItems);
    for(var i=page.offset+1;i<=queue.numItems&&page.items.length<page.limit;i++){
      var row=queue.item(i), modules=[];
      for(var j=1;j<=row.numOutputModules;j++){
        var module=row.outputModule(j);
        modules.push({index:j,path:module.file?module.file.fsName:null,templates:module.templates});
      }
      page.items.push({index:i,compId:row.comp.id,compName:row.comp.name,status:row.status,
        render:row.render,templates:row.templates,outputModules:modules});
    }
    return page;
  }
  function doAction(a){
    var c,l,p,e,rq,om,indices,details={op:a.op,ok:true};
    switch(a.op){
      case "projectInfo": details.project=projectIdentity();details.hostVersion=app.version;details.hostBuild=app.buildName;
        details.color=projectColor();
        if(a.includeColorProfiles===true)details.colorProfiles=app.project.listColorProfiles();
        break;
      case "setProjectColor":
        details.color=setProjectColor(a);details.workingSpace=details.color.workingSpace;break;
      case "listEffects": details.effects=inspectEffects(a);break;
      case "probeEffectControls": details.effectProbe=probeEffectControls(a);break;
      case "listFonts": details.fonts=inspectFonts(a);break;
      case "inspectRenderQueue": details.renderQueue=inspectRenderQueue(a);break;
      case "inspectComp": details.composition=inspectComp(comp(a.comp));break;
      case "inspectProperty": c=comp(a.comp);l=layer(c,a);details.property=inspectProperty(prop(l,a.path));break;
      case "inspectPropertyTree": c=comp(a.comp);l=layer(c,a);details.properties=inspectPropertyTree(prop(l,a.path||[]),a);break;
      case "newProject":
        requireReplaceableProject();
        if(!app.newProject()||!app.project||app.project.file||app.project.numItems!==0)throw new Error("New project was not created");
        invocationProject=app.project;invocationSavedPath=null;ownedQueue={};details.project=projectIdentity();break;
      case "openProject":
        var source=new File(a.path), current=projectIdentity();
        if(!current||!current.path||pathKey(current.path)!==pathKey(source.fsName)){
          requireReplaceableProject();
          if(!source.exists||!app.open(source))throw new Error("Project could not be opened: "+a.path);
          details.project=checkActiveProject(source.fsName);
          invocationProject=app.project;invocationSavedPath=pathKey(details.project.path);ownedQueue={};
        }else details.project=current;
        break;
      case "closeProject": details.project=closeProject();break;
      case "save": details.project=saveProject(null);break;
      case "saveAs": details.project=saveProject(new File(a.path));break;
      case "importFile":
        var io=new ImportOptions(new File(a.path)); if(a.sequence!==undefined)io.sequence=!!a.sequence; var it=app.project.importFile(io); if(a.name)it.name=a.name; break;
      case "createFolder": app.project.items.addFolder(a.name);break;
      case "createComp": app.project.items.addComp(a.name,Number(a.width),Number(a.height),Number(a.pixelAspect||1),Number(a.duration),Number(a.fps));break;
      case "addFootageLayer": c=comp(a.comp); l=c.layers.add(item(a.item)); if(a.name)l.name=a.name; break;
      case "addTextLayer": c=comp(a.comp); l=c.layers.addText(a.text||""); if(a.name)l.name=a.name; break;
      case "addSolidLayer": c=comp(a.comp); l=c.layers.addSolid(a.color||[1,1,1],a.name||"Solid",Number(a.width||c.width),Number(a.height||c.height),Number(a.pixelAspect||1),Number(a.duration||c.duration));break;
      case "addNullLayer": c=comp(a.comp); l=c.layers.addNull(Number(a.duration||c.duration)); if(a.name)l.name=a.name;break;
      case "addShapeLayer": c=comp(a.comp); l=c.layers.addShape(); if(a.name)l.name=a.name;break;
      case "addCamera":
        c=comp(a.comp);l=c.layers.addCamera(a.name||"Camera",a.center||[c.width/2,c.height/2]);
        if(a.oneNode===true){
          l.autoOrient=AutoOrientType.NO_AUTO_ORIENT;
          if(l.autoOrient!==AutoOrientType.NO_AUTO_ORIENT)throw new Error("One-node camera readback mismatch");
        }
        break;
      case "addLight": c=comp(a.comp); l=c.layers.addLight(a.name||"Light",a.center||[c.width/2,c.height/2]);break;
      case "setLayerTiming": c=comp(a.comp);l=layer(c,a);if(a.startTime!==undefined)l.startTime=Number(a.startTime);if(a.inPoint!==undefined)l.inPoint=Number(a.inPoint);if(a.outPoint!==undefined)l.outPoint=Number(a.outPoint);if(a.stretch!==undefined)l.stretch=Number(a.stretch);break;
      case "setTransform": c=comp(a.comp);l=layer(c,a);setTransform(l,a);break;
      case "setLayerSwitches":
        c=comp(a.comp);l=layer(c,a);
        if(a.threeDLayer!==undefined)l.threeDLayer=!!a.threeDLayer;if(a.motionBlur!==undefined)l.motionBlur=!!a.motionBlur;if(a.adjustmentLayer!==undefined)l.adjustmentLayer=!!a.adjustmentLayer;
        if(a.guideLayer!==undefined)l.guideLayer=!!a.guideLayer;if(a.shy!==undefined)l.shy=!!a.shy;if(a.solo!==undefined)l.solo=!!a.solo;if(a.enabled!==undefined)l.enabled=!!a.enabled;
        if(a.collapseTransformation!==undefined)l.collapseTransformation=!!a.collapseTransformation;if(a.locked!==undefined)l.locked=!!a.locked;if(a.audioEnabled!==undefined)l.audioEnabled=!!a.audioEnabled;if(a.videoEnabled!==undefined)l.enabled=a.videoEnabled;
        if(a.label!==undefined)l.label=Number(a.label);if(a.blendingMode!==undefined){var blend=BlendingMode[String(a.blendingMode)];if(blend===undefined)throw new Error("Invalid blending mode: "+a.blendingMode);l.blendingMode=blend;}break;
      case "setTextDocument": c=comp(a.comp);l=layer(c,a);setTextDoc(l,a);break;
      case "setProperty": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);writeValue(p,a.value,a.time);break;
      case "addProperty": c=comp(a.comp);l=layer(c,a);var pg=prop(l,a.parentPath||[]);if(!pg.canAddProperty||!pg.canAddProperty(a.matchName))throw new Error("Cannot add property: "+a.matchName);var np=pg.addProperty(a.matchName);if(a.propertyName)np.name=a.propertyName;break;
      case "removeProperty": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);p.remove();break;
      case "duplicateProperty": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);if(!p.duplicate)throw new Error("Property cannot be duplicated");p.duplicate();break;
      case "moveProperty": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);if(!p.moveTo)throw new Error("Property cannot be moved");p.moveTo(Number(a.index));break;
      case "setExpression": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);setExpression(p,a);break;
      case "addKeyframe": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);writeValue(p,a.value,a.time);break;
      case "removeKeyframe": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);var keys=p.numKeys;p.removeKey(keyIndex(p,a));if(p.numKeys!==keys-1)throw new Error("Keyframe removal not verified");break;
      case "setKeyframeInterpolation":
        c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);
        var inType=interpolation(a.inType), outType=interpolation(a.outType===undefined?a.inType:a.outType), ki=keyIndex(p,a);
        if(!p.isInterpolationTypeValid(inType)||!p.isInterpolationTypeValid(outType))throw new Error("Interpolation unsupported by property");
        p.setInterpolationTypeAtKey(ki,inType,outType);
        if(p.keyInInterpolationType(ki)!==inType||p.keyOutInterpolationType(ki)!==outType)throw new Error("Keyframe interpolation readback mismatch");break;
      case "setKeyframeEase": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);p.setTemporalEaseAtKey(keyIndex(p,a),easeArray(a.inEase||{speed:0,influence:33.333}),easeArray(a.outEase||a.inEase||{speed:0,influence:33.333}));break;
      case "setSpatialTangents": c=comp(a.comp);l=layer(c,a);p=prop(l,a.path);p.setSpatialTangentsAtKey(keyIndex(p,a),a.inTangent,a.outTangent);break;
      case "addMask": c=comp(a.comp);l=layer(c,a);var md=maskMode(a.mode), mg=l.property("ADBE Mask Parade"), mk=mg.addProperty("Mask");if(a.maskName)mk.name=a.maskName;if(md!==null)mk.maskMode=md;if(a.inverted!==undefined)mk.inverted=!!a.inverted;if(a.shape)writeValue(mk.property("ADBE Mask Shape"),a.shape);break;
      case "setMaskPath": c=comp(a.comp);l=layer(c,a);var mm=targetMask(l,a);p=mm.property("ADBE Mask Shape");if(a.time!==undefined)p.setValueAtTime(Number(a.time),shapeFrom(a.shape));else p.setValue(shapeFrom(a.shape));break;
      case "setMaskProperties": c=comp(a.comp);l=layer(c,a);var mp=targetMask(l,a);if(a.opacity!==undefined)mp.property("ADBE Mask Opacity").setValue(Number(a.opacity));if(a.feather!==undefined)mp.property("ADBE Mask Feather").setValue(a.feather);if(a.expansion!==undefined)mp.property("ADBE Mask Offset").setValue(Number(a.expansion));if(a.inverted!==undefined)mp.inverted=!!a.inverted;break;
      case "enableTimeRemap": c=comp(a.comp);l=layer(c,a);l.timeRemapEnabled=a.enabled!==false;break;
      case "setTimeRemapFrames": c=comp(a.comp);l=layer(c,a);details.property=setTimeRemapFrames(c,l,a);break;
      case "setCompWorkArea": c=comp(a.comp);if(a.start!==undefined)c.workAreaStart=Number(a.start);if(a.duration!==undefined)c.workAreaDuration=Number(a.duration);break;
      case "setCompProperties":
        c=comp(a.comp);
        if(a.renderer!==undefined){
          var availableRenderers=c.renderers, rendererFound=false;
          for(var rendererIndex=0;rendererIndex<availableRenderers.length;rendererIndex++)
            if(availableRenderers[rendererIndex]===a.renderer)rendererFound=true;
          if(!rendererFound)throw new Error("Composition renderer unavailable: "+a.renderer);
          c.renderer=a.renderer;
          if(c.renderer!==a.renderer)throw new Error("Composition renderer readback mismatch");
        }
        if(a.duration!==undefined)c.duration=Number(a.duration);if(a.frameRate!==undefined)c.frameRate=Number(a.frameRate);if(a.displayStartTime!==undefined)c.displayStartTime=Number(a.displayStartTime);if(a.motionBlur!==undefined)c.motionBlur=!!a.motionBlur;
        if(a.shutterAngle!==undefined){c.shutterAngle=a.shutterAngle;if(c.shutterAngle!==a.shutterAngle)throw new Error("Shutter angle readback mismatch");}
        if(a.shutterPhase!==undefined){c.shutterPhase=a.shutterPhase;if(c.shutterPhase!==a.shutterPhase)throw new Error("Shutter phase readback mismatch");}
        break;
      case "addMarker": c=comp(a.comp);l=layer(c,a);p=l.property("ADBE Marker");var mv=new MarkerValue(a.comment||"");if(a.chapter)mv.chapter=a.chapter;if(a.url)mv.url=a.url;p.setValueAtTime(Number(a.time),mv);break;
      case "addEffect": c=comp(a.comp);l=layer(c,a);e=l.property("ADBE Effect Parade").addProperty(a.matchName);if(a.effectName||a.name)e.name=a.effectName||a.name;break;
      case "setEffectProperty":
        c=comp(a.comp);l=layer(c,a);var fx=l.property("ADBE Effect Parade");
        e=propertySelection(fx,a.effectIndex===undefined?a.effectName:Number(a.effectIndex),"effect",a.effectName);
        p=propertySelection(e,a.property,"effect property");writeValue(p,a.value,a.time);break;
      case "precompose": c=comp(a.comp);indices=arr(a.layerIndices);c.layers.precompose(indices,a.name,a.moveAllAttributes!==false);break;
      case "duplicateLayer": c=comp(a.comp);l=layer(c,a);l.duplicate();break;
      case "removeLayer": c=comp(a.comp);l=layer(c,a);l.remove();break;
      case "setParent": c=comp(a.comp);l=layer(c,a);l.parent=layer(c,{name:a.parentName,index:a.parentIndex});break;
      case "reorderLayer": c=comp(a.comp);l=layer(c,a);if(a.beforeName||a.beforeIndex)l.moveBefore(layer(c,{name:a.beforeName,index:a.beforeIndex}));else if(a.afterName||a.afterIndex)l.moveAfter(layer(c,{name:a.afterName,index:a.afterIndex}));else if(a.position==="beginning")l.moveToBeginning();else if(a.position==="end")l.moveToEnd();else throw new Error("reorderLayer target required");break;
      case "replaceSource": c=comp(a.comp);l=layer(c,a);if(!l.replaceSource)throw new Error("Layer does not support replaceSource");l.replaceSource(item(a.item),a.fixExpressions!==false);break;
      case "setTrackMatte":
        c=comp(a.comp);l=layer(c,a);
        var matte=layer(c,{name:a.matteName,index:a.matteIndex,layerId:a.matteLayerId}), mt=trackMatteType(a.matteType);
        if(!l.setTrackMatte||mt===null)throw new Error("Track matte API unavailable");
        if(l.id===matte.id)throw new Error("A layer cannot matte itself");
        l.setTrackMatte(matte,mt);
        details.trackMatte=inspectTrackMatte(l);
        if(!details.trackMatte||!details.trackMatte.present||details.trackMatte.layerId!==matte.id||l.trackMatteType!==mt)
          throw new Error("Track matte readback mismatch");
        break;
      case "removeTrackMatte":
        c=comp(a.comp);l=layer(c,a);
        if(!l.removeTrackMatte)throw new Error("Track matte API unavailable");
        l.removeTrackMatte();
        details.trackMatte=inspectTrackMatte(l);
        if(!details.trackMatte||details.trackMatte.present||l.trackMatteLayer!==null)
          throw new Error("Track matte removal readback mismatch");
        break;
      case "queueRender":
        c=comp(a.comp);var queue=app.project.renderQueue, previousCount=queue.numItems;
        rq=queue.items.add(c);
        if(!rq||queue.numItems!==previousCount+1||rq.comp.id!==c.id)throw new Error("Render queue addition not verified");
        if(a.renderSettingsTemplate)rq.applyTemplate(a.renderSettingsTemplate);
        om=rq.outputModule(1);if(a.outputModuleTemplate)om.applyTemplate(a.outputModuleTemplate);
        ownedQueue[queue.numItems]={compId:c.id,paths:{}};
        if(a.outputPath){ownedQueue[queue.numItems].paths[1]=setRenderOutput(rq,1,a.outputPath);}
        details.queueIndex=queue.numItems;break;
      case "setRenderQueueItem": rq=selectQueueItem(a.itemIndex);if(a.render!==undefined)rq.render=!!a.render;if(a.timeSpanStart!==undefined)rq.timeSpanStart=Number(a.timeSpanStart);if(a.timeSpanDuration!==undefined)rq.timeSpanDuration=Number(a.timeSpanDuration);if(a.skipFrames!==undefined)rq.skipFrames=Number(a.skipFrames);if(a.settings)rq.setSettings(a.settings);break;
      case "setOutputModule":
        var itemNumber=Number(a.itemIndex===undefined?1:a.itemIndex), moduleNumber=Number(a.outputModuleIndex===undefined?1:a.outputModuleIndex);
        rq=selectQueueItem(itemNumber);
        if(!isFinite(moduleNumber)||Math.floor(moduleNumber)!==moduleNumber||moduleNumber<1||moduleNumber>rq.numOutputModules)throw new Error("Output module index out of range");
        om=rq.outputModule(moduleNumber);
        if(a.template)om.applyTemplate(a.template);
        if(a.settings)om.setSettings(a.settings);
        if(a.path)ownedQueue[itemNumber].paths[moduleNumber]=setRenderOutput(rq,moduleNumber,a.path);
        break;
      case "renderQueueRender":
        if(a.serial===true){
          if(typeof app.setMultiFrameRenderingConfig!=="function"||app.setMultiFrameRenderingConfig(false,100)===false)
            throw new Error("Host did not accept single-frame render configuration");
          details.multiFrameRendering="OFF";
        }
        details.artifacts=renderOwnedQueue();break;
      case "executeMenuCommand": details.state=executeVerifiedMenu(a);break;
      default: throw new Error("Unsupported AE action: "+a.op);
    }
    return details;
  }

  var openedUndo=false, currentAction=null;
  try{
    if(PAYLOAD.expectedProjectPath)checkActiveProject(PAYLOAD.expectedProjectPath);
    for(var i=0;i<PAYLOAD.actions.length;i++){
      var nextAction=PAYLOAD.actions[i];
      requireProjectScope(nextAction.op);
      currentAction=nextAction;
      var standalone=/^(newProject|openProject|closeProject|save|saveAs|renderQueueRender|projectInfo|listEffects|listFonts|inspectRenderQueue|inspectComp|inspectProperty|inspectPropertyTree|probeEffectControls)$/.test(currentAction.op);
      if(standalone&&openedUndo){openedUndo=false;app.endUndoGroup();}
      if(!standalone&&!openedUndo){app.beginUndoGroup(PAYLOAD.undoGroup||"Autonomous Editor");openedUndo=true;}
      result.actions.push(doAction(currentAction));
      currentAction=null;
    }
  }catch(err){
    result.ok=false;result.error=String(err);result.line=err.line||null;
    result.failedAction=currentAction?currentAction.op:null;
    result.outcome=currentAction||result.actions.length?"UNKNOWN_OUTCOME":"FAILED";
  }finally{
    if(openedUndo){
      try{app.endUndoGroup();}catch(undoError){result.ok=false;result.outcome="UNKNOWN_OUTCOME";result.undoError=String(undoError);}
    }
  }
  writeResult();
})();
'''

SUPPORTED_OPERATIONS = frozenset(re.findall(r'case "([A-Za-z]+)":', JS_RUNTIME))

def _js_safe(s: str) -> str:
    # U+2028/U+2029 are line terminators in ExtendScript (ES3): a raw occurrence inside a
    # string literal is a syntax error. Escape them so generated JSX always parses.
    return s.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

def js_string(s: str) -> str:
    return _js_safe(json.dumps(str(s), ensure_ascii=False))

def _managed_path(value: object, root: Path, field: str) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ValueError(f"{field} must be an absolute path inside jobRoot")
    resolved = Path(value).resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError(f"{field} escapes jobRoot")
    return str(resolved)


def _prepare_plan(plan: dict, *, allow_menu_commands: bool = False) -> dict:
    if not isinstance(plan, dict) or not isinstance(plan.get("actions"), list):
        raise ValueError("AE plan requires an actions array")
    if not all(isinstance(action, dict) and isinstance(action.get("op"), str) and action["op"] for action in plan["actions"]):
        raise ValueError("Every AE action requires a nonempty operation name")
    for action in plan["actions"]:
        op = action["op"]
        if op not in SUPPORTED_OPERATIONS:
            raise ValueError(f"Unsupported AE action: {op}")
        if op == "projectInfo" and "includeColorProfiles" in action and type(action["includeColorProfiles"]) is not bool:
            raise ValueError("includeColorProfiles must be boolean")
        if op == "renderQueueRender" and "serial" in action and type(action["serial"]) is not bool:
            raise ValueError("serial must be boolean")
        if op == "setTimeRemapFrames":
            frames = action.get("sourceFrames")
            if (not isinstance(frames, list) or not 2 <= len(frames) <= 600
                    or any(type(frame) is not int or not 0 <= frame <= 108_000 for frame in frames)
                    or any(not 0 <= end - start <= 3 for start, end in zip(frames, frames[1:]))):
                raise ValueError("Time Remap requires a bounded forward source frame list")
            start, end = action.get("inPoint"), action.get("outPoint")
            if type(start) not in (int, float) or type(end) not in (int, float) or not 0 <= start < end <= 1e308:
                raise ValueError("Time Remap requires explicit finite increasing layer times")
        if op == "addCamera" and "oneNode" in action and type(action["oneNode"]) is not bool:
            raise ValueError("oneNode must be boolean")
        if op == "addEffect" and "effectName" in action and (
            not isinstance(action["effectName"], str) or not action["effectName"].strip()
        ):
            raise ValueError("effectName must be a nonempty string")
        if op == "setProjectColor":
            if not {"workingSpace", "bitsPerChannel", "linearizeWorkingSpace", "linearBlending"} & action.keys():
                raise ValueError("setProjectColor requires at least one color setting")
            if "workingSpace" in action and not isinstance(action["workingSpace"], str):
                raise ValueError("workingSpace must be a string")
            if "bitsPerChannel" in action and (type(action["bitsPerChannel"]) is not int or action["bitsPerChannel"] not in (8, 16, 32)):
                raise ValueError("bitsPerChannel must be 8, 16 or 32")
            for field in ("linearizeWorkingSpace", "linearBlending"):
                if field in action and type(action[field]) is not bool:
                    raise ValueError(f"{field} must be boolean")
        if op == "setTrackMatte":
            matte_type = action.get("matteType")
            if not isinstance(matte_type, str) or matte_type.upper() not in {"ALPHA", "ALPHA_INVERTED", "LUMA", "LUMA_INVERTED"}:
                raise ValueError("setTrackMatte requires an alpha or luma matte type")
            if "matteLayerId" in action and (type(action["matteLayerId"]) is not int or action["matteLayerId"] < 1):
                raise ValueError("matteLayerId must be a positive native layer ID")
        if op == "setCompProperties":
            if "renderer" in action and (not isinstance(action["renderer"], str) or not action["renderer"]):
                raise ValueError("renderer must be a nonempty native renderer name")
            for field, low, high in (("shutterAngle", 0, 720), ("shutterPhase", -360, 360)):
                if field in action and (type(action[field]) not in (int, float) or not low <= action[field] <= high):
                    raise ValueError(f"{field} must be within [{low}, {high}]")
        if op in {"listEffects", "listFonts", "inspectRenderQueue", "inspectPropertyTree", "probeEffectControls"}:
            for name, low, high in (("offset", 0, 100000), ("limit", 1, 500)):
                if name in action and (type(action[name]) is not int or not low <= action[name] <= high):
                    raise ValueError(f"{op} {name} must be an integer from {low} to {high}")
            if op == "probeEffectControls" and action.get("limit", 10) > 20:
                raise ValueError("probeEffectControls limit cannot exceed 20")
        if op == "executeMenuCommand" and action.get("authorized") is True and not allow_menu_commands:
            raise ValueError("AE menu commands require separate operator authorization")
        if op == "inspectPropertyTree":
            path = action.get("path", [])
            if not isinstance(path, list) or not all(isinstance(part, str) and part or type(part) is int and part > 0 for part in path):
                raise ValueError("inspectPropertyTree requires a native property path array")
        if op == "setLayerSwitches":
            for field in ("audioEnabled", "videoEnabled", "enabled"):
                if field in action and type(action[field]) is not bool:
                    raise ValueError(f"{field} must be boolean")
            if "videoEnabled" in action and "enabled" in action and action["videoEnabled"] != action["enabled"]:
                raise ValueError("enabled and videoEnabled must agree")
        if op in {"setProperty", "addKeyframe", "inspectProperty", "setExpression"}:
            path = action.get("path")
            if not isinstance(path, list) or not path or not all(
                isinstance(part, str) and part or type(part) is int and part > 0 for part in path
            ):
                raise ValueError(f"{op} requires a nonempty native property path")
        if op in {"setProperty", "addKeyframe", "setEffectProperty"} and "value" not in action:
            raise ValueError(f"{op} requires value")
        if op == "addKeyframe" or "time" in action:
            seconds = action.get("time")
            if type(seconds) not in {int, float} or not -1e308 <= seconds <= 1e308:
                raise ValueError(f"{op} requires finite numeric time")
        if op in {"openProject", "saveAs", "importFile"} and (not isinstance(action.get("path"), str) or not action["path"].strip()):
            raise ValueError(f"{op} requires a nonempty file path")
    if "expectedProjectPath" in plan and (
        not isinstance(plan["expectedProjectPath"], str) or not plan["expectedProjectPath"].strip()
    ):
        raise ValueError("expectedProjectPath must be a nonempty project path")
    if "jobRoot" not in plan:
        return plan
    root_value = plan["jobRoot"]
    if not isinstance(root_value, str) or not Path(root_value).is_absolute():
        raise ValueError("jobRoot must be an absolute directory path")
    root = Path(root_value).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("jobRoot must be a directory")
    checked = {**plan, "jobRoot": str(root), "actions": []}
    if "expectedProjectPath" in plan:
        checked["expectedProjectPath"] = _managed_path(plan["expectedProjectPath"], root, "expectedProjectPath")
    path_fields = {"openProject": "path", "saveAs": "path", "queueRender": "outputPath", "setOutputModule": "path"}
    for action in plan["actions"]:
        field = path_fields.get(action["op"])
        if field is not None and field in action:
            action = {**action, field: _managed_path(action[field], root, field)}
        checked["actions"].append(action)
    return checked


def _compiled_script(plan: dict, result_file: Path, execution_id: str) -> str:
    if "jobRoot" in plan:
        _managed_path(str(result_file), Path(plan["jobRoot"]), "result file")
    replacements = {
        "__PAYLOAD__": _js_safe(json.dumps(plan, ensure_ascii=False, allow_nan=False, separators=(",", ":"))),
        "__RESULT_FILE__": js_string(str(result_file)),
        "__EXECUTION_ID__": execution_id,
    }
    return re.sub(r"__PAYLOAD__|__RESULT_FILE__|__EXECUTION_ID__", lambda match: replacements[match[0]], JS_RUNTIME)


def compile_jsx(plan: dict, result_file: Path, *, allow_menu_commands: bool = False) -> str:
    prepared = _prepare_plan(plan, allow_menu_commands=allow_menu_commands)
    return _compiled_script(prepared, result_file, uuid.uuid4().hex)


def dispatch_command(afterfx: str, jsx_path: Path, *, system: str, mode: str = "desktop") -> list[str]:
    if mode not in {"desktop", "headless"}:
        raise ValueError("AAE_AFTERFX_DISPATCH must be desktop or headless")
    if mode == "headless":
        if system != "Windows":
            raise ValueError("The After Effects console dispatcher requires Windows")
        console = Path(afterfx).with_suffix(".com")
        if not console.is_file():
            raise ValueError(f"After Effects console launcher not found: {console}")
        return [str(console), "-noui", "-m", "-r", str(jsx_path.resolve())]
    if system == "Windows":
        return [afterfx, "-r", str(jsx_path.resolve())]
    if system == "Darwin":
        bundle = next((path for path in PurePosixPath(afterfx).parents if path.suffix == ".app"), None)
        if bundle is None or not bundle.is_absolute() or any(char in str(bundle) for char in "\n\r\0"):
            raise ValueError("macOS dispatch requires an absolute After Effects app bundle path")
        app_path = js_string(str(bundle))
        script = (
            "on run argv\n"
            "  set scriptFile to POSIX file (item 1 of argv) as alias\n"
            "  with timeout of 86400 seconds\n"
            f"    tell application {app_path} to DoScriptFile scriptFile\n"
            "  end timeout\n"
            "end run"
        )
        return ["/usr/bin/osascript", "-e", script, str(jsx_path.resolve())]
    raise ValueError(f"After Effects JSX dispatch is unavailable on {system}")


def dispatch(afterfx: str, jsx_path: Path, result_path: Path, timeout: float, *, allow_menu_commands=False) -> dict:
    def failure(code: str, message: str, outcome: str = "FAILED") -> dict:
        return {"ok": False, "code": code, "error": message, "outcome": outcome, "resultFile": str(result_path)}

    if result_path.exists() or result_path.is_symlink():
        return failure("RESULT_EXISTS", "Refusing to overwrite an existing AE result file")
    if not math.isfinite(timeout) or timeout <= 0:
        return failure("INVALID_TIMEOUT", "AE timeout must be positive and finite")
    try:
        jsx = jsx_path.read_text(encoding="utf-8")
        match = re.match(r'\n\(function \(\) \{\n  var PAYLOAD = ([^\n]+);\n  var RESULT_FILE = ([^\n]+);\n  var EXECUTION_ID = "([0-9a-f]{32})";', jsx)
        if not match:
            raise ValueError("JSX was not generated by the AE action compiler")
        plan, declared_result, execution_id = json.loads(match[1]), json.loads(match[2]), match[3]
        if declared_result != str(result_path) or _compiled_script(_prepare_plan(plan, allow_menu_commands=allow_menu_commands), result_path, execution_id) != jsx:
            raise ValueError("JSX does not match its generated action plan and result path")
    except (OSError, ValueError) as exc:
        return failure("INVALID_DISPATCH", str(exc))

    try:
        with tempfile.TemporaryDirectory(prefix="aae-ae-dispatch-", ignore_cleanup_errors=True) as directory:
            immutable_script = Path(directory).resolve() / "dispatch.jsx"
            immutable_script.write_text(jsx, encoding="utf-8")
            command = dispatch_command(afterfx, immutable_script, system=platform.system(),
                                       mode=os.environ.get("AAE_AFTERFX_DISPATCH", "desktop"))
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return wait_for_result(process, result_path, plan, execution_id, timeout, failure)
    except (OSError, ValueError) as exc:
        return failure("LAUNCH_FAILED", str(exc))


def wait_for_result(process, result_path, plan, execution_id, timeout, failure):
    deadline = time.monotonic() + timeout
    observed_error = None
    while time.monotonic() < deadline:
        if result_path.is_file() and not result_path.is_symlink():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8-sig"))
                if not isinstance(result, dict) or result.get("executionId") != execution_id:
                    raise ValueError("AE result execution ID mismatch")
                if not isinstance(result.get("ok"), bool) or not isinstance(result.get("actions"), list):
                    raise ValueError("Malformed AE result envelope")
                if result["ok"]:
                    actual = [row.get("op") if isinstance(row, dict) and row.get("ok") is True else None for row in result["actions"]]
                    if actual != [row["op"] for row in plan["actions"]]:
                        raise ValueError("AE result operation list mismatch")
                return result
            except (OSError, ValueError) as exc:
                observed_error = str(exc)
        exit_code = process.poll()
        if exit_code not in (None, 0):
            return failure("BRIDGE_ERROR", f"AE dispatcher exited with status {exit_code}", "UNKNOWN_OUTCOME")
        time.sleep(max(0, min(0.1, deadline - time.monotonic())))
    detail = f"; last rejected response: {observed_error}" if observed_error else ""
    return failure("TIMEOUT", f"Timed out waiting for AE result after {timeout}s{detail}", "UNKNOWN_OUTCOME")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("plan", help="JSON action plan")
    ap.add_argument("--afterfx")
    ap.add_argument("--out-jsx")
    ap.add_argument("--result")
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--compile-only", action="store_true")
    ap.add_argument("--authorize-menu-command", action="store_true", help="Approve the named AE menu command in this reviewed local plan")
    ns = ap.parse_args()
    plan_path = Path(ns.plan).resolve(); plan = json.loads(plan_path.read_text(encoding="utf-8"))
    work = plan_path.parent
    result = Path(ns.result).resolve() if ns.result else work / f"ae-result-{uuid.uuid4().hex}.json"
    jsx = Path(ns.out_jsx).resolve() if ns.out_jsx else work / f"ae-job-{uuid.uuid4().hex}.jsx"
    try:
        source = compile_jsx(plan, result, allow_menu_commands=ns.authorize_menu_command)
        with jsx.open("x", encoding="utf-8") as handle:
            handle.write(source)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "INVALID_PLAN", "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(2)
    if ns.compile_only:
        print(json.dumps({"ok": True, "jsx": str(jsx), "result": str(result)}, indent=2)); return
    if not ns.afterfx:
        raise SystemExit("--afterfx is required unless --compile-only is used")
    output = dispatch(ns.afterfx, jsx, result, ns.timeout, allow_menu_commands=ns.authorize_menu_command)
    print(json.dumps(output, indent=2, ensure_ascii=False))
    raise SystemExit(0 if output.get("ok") else 2)

if __name__ == "__main__": main()
