"""Fail closed on common release privacy mistakes. Never print matching secret values."""
from pathlib import Path
import ast, re, sys

PATTERNS = {
    "personal-wechat-id": re.compile(r"wxid_[a-zA-Z0-9]{6,}"),
    "personal-chatroom": re.compile(r"\d{8,}@chatroom"),
    "api-key": re.compile(r"(?:sk-|oc_sk_)[A-Za-z0-9_-]{20,}"),
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "old-install-path": re.compile(r"D:[/\\]+鱼的家",re.I),
}
FORBIDDEN = {"data","logs","media","notes","DSH_HOME","node_modules",".venv",".venv-mem","__pycache__",".pnpm-store","wechatauto_db","wechatauto_logs","fastembed_cache","state","state-dev"}
ALLOWED_BINARY = {"assets/yuyu.ico"}

def audit(root):
    root=Path(root);issues=[];count=0
    for p in root.rglob("*"):
        rel=p.relative_to(root)
        if ".git" in rel.parts:continue
        if p.is_symlink():issues.append((str(rel),"symlink"));continue
        if not p.is_file():continue
        count+=1
        if any(x in FORBIDDEN or x.startswith("state-backup") for x in rel.parts):issues.append((str(rel),"runtime-data-directory"))
        if p.suffix.lower() in {".db",".sqlite",".sqlite3",".log",".jsonl",".token",".key",".pyc",".exe",".dll",".pyd",".onnx",".bak",".orig"}:issues.append((str(rel),"private-or-binary-file"))
        if rel.as_posix() in ALLOWED_BINARY:
            if not p.read_bytes().startswith(b"\x00\x00\x01\x00"):
                issues.append((str(rel),"invalid-icon"))
            continue
        try:s=p.read_text("utf-8-sig")
        except UnicodeDecodeError:issues.append((str(rel),"unexpected-binary"));continue
        # The scanner's own expressions are definitions rather than leaked values.
        if rel.as_posix()=="tools/release_audit.py":continue
        for label,pattern in PATTERNS.items():
            if pattern.search(s):issues.append((str(rel),label))
        if p.suffix==".py":
            try:ast.parse(s)
            except SyntaxError:issues.append((str(rel),"python-syntax"))
    if issues:
        for path,label in issues:print(f"FAIL {label}: {path}")
        raise SystemExit(1)
    print(f"PASS release privacy/syntax audit: {count} files")
    return count

if __name__=="__main__":audit(Path(__file__).resolve().parents[1])
