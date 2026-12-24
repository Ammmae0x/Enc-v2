"""Read-only prerequisites for an operator-provisioned local STT runtime.

Nothing here starts an engine, downloads files, changes the queue, or exposes
operator filesystem locations to the dashboard.
"""

import os
from pathlib import Path
import shutil

# A prepared local runtime volume, not a dashboard-editable path.
RUNTIME_FILES = (
    "whisper-cli",
    "ggml-small.en-q5_1.bin",
    "ggml-silero-v6.2.0.bin",
)
CAP_MIB = 512
RESERVE_MIB = 128


def _memory_headroom_mib(root):
    for limit, usage in (
        ("memory.max", "memory.current"),
        ("memory/memory.limit_in_bytes", "memory/memory.usage_in_bytes"),
    ):
        try:
            cap = int((root / limit).read_text())
            used = int((root / usage).read_text())
        except (OSError, ValueError):
            continue
        if 0 < cap < 2**60 and used >= 0:
            return max(0, cap - used) // 1024**2
    return None


def local_stt_readiness(*, env=None, cgroup_root=Path("/sys/fs/cgroup")):
    env = os.environ if env is None else env
    result = {
        "status": "not_configured",
        "automatic_available": False,
        "model_loaded": False,
        "cap_mib": CAP_MIB,
        "reserve_mib": RESERVE_MIB,
    }
    location = env.get("ENC_STT_RUNTIME_DIR")
    if not location:
        return result
    try:
        root = Path(location)
        if not root.is_absolute() or not root.is_dir():
            result["status"] = "files_missing"
            return result
        files = [root / name for name in RUNTIME_FILES]
        if any(not p.is_file() or p.stat().st_size <= 0 for p in files):
            result["status"] = "files_missing"
            return result
        if not os.access(files[0], os.X_OK) or any(not os.access(p, os.R_OK) for p in files[1:]):
            result["status"] = "files_unusable"
            return result
    except (OSError, ValueError, TypeError):
        result["status"] = "files_unusable"
        return result
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        result["status"] = "ffmpeg_missing"
        return result
    available = _memory_headroom_mib(cgroup_root)
    if available is None:
        result["status"] = "memory_unknown"
    elif available < CAP_MIB + RESERVE_MIB:
        result["status"] = "memory_low"
    else:
        # File presence + current memory is not proof of model validity,
        # native compatibility, inference success, or scheduler isolation.
        result["status"] = "prerequisites_present"
    return result
