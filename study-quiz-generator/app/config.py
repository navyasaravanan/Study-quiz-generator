"""Settings loaded from environment / .env (tiny loader, no extra dependency)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")


def _load_env_file() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split("  #")[0].strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


_load_env_file()


def get(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def get_int(name: str, default: int) -> int:
    try:
        return int(get(name, str(default)))
    except ValueError:
        return default


def get_float(name: str, default: float) -> float:
    try:
        return float(get(name, str(default)))
    except ValueError:
        return default


def path(name: str, default: str) -> Path:
    p = Path(get(name, default))
    return p if p.is_absolute() else ROOT / p


DOCS_DIR = path("DOCS_DIR", "data/docs")
RUNS_DIR = ROOT / "runs"
OUTPUT_DIR = ROOT / "output"
