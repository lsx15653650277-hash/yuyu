"""Build an offline installer from an explicitly selected Python 3.12 runtime.

No user data is copied: payloads use an allowlist plus a release audit.
Run: python packaging/build.py --python-home PATH --dependency-site PATH --output PATH
"""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, sys, tempfile, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from release_audit import audit

APP_AREAS = ["assets", "FeiyuProject/feiyu", "FeiyuProject/plugins", "FeiyuProject/vendor/dsh-serene", "WeChatBridge/src", "serene/personas", "skills"]
APP_FILES = ["FeiyuProject/paths.mjs", "FeiyuProject/鱼鱼.pyw", "FeiyuProject/scripts/sticker_look_cli.py", "启动鱼鱼.cmd", "AGENTS.md", "LICENSE", "NOTICE.md", "PRIVACY.md", "README.md", "VERSION", "requirements.txt"]
DEPENDENCIES = ["PIL", "pillow.libs", "psutil", "yaml", "_yaml", "zstandard", "engrava", "aiosqlite", "numpy", "numpy.libs", "pydantic", "pydantic_core", "typing_extensions.py", "typing_inspection", "annotated_types", "click", "colorama"]

def copy_tree(source, dest, reject):
    for item in source.rglob("*"):
        rel=item.relative_to(source)
        if not item.is_file() or reject(rel): continue
        if item.is_symlink(): raise ValueError("Symlink in payload: "+str(item))
        target=dest/rel; target.parent.mkdir(parents=True,exist_ok=True); shutil.copyfile(item,target)

def skip(rel):
    return any(x in {"__pycache__", ".git", "node_modules"} for x in rel.parts) or rel.suffix in {".pyc", ".pyo"} or rel.name == "direct_url.json"

def build(python_home, site, output):
    audit(ROOT)
    output.mkdir(parents=True,exist_ok=True)
    compiler=Path(os.environ.get("WINDIR",r"C:\Windows"))/"Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.exists(): raise RuntimeError("The .NET Framework C# compiler is required on Windows.")
    if not python_home.joinpath("LICENSE.txt").exists(): raise RuntimeError("Python LICENSE.txt is required.")
    # Verify the runtime can execute and matches the C extensions we package.
    version=subprocess.check_output([str(python_home/"python.exe"),"-I","-c","import sys;print('.'.join(map(str,sys.version_info[:3])))"],text=True).strip()
    if not version.startswith("3.12."): raise RuntimeError("Python 3.12 is required, got "+version)
    with tempfile.TemporaryDirectory(prefix="feiyu-build-",dir=output) as tmp:
        work=Path(tmp); stage=work/"payload";stage.mkdir()
        for area in APP_AREAS: copy_tree(ROOT/area,stage/area,skip)
        for file in APP_FILES:
            target=stage/file;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(ROOT/file,target)
        copy_tree(ROOT/"docs",stage/"docs",skip)
        copy_tree(ROOT/"THIRD_PARTY_LICENSES",stage/"THIRD_PARTY_LICENSES",skip)
        # Runtime includes Tcl/Tk and standard library, without development files or installed user packages.
        for file in ["python.exe","pythonw.exe","python3.dll","python312.dll","vcruntime140.dll","vcruntime140_1.dll","LICENSE.txt"]:
            target=stage/"Python312"/file;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(python_home/file,target)
        for area in ["DLLs","Lib","tcl"]:
            copy_tree(python_home/area,stage/"Python312"/area,lambda r: skip(r) or any(x in {"site-packages","test","tests","idlelib","ensurepip","demos"} for x in r.parts) or r.name in {"sitecustomize.py","usercustomize.py"} or r.suffix==".pth")
        for name in DEPENDENCIES:
            if (site/name).is_file():
                target=stage/"Python312/Lib/site-packages"/name
                target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(site/name,target)
            elif (site/name).is_dir(): copy_tree(site/name,stage/"Python312/Lib/site-packages"/name,skip)
        versions={}
        from importlib.metadata import distributions
        wanted={"pillow","psutil","pyyaml","zstandard","engrava","aiosqlite","numpy","pydantic","pydantic_core","typing_extensions","typing-inspection","annotated-types","click","colorama"}
        for dist in distributions(path=[str(site)]):
            name=dist.metadata.get("Name","").lower()
            if name not in wanted:continue
            versions[name]=dist.version
            base=Path(dist._path)
            copy_tree(base,stage/"Python312/Lib/site-packages"/base.name,skip)
        if set(versions)!=wanted:raise RuntimeError("Missing dependency metadata: "+str(wanted-set(versions)))
        (stage/"runtime-versions.json").write_text(json.dumps({"python":version,"baseDependencies":versions},indent=2)+"\n","utf-8")
        manifest={p.relative_to(stage).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(stage.rglob("*")) if p.is_file()}
        (stage/"installed-files.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),"utf-8")
        payload=work/"payload.zip"
        with zipfile.ZipFile(payload,"w",zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            for p in sorted(stage.rglob("*")):
                if p.is_file():z.write(p,p.relative_to(stage).as_posix())
        exe=output/"Yuyu-0.1.0-preview.2-Setup.exe"
        subprocess.run([str(compiler),"/nologo",f"/win32icon:{ROOT / 'assets/yuyu.ico'}","/target:winexe","/platform:x64",f"/out:{exe}","/r:System.Windows.Forms.dll","/r:System.Drawing.dll","/r:System.IO.Compression.dll","/r:System.IO.Compression.FileSystem.dll",f"/resource:{payload},payload.zip",str(ROOT/"packaging/Installer.cs")],check=True)
        print(json.dumps({"installer":str(exe),"bytes":exe.stat().st_size,"files":len(manifest),"runtime":versions},ensure_ascii=False))
    return exe

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--python-home",type=Path,required=True);p.add_argument("--dependency-site",type=Path,required=True);p.add_argument("--output",type=Path,required=True)
    a=p.parse_args();build(a.python_home,a.dependency_site,a.output)
