import asyncio
import json
import os
import pty
import shutil
import signal
import subprocess
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import psutil
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = Path(os.environ.get("WORKSPACE_DIR", BASE_DIR / "workspace")).resolve()
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = BASE_DIR / "panel_settings.json"

DEFAULT_SETTINGS = {
    "startupCmd": "python3 app.py",
    "mainFile": "app.py",
    "runtime": "Python 3.11",
    "autoRestart": True,
    "autoRunTab": False,
    "preCmd": "pip install -r requirements.txt",
    "apiBase": "",
    "env": [{"key": "PYTHONUNBUFFERED", "value": "1"}],
}

app = FastAPI(title="CloudVPS Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Running primary app process (for Start / Stop / Restart buttons)
primary_proc: Optional[subprocess.Popen] = None


# -------------------- HELPERS --------------------
def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
        except Exception:
            pass
    return dict(DEFAULT_SETTINGS)


def save_settings(data: dict) -> None:
    SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def safe_path(virtual_path: str) -> Path:
    """Map /home/container/... safely into WORKSPACE_DIR (prevents path traversal)."""
    rel = (virtual_path or "").replace("\\", "/")
    if rel.startswith("/home/container"):
        rel = rel[len("/home/container"):]
    rel = rel.lstrip("/")
    target = (WORKSPACE_DIR / rel).resolve()
    if target != WORKSPACE_DIR and WORKSPACE_DIR not in target.parents:
        raise HTTPException(status_code=400, detail="Invalid path outside workspace")
    return target


def to_virtual_path(p: Path) -> str:
    rel = p.resolve().relative_to(WORKSPACE_DIR).as_posix()
    return "/home/container" if rel == "." else f"/home/container/{rel}"


# -------------------- FRONTEND & HEALTH --------------------
@app.get("/")
async def serve_panel():
    index_file = BASE_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_file)


@app.get("/api/health")
async def health():
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage(str(WORKSPACE_DIR))
    return {
        "ok": True,
        "cpu_percent": psutil.cpu_percent(interval=None),
        "ram_used_mb": round(mem.used / (1024 * 1024), 1),
        "ram_total_mb": round(mem.total / (1024 * 1024), 1),
        "disk_used_gb": round(disk.used / (1024 ** 3), 2),
        "running": primary_proc is not None and primary_proc.poll() is None,
    }


# -------------------- SETTINGS --------------------
@app.get("/api/settings")
async def get_settings():
    return {"ok": True, "settings": load_settings()}


@app.post("/api/settings")
async def update_settings(payload: dict):
    merged = {**load_settings(), **payload}
    save_settings(merged)
    return {"ok": True, "settings": merged}


# -------------------- POWER CONTROLS --------------------
class PowerReq(BaseModel):
    action: str
    startup: Optional[str] = None


@app.post("/api/power")
async def power_control(req: PowerReq):
    global primary_proc
    settings = load_settings()
    cmd = (req.startup or settings.get("startupCmd") or "python3 app.py").strip()

    def stop_current(force: bool = False):
        global primary_proc
        if primary_proc and primary_proc.poll() is None:
            if force:
                primary_proc.kill()
            else:
                primary_proc.terminate()
            try:
                primary_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                primary_proc.kill()
        primary_proc = None

    def start_new():
        global primary_proc
        env = os.environ.copy()
        for item in settings.get("env", []):
            if item.get("key"):
                env[str(item["key"])] = str(item.get("value", ""))
        primary_proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=str(WORKSPACE_DIR),
            env=env,
        )

    if req.action == "start":
        stop_current(force=False)
        start_new()
    elif req.action == "restart":
        stop_current(force=False)
        start_new()
    elif req.action == "stop":
        stop_current(force=False)
    elif req.action == "kill":
        stop_current(force=True)
    else:
        raise HTTPException(status_code=400, detail="Unknown power action")

    return {"ok": True, "action": req.action, "pid": primary_proc.pid if primary_proc else None}


# -------------------- FILE MANAGER APIs --------------------
@app.get("/api/files/list")
async def list_files(path: str = "/home/container"):
    target_dir = safe_path(path)
    if not target_dir.exists() or not target_dir.is_dir():
        raise HTTPException(status_code=404, detail="Directory not found")

    items = []
    for entry in sorted(target_dir.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        stat = entry.stat()
        is_archive = entry.is_file() and entry.suffix.lower() in {".zip", ".tar", ".gz", ".tgz"}
        items.append({
            "path": to_virtual_path(entry),
            "type": "folder" if entry.is_dir() else ("archive" if is_archive else "file"),
            "size": 0 if entry.is_dir() else stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return {"ok": True, "cwd": to_virtual_path(target_dir), "files": items}


@app.post("/api/files/upload")
async def upload_files(
    path: str = Form("/home/container"),
    files: List[UploadFile] = File(...),
):
    dest_dir = safe_path(path)
    dest_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for uf in files:
        clean_name = Path(uf.filename or "file").name
        dest_file = safe_path(f"{path}/{clean_name}")
        with dest_file.open("wb") as out:
            shutil.copyfileobj(uf.file, out)
        saved.append(to_virtual_path(dest_file))
    return {"ok": True, "uploaded": saved}


class WriteReq(BaseModel):
    path: str
    content: str


@app.post("/api/files/write")
async def write_file(req: WriteReq):
    target = safe_path(req.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(req.content, encoding="utf-8")
    return {"ok": True, "path": to_virtual_path(target)}


class RenameReq(BaseModel):
    oldPath: str
    newPath: str


@app.post("/api/files/rename")
async def rename_file(req: RenameReq):
    src = safe_path(req.oldPath)
    dst = safe_path(req.newPath)
    if not src.exists():
        raise HTTPException(status_code=404, detail="Source not found")
    if dst.exists():
        raise HTTPException(status_code=409, detail="Destination already exists")
    src.rename(dst)
    return {"ok": True, "newPath": to_virtual_path(dst)}


class DeleteReq(BaseModel):
    paths: List[str]


@app.post("/api/files/delete")
async def delete_files(req: DeleteReq):
    deleted = []
    for p in req.paths:
        target = safe_path(p)
        if target == WORKSPACE_DIR:
            continue
        if target.is_dir():
            shutil.rmtree(target)
            deleted.append(p)
        elif target.exists():
            target.unlink()
            deleted.append(p)
    return {"ok": True, "deleted": deleted}


class UnarchiveReq(BaseModel):
    path: str
    destination: Optional[str] = None


@app.post("/api/files/unarchive")
async def unarchive_file(req: UnarchiveReq):
    archive = safe_path(req.path)
    if not archive.exists() or not archive.is_file():
        raise HTTPException(status_code=404, detail="Archive not found")

    dest_dir = safe_path(req.destination) if req.destination else archive.parent
    dest_dir.mkdir(parents=True, exist_ok=True)

    lower = archive.name.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            for member in zf.infolist():
                member_path = (dest_dir / member.filename).resolve()
                if dest_dir not in member_path.parents and member_path != dest_dir:
                    raise HTTPException(status_code=400, detail="Unsafe zip entry path")
            zf.extractall(dest_dir)
    elif lower.endswith((".tar.gz", ".tgz", ".tar")):
        with tarfile.open(archive, "r:*") as tf:
            for member in tf.getmembers():
                member_path = (dest_dir / member.name).resolve()
                if dest_dir not in member_path.parents and member_path != dest_dir:
                    raise HTTPException(status_code=400, detail="Unsafe tar entry path")
            tf.extractall(dest_dir)
    else:
        raise HTTPException(status_code=400, detail="Unsupported archive format")

    return {"ok": True, "extracted_to": to_virtual_path(dest_dir)}


# -------------------- MULTI-TAB LIVE PTY TERMINAL --------------------
@app.websocket("/ws/terminal/{tab_id}")
async def terminal_ws(ws: WebSocket, tab_id: str):
    await ws.accept()

    master_fd, slave_fd = pty.openpty()
    shell_bin = shutil.which("bash") or "/bin/sh"
    env = os.environ.copy()
    env["TERM"] = "xterm-256color"

    proc = subprocess.Popen(
        [shell_bin],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=str(WORKSPACE_DIR),
        env=env,
        preexec_fn=os.setsid,
        close_fds=True,
    )
    os.close(slave_fd)

    loop = asyncio.get_running_loop()

    async def read_pty():
        try:
            while True:
                data = await loop.run_in_executor(None, os.read, master_fd, 4096)
                if not data:
                    break
                await ws.send_text(data.decode("utf-8", errors="replace"))
        except Exception:
            pass

    reader_task = asyncio.create_task(read_pty())

    try:
        while True:
            msg = await ws.receive_text()
            os.write(master_fd, msg.encode("utf-8"))
    except WebSocketDisconnect:
        pass
    finally:
        reader_task.cancel()
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
        try:
            os.close(master_fd)
        except Exception:
            pass
