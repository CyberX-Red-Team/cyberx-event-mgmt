"""Process memory readings for long-running jobs (Linux /proc only)."""
from typing import Optional

_STATUS_PATH = "/proc/self/status"


def parse_status(text: str) -> Optional[dict]:
    """Return {"rss_mib", "peak_mib"} from /proc/<pid>/status text, or None.

    VmRSS is the current resident set; VmHWM is its high-water mark (peak) for
    the life of the process. Both are reported in kB.
    """
    values = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if key in ("VmRSS", "VmHWM"):
            parts = rest.split()
            if parts and parts[0].isdigit():
                values[key] = round(int(parts[0]) / 1024, 1)
    if "VmRSS" not in values or "VmHWM" not in values:
        return None
    return {"rss_mib": values["VmRSS"], "peak_mib": values["VmHWM"]}


def memory_mib(path: str = _STATUS_PATH) -> Optional[dict]:
    """Current and peak memory of this process in MiB; None where /proc is missing."""
    try:
        with open(path) as f:
            return parse_status(f.read())
    except OSError:
        return None


def memory_note(path: str = _STATUS_PATH) -> str:
    """Short text for log lines: "rss=142.3 MiB peak=180.0 MiB" (or "memory n/a")."""
    m = memory_mib(path)
    if m is None:
        return "memory n/a"
    return f"rss={m['rss_mib']} MiB peak={m['peak_mib']} MiB"
