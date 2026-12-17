#!/usr/bin/env python3
from __future__ import annotations
import argparse, json, os, shutil, stat, tempfile, zipfile
from pathlib import Path

def _js_string_literal(s: str) -> str:
    # The secret is embedded in a JS string literal; JSON-escape it so quotes or
    # control characters in a caller-supplied secret cannot break out of the
    # string. U+2028/U+2029 are ES3 line terminators and must stay escaped.
    return json.dumps(str(s), ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

def package(template: Path, out_dir: Path, secret: str):
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_dir = out_dir.absolute()
    if out_dir != out_dir.resolve(strict=True):
        raise ValueError("Bridge package output directory cannot traverse links")
    work = out_dir / "premiere-uxp"
    try:
        work.mkdir(mode=0o700)
    except FileExistsError:
        info = work.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Bridge staging directory cannot be redirected")
        # Do not delete an existing tree supplied by the operator.
        work = Path(tempfile.mkdtemp(dir=out_dir, prefix="premiere-uxp-"))
    shutil.copytree(template, work, dirs_exist_ok=True)
    if os.name != "nt":
        work.chmod(0o700)
    config = work / "runtime-config.js"
    text = config.read_text(encoding="utf-8")
    literal = _js_string_literal(secret)
    if '"__AUTONOMOUS_EDITOR_SECRET__"' in text:
        text = text.replace('"__AUTONOMOUS_EDITOR_SECRET__"', literal)
    elif "__AUTONOMOUS_EDITOR_SECRET__" in text:
        text = text.replace("__AUTONOMOUS_EDITOR_SECRET__", literal[1:-1])
    else:
        raise ValueError("Bridge configuration template is missing its credential placeholder")
    if os.name != "nt":
        config.chmod(0o600)
    config.write_text(text, encoding="utf-8")
    ccx = out_dir / "com.autonomous-editor.bridge.ccx"
    descriptor, temporary = tempfile.mkstemp(dir=out_dir, suffix=".ccx")
    os.close(descriptor)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(work.rglob("*")):
                if file.is_file() and not file.name.endswith(".bak"):
                    entry = zipfile.ZipInfo(file.relative_to(work).as_posix(), (1980, 1, 1, 0, 0, 0))
                    entry.compress_type = zipfile.ZIP_DEFLATED
                    entry.external_attr = ((0o100600 if file == config else 0o100644) & 0xFFFF) << 16
                    archive.writestr(entry, file.read_bytes())
        os.replace(temporary, ccx)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return work, ccx

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--template",required=True);ap.add_argument("--out",required=True);ap.add_argument("--secret",required=True);ns=ap.parse_args()
    work,ccx=package(Path(ns.template),Path(ns.out),ns.secret);print(ccx)
if __name__=="__main__":main()
