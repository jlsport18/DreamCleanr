from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import CleanupAction, CleanupReport, DetectorFinding, DockerInventory, ProcessRecord, ProjectSignal, StorageRecord

log = logging.getLogger(__name__)

FAMILIES = ("docker", "claude", "codex", "crashpad", "updater")
CLEANUP_MODES = ("safe", "balanced", "max")
REPORT_ROOT = Path.home() / "Library" / "Logs" / "DreamCleanr" / "reports"
DEFAULT_RETENTION_COUNT = 21
DEFAULT_LOG_RETENTION_COUNT = 5
STALE_PROCESS_MIN_ELAPSED_SECONDS = 300
STALE_PROCESS_MAX_CPU_PERCENT = 1.0

# Smart-reclaim policy. Downloaded models are user assets (expensive to refetch),
# never auto-deleted — surfaced for review only. Everything else is a regenerable
# cache. RECLAIMABLE_CACHE_LABELS are the regenerable detector caches safe to
# auto-clear in max: they live OUTSIDE ~/Library/Caches and are not in
# SAFE_CACHE_PATHS, so they never overlap the wholesale sweep or other actions.
STALE_DETECTOR_DAYS = 14
MODEL_DATA_DETECTORS = {"huggingface", "ollama", "lm_studio", "git_lfs"}
RECLAIMABLE_CACHE_LABELS = {"pip_cache", "pnpm_store", "library_pnpm_store", "yarn_cache"}

PROTECTED_STATE_PATHS = {
    "codex_home": Path.home() / ".codex",
    "claude_home": Path.home() / ".claude",
    "codex_support": Path.home() / "Library" / "Application Support" / "Codex",
    "claude_support": Path.home() / "Library" / "Application Support" / "Claude",
    "claude_vm_bundle": Path.home() / "Library" / "Application Support" / "Claude" / "vm_bundles" / "claudevm.bundle",
    "docker_vm_data": Path.home() / "Library" / "Containers" / "com.docker.docker" / "Data" / "vms",
    "docker_raw": Path.home() / "Library" / "Containers" / "com.docker.docker" / "Data" / "vms" / "0" / "data" / "Docker.raw",
}

SAFE_CACHE_PATHS = {
    "uv_cache": Path.home() / ".cache" / "uv",
    "trunk_cache": Path.home() / ".cache" / "trunk",
    "library_caches": Path.home() / "Library" / "Caches",
    "gradle_cache": Path.home() / ".gradle" / "caches",
    "npm_cache": Path.home() / ".npm" / "_cacache",
    "npx_cache": Path.home() / ".npm" / "_npx",
}

# Standard-tier regenerable caches cleared in balanced + max (previewed in safe).
# Each entry: (SAFE_CACHE_PATHS key, reason). Every key MUST exist in
# SAFE_CACHE_PATHS — tests/test_core.py enforces this.
_STANDARD_TIER_CACHES: Tuple[Tuple[str, str], ...] = (
    ("uv_cache", "Regenerable uv cache."),
    ("trunk_cache", "Regenerable trunk cache."),
    ("gradle_cache", "Regenerable Gradle cache."),
    ("npm_cache", "Regenerable npm cache."),
    ("npx_cache", "Regenerable npx cache."),
)

# Protected / review-required paths registered by gather_storage_records, in
# registration order. Each entry: (PROTECTED_STATE_PATHS key, family,
# classification, notes). Every key MUST exist in PROTECTED_STATE_PATHS.
_PROTECTED_STATE_RECORDS: Tuple[Tuple[str, str, str, str], ...] = (
    ("docker_vm_data", "docker", "REVIEW_VM", "Docker VM storage requires explicit review."),
    ("docker_raw", "docker", "REVIEW_VM", "Raw Docker disk image should not be auto-deleted."),
    ("claude_vm_bundle", "claude", "PROTECTED_STATE", "Claude VM bundle stays protected by default."),
    ("codex_home", "codex", "PROTECTED_STATE", "Codex home state is never auto-deleted."),
    ("claude_home", "claude", "PROTECTED_STATE", "Claude home state is never auto-deleted."),
    ("codex_support", "codex", "PROTECTED_STATE", "Codex application support contains sessions and state."),
    ("claude_support", "claude", "PROTECTED_STATE", "Claude application support contains sessions and state."),
)

CLAUDE_LIBRARY_CACHE_BASENAMES = [
    "claude-cli-nodejs",
    "com.anthropic.claudefordesktop",
    "com.anthropic.claudefordesktop.ShipIt",
]
CODEX_LIBRARY_CACHE_BASENAMES = ["com.openai.codex"]

CLAUDE_SUPPORT_CACHE_DIRS = [
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
]
# Both app families share the same Chromium/Electron cache directory layout.
CODEX_SUPPORT_CACHE_DIRS = CLAUDE_SUPPORT_CACHE_DIRS


def detector_registry(home: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    home = home or Path.home()
    library = home / "Library"
    return {
        "python": {
            "title": "Python environments and caches",
            "notes": "Visibility only for pip, pyenv, conda, and virtualenv roots. Project-aware cleanup remains planned.",
            "cleanup_ready": False,
            "paths": [
                ("pip_cache", home / ".cache" / "pip"),
                ("pyenv_versions", home / ".pyenv" / "versions"),
                ("virtualenvs", home / ".local" / "share" / "virtualenvs"),
                ("conda_root", home / ".conda"),
                ("miniconda3", home / "miniconda3"),
                ("anaconda3", home / "anaconda3"),
                ("pypoetry_cache", library / "Caches" / "pypoetry"),
            ],
        },
        "node": {
            "title": "Node package stores and caches",
            "notes": "Visibility only for npm, pnpm, and yarn stores. Workspace-aware cleanup remains planned.",
            "cleanup_ready": False,
            "paths": [
                ("npm_cache", home / ".npm"),
                ("pnpm_store", home / ".pnpm-store"),
                ("library_pnpm_store", library / "pnpm" / "store"),
                ("yarn_cache", home / ".cache" / "yarn"),
                ("library_yarn_cache", library / "Caches" / "Yarn"),
            ],
        },
        "huggingface": {
            "title": "Hugging Face caches",
            "notes": "Observed Hugging Face hub and dataset cache roots. Cleanup remains visibility-first.",
            "cleanup_ready": False,
            "paths": [
                ("hf_hub", home / ".cache" / "huggingface" / "hub"),
                ("hf_datasets", home / ".cache" / "huggingface" / "datasets"),
            ],
        },
        "ollama": {
            "title": "Ollama model roots",
            "notes": "Observed Ollama support paths only. Model-aware cleanup remains planned.",
            "cleanup_ready": False,
            "paths": [
                ("ollama_home", home / ".ollama"),
                ("ollama_support", library / "Application Support" / "Ollama"),
            ],
        },
        "lm_studio": {
            "title": "LM Studio model and cache roots",
            "notes": "Observed LM Studio support paths only. Cleanup remains visibility-first.",
            "cleanup_ready": False,
            "paths": [
                ("lm_studio_support", library / "Application Support" / "LM Studio"),
                ("lm_studio_cache", home / ".cache" / "lm-studio"),
            ],
        },
        "git_lfs": {
            "title": "Git and Git LFS roots",
            "notes": "Observed Git LFS storage roots only. Repo-aware cleanup remains planned.",
            "cleanup_ready": False,
            "paths": [
                ("git_lfs_home", home / ".git-lfs"),
                ("git_lfs_library", library / "Application Support" / "git-lfs"),
            ],
        },
        "ide": {
            "title": "IDE support and cache roots",
            "notes": "Observed VS Code and JetBrains support paths only. Workspace intelligence remains planned.",
            "cleanup_ready": False,
            "paths": [
                ("vscode_home", home / ".vscode"),
                ("vscode_support", library / "Application Support" / "Code"),
                ("jetbrains_support", library / "Application Support" / "JetBrains"),
                ("jetbrains_cache", library / "Caches" / "JetBrains"),
            ],
        },
    }

DOCKER_PROBE_SNIPPETS = (
    "docker info",
    "docker ps",
    "docker system df",
    "docker image ls",
    "docker volume ls",
    "docker network ls",
    "docker context ls",
)

PATH_TOKEN_RE = re.compile(r"(~/[^\s\"']+|/[^\s\"']+)")
PROJECT_TOOLCHAIN_MARKERS = {
    "python": ("pyproject.toml", "poetry.lock", "Pipfile", "Pipfile.lock", "requirements.txt", "environment.yml", "setup.py"),
    "node": ("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "pnpm-workspace.yaml", "bun.lockb"),
    "ide": (".vscode", ".idea"),
}
DETECTOR_PROJECT_TOOLCHAINS = {
    "python": {"python"},
    "node": {"node"},
    "git_lfs": {"git", "git_lfs"},
    "ide": {"ide"},
}

TIMESTAMPED_REPORT_GLOBS = (
    "before-*.json",
    "after-*.json",
    "report-*.json",
    "summary-*.json",
    "report-*.html",
    "failure-*.json",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def human_bytes(num: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(num)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{int(value)}B" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024.0
    return f"{num}B"


def parse_size_to_bytes(text: str) -> int:
    raw = (text or "").strip().upper().replace("IB", "B")
    if not raw:
        return 0
    raw = raw.replace(" ", "")
    # Longest units first — otherwise "40GB" matches the "B" suffix and "40G"
    # fails to parse (returning 0).
    units = [
        ("TB", 1024 ** 4),
        ("GB", 1024 ** 3),
        ("MB", 1024 ** 2),
        ("KB", 1024),
        ("B", 1),
    ]
    for unit, scale in units:
        if raw.endswith(unit):
            number = raw[: -len(unit)]
            try:
                return int(float(number) * scale)
            except ValueError:
                return 0
    try:
        return int(float(raw))
    except ValueError:
        return 0


def parse_elapsed_to_seconds(value: str) -> int:
    if not value:
        return 0
    days = 0
    time_part = value
    if "-" in value:
        day_part, time_part = value.split("-", 1)
        days = int(day_part)
    parts = [int(part) for part in time_part.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    hours, minutes, seconds = parts[-3:]
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def has_any_token(text: str, tokens: Iterable[str]) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in tokens)


def is_docker_probe_command(args: str) -> bool:
    lowered = args.lower()
    return any(snippet in lowered for snippet in DOCKER_PROBE_SNIPPETS)


def run_command(command: List[str], timeout: int = 5) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "timed_out": True,
            "returncode": None,
            "stdout": "",
            "stderr": "",
        }
    return {
        "ok": proc.returncode == 0,
        "timed_out": False,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def du_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    result = run_command(["/usr/bin/du", "-sk", str(path)], timeout=10)
    if not result["ok"] or not result["stdout"].strip():
        return 0
    try:
        return int(result["stdout"].split()[0]) * 1024
    except (IndexError, ValueError):
        return 0


def du_bytes_many(paths: Iterable[Path]) -> Dict[str, int]:
    """Size many paths concurrently. du is subprocess/IO-bound, so a small thread
    pool turns a serial sweep of large model/cache dirs into a parallel one."""
    unique: List[Path] = []
    seen = set()
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    if not unique:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(unique))) as pool:
        sizes = list(pool.map(du_bytes, unique))
    return {str(path): size for path, size in zip(unique, sizes)}


def gather_detector_findings(home: Optional[Path] = None) -> List[Dict[str, Any]]:
    home = home or Path.home()
    registry = detector_registry(home)

    # First pass: collect existing paths (deduped per detector); size them all
    # together in parallel so big model dirs don't serialize the scan.
    per_detector: Dict[str, List[Tuple[str, Path]]] = {}
    all_paths: List[Path] = []
    mtime_map: Dict[str, float] = {}
    for key, detector in registry.items():
        items: List[Tuple[str, Path]] = []
        seen_paths = set()
        for label, path in detector["paths"]:
            normalized = str(path)
            if normalized in seen_paths:
                continue
            seen_paths.add(normalized)
            if not path.exists():
                continue
            items.append((label, path))
            all_paths.append(path)
            try:
                mtime_map[normalized] = path.stat().st_mtime
            except OSError as exc:
                log.debug("stat() failed for %s: %s", normalized, exc)
        per_detector[key] = items
    size_map = du_bytes_many(all_paths)
    now = time.time()

    findings: List[DetectorFinding] = []
    for key, detector in registry.items():
        observed_paths: List[Dict[str, Any]] = []
        total_bytes = 0
        for label, path in per_detector[key]:
            size_bytes = size_map.get(str(path), 0)
            observed_paths.append(
                {
                    "label": label,
                    "path": str(path),
                    "size_bytes": size_bytes,
                }
            )
            total_bytes += size_bytes
        if not observed_paths:
            continue
        reclaim_policy = "model_data" if key in MODEL_DATA_DETECTORS else "regenerable"
        reclaimable_bytes = sum(
            item["size_bytes"] for item in observed_paths if item["label"] in RECLAIMABLE_CACHE_LABELS
        )
        mtimes = [mtime_map[item["path"]] for item in observed_paths if item["path"] in mtime_map]
        last_touched_days = int((now - max(mtimes)) // 86400) if mtimes else None
        findings.append(
            DetectorFinding(
                key=key,
                title=detector["title"],
                status="observed",
                total_bytes=total_bytes,
                path_count=len(observed_paths),
                cleanup_ready=detector["cleanup_ready"],
                notes=detector["notes"],
                observed_paths=observed_paths,
                reclaim_policy=reclaim_policy,
                last_touched_days=last_touched_days,
                reclaimable_bytes=reclaimable_bytes,
            )
        )
    findings.sort(key=lambda item: item.total_bytes, reverse=True)
    return [finding.to_dict() for finding in findings]


def extract_candidate_paths(args: str, home: Path) -> List[Path]:
    candidates: List[Path] = []
    seen = set()
    for raw in PATH_TOKEN_RE.findall(args):
        token = raw.rstrip('",:;)]}')
        path = Path(token).expanduser()
        if not path.is_absolute():
            continue
        try:
            path.relative_to(home)
        except ValueError:
            continue
        normalized = str(path)
        if normalized in seen:
            continue
        seen.add(normalized)
        candidates.append(path)
    return candidates


def find_git_root(path: Path, home: Path) -> Optional[Path]:
    current = path if path.is_dir() else path.parent
    while True:
        if current == current.parent:
            return None
        try:
            current.relative_to(home)
        except ValueError:
            return None
        if (current / ".git").exists():
            return current
        if current == home:
            return None
        current = current.parent


def inspect_project_root(root: Path) -> Dict[str, Any]:
    markers: List[str] = []
    toolchains = {"git"}
    for toolchain, filenames in PROJECT_TOOLCHAIN_MARKERS.items():
        for filename in filenames:
            if (root / filename).exists():
                markers.append(filename)
                toolchains.add(toolchain)
    gitattributes = root / ".gitattributes"
    if gitattributes.exists():
        try:
            text = gitattributes.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            log.debug("gitattributes read failed for %s: %s", root, exc)
            text = ""
        if "filter=lfs" in text:
            markers.append(".gitattributes:lfs")
            toolchains.add("git_lfs")
    return {
        "markers": sorted(set(markers)),
        "toolchains": sorted(toolchains),
    }


def gather_project_signals(processes: List[ProcessRecord], home: Optional[Path] = None) -> List[Dict[str, Any]]:
    home = home or Path.home()
    aggregated: Dict[str, Dict[str, Any]] = {}
    for process in processes:
        if process.family == "self":
            continue
        for candidate in extract_candidate_paths(process.args, home):
            root = find_git_root(candidate, home)
            if root is None:
                continue
            key = str(root)
            bucket = aggregated.setdefault(
                key,
                {
                    "root": root,
                    "source_pids": set(),
                    "families": set(),
                },
            )
            bucket["source_pids"].add(process.pid)
            if process.family != "other":
                bucket["families"].add(process.family)
    signals: List[ProjectSignal] = []
    for key, bucket in aggregated.items():
        inspection = inspect_project_root(bucket["root"])
        signals.append(
            ProjectSignal(
                root=key,
                toolchains=inspection["toolchains"],
                markers=inspection["markers"],
                source_process_count=len(bucket["source_pids"]),
                families=sorted(bucket["families"]),
            )
        )
    signals.sort(key=lambda item: (-item.source_process_count, item.root))
    return [signal.to_dict() for signal in signals]


def annotate_detector_findings(
    findings: List[Dict[str, Any]],
    project_signals: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    toolchain_roots: Dict[str, List[str]] = {}
    for signal in project_signals:
        for toolchain in signal.get("toolchains", []):
            toolchain_roots.setdefault(toolchain, []).append(signal["root"])
    annotated: List[Dict[str, Any]] = []
    for finding in findings:
        related_roots: List[str] = []
        for toolchain in DETECTOR_PROJECT_TOOLCHAINS.get(finding["key"], set()):
            related_roots.extend(toolchain_roots.get(toolchain, []))
        unique_roots = sorted(set(related_roots))
        item = dict(finding)
        item["active_project_roots"] = unique_roots[:5]
        item["active_project_count"] = len(unique_roots)
        guarded = bool(unique_roots)
        item["safety_state"] = "guarded_by_active_projects" if guarded else "visibility_only"
        # Smart recommendation, and gate reclaim on the active-project guard.
        if guarded:
            item["reclaimable_bytes"] = 0
        if item.get("reclaim_policy") == "model_data":
            item["recommendation"] = (
                "Review — downloaded models are expensive to refetch; prune unused ones "
                "with the tool itself (e.g. `ollama rm`, `huggingface-cli delete-cache`)."
            )
        elif guarded:
            item["recommendation"] = "Guarded — tied to an active project; left alone."
        elif item.get("reclaimable_bytes", 0) > 0:
            item["recommendation"] = "Regenerable cache — safe to clear in --mode max."
        else:
            item["recommendation"] = "Visibility only."
        annotated.append(item)
    return annotated


def project_activity_summary(project_signals: List[Dict[str, Any]]) -> Dict[str, Any]:
    toolchain_counts: Dict[str, int] = {}
    for signal in project_signals:
        for toolchain in signal.get("toolchains", []):
            toolchain_counts[toolchain] = toolchain_counts.get(toolchain, 0) + 1
    return {
        "active_project_count": len(project_signals),
        "toolchain_counts": dict(sorted(toolchain_counts.items())),
    }


def list_processes() -> List[ProcessRecord]:
    result = run_command(
        [
            "ps",
            "-axo",
            "pid=,ppid=,etime=,%cpu=,%mem=,rss=,comm=,args=",
        ],
        timeout=5,
    )
    if not result["ok"]:
        return []

    processes: List[ProcessRecord] = []
    for line in result["stdout"].splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            etime = parts[2]
            cpu_percent = float(parts[3])
            mem_percent = float(parts[4])
            rss_kb = int(parts[5])
            command = parts[6]
            args = parts[7]
        except ValueError:
            continue
        processes.append(
            ProcessRecord(
                pid=pid,
                ppid=ppid,
                etime=etime,
                elapsed_seconds=parse_elapsed_to_seconds(etime),
                cpu_percent=cpu_percent,
                mem_percent=mem_percent,
                rss_kb=rss_kb,
                command=command,
                args=args,
            )
        )
    return processes


def classify_process_role(record: ProcessRecord) -> None:
    args = record.args.lower()
    command = record.command.lower()

    if any(token in args for token in ("dreamcleanr", "analyze-system-data", "prune-system-data", "ai-system-cleanup")):
        record.family = "self"
        record.role = "self"
        return
    if any(token in args for token in ("grep", "egrep", "pgrep")) or command.endswith("/ps"):
        record.family = "self"
        record.role = "probe"
        return

    # Cross-product crashpad handlers + autoupdaters that don't belong to a
    # known AI-dev product family. Classifying these in their own family
    # keeps them eligible for stale-helper detection without misattributing
    # them to claude/codex/docker. Per issue #1 — updater + crashpad coverage.
    if (
        ("crashpad_handler" in args or "crashpad-handler" in args)
        and not any(t in args for t in ("/applications/claude.app/", "/applications/codex.app/",
                                        "anthropic.claude-code", "openai.chatgpt-", "com.openai.codex"))
    ):
        record.family = "crashpad"
        record.role = "crashpad"
        return
    if has_any_token(
        args,
        (
            "/sparkle ",
            "sparkle.app/contents",
            "softwareupdate ",
            "shipit ",
            " shipit",
            "/microsoft autoupdate/",
            "msupdate",
            "homebrew autoupdate",
            "brew autoupdate",
            "/google software update.app/",
            "googlesoftwareupdate",
        ),
    ):
        record.family = "updater"
        record.role = next(
            (role for pred, role in _UPDATER_ROLE_RULES if pred(args)),
            "generic_updater",
        )
        return

    if has_any_token(
        args,
        (
            "/applications/docker.app/contents/",
            "com.docker.backend",
            "com.docker.virtualization",
            "com.docker.vmnetd",
            "docker-sandbox daemon",
            "docker-agent.sock",
            "docker.raw",
            "com.docker.socket",
            "com.docker.build",
        ),
    ):
        record.family = "docker"
        record.role = next(
            (role for pred, role in _DOCKER_ROLE_RULES if pred(args)),
            "docker_helper",
        )
        return
    if command == "docker" or args.startswith("docker ") or " docker " in args:
        record.family = "docker"
        record.role = "docker_cli_probe" if is_docker_probe_command(args) else "docker_cli"
        return
    if command.endswith("/zsh") and "docker" in args:
        record.family = "docker"
        record.role = "shell_docker_probe" if is_docker_probe_command(args) else "shell_docker_session"
        return

    if has_any_token(
        args,
        (
            "/applications/codex.app/contents/macos/codex",
            "codex helper",
            "codex helper (renderer)",
            "/resources/codex app-server",
            "openai.chatgpt-",
            "com.openai.codex",
            # Note: crashpad_handler removed as a generic trigger here per
            # issue #1 — generic crashpads belong in the 'crashpad' family,
            # codex-bundled crashpads still match via 'codex helper' or the
            # codex.app/ paths and get role=crashpad below.
        ),
    ):
        record.family = "codex"
        record.role = next(
            (role for pred, role in _CODEX_ROLE_RULES if pred(args)),
            "codex_helper",
        )
        return

    if has_any_token(
        args,
        (
            "/applications/claude.app/contents/",
            "claudefordesktop",
            "anthropic.claude-code-",
            "/resources/native-binary/claude",
            "claude --output-format",
            "--mcp-config",
            # Note: crashpad_handler removed as a generic trigger here per
            # issue #1 — claude-bundled crashpads match via the claude.app
            # path or 'claude helper' below; generic crashpads land in
            # the 'crashpad' family.
        ),
    ):
        record.family = "claude"
        record.role = next(
            (role for pred, role in _CLAUDE_ROLE_RULES if pred(args)),
            "vscode_cli",
        )
        return


def ancestor_chain(pid: int, by_pid: Dict[int, ProcessRecord]) -> List[ProcessRecord]:
    chain: List[ProcessRecord] = []
    seen = set()
    current = by_pid.get(pid)
    while current and current.pid not in seen:
        seen.add(current.pid)
        chain.append(current)
        current = by_pid.get(current.ppid)
    return chain


# Order: more-specific brands first; `softwareupdate` is a substring shared by
# macOS softwareupdate AND GoogleSoftwareUpdate, so google must precede the generic
# match. Adding a new updater brand = one tuple entry here.
_UPDATER_ROLE_RULES: List[Tuple[Any, str]] = [
    (lambda a: "google" in a,                           "google_software_update"),
    (lambda a: "microsoft" in a or "msupdate" in a,    "msupdate"),
    (lambda a: "brew" in a or "homebrew" in a,         "brew_autoupdate"),
    (lambda a: "shipit" in a,                           "shipit"),
    (lambda a: "sparkle" in a,                          "sparkle"),
    (lambda a: "softwareupdate" in a,                   "macos_softwareupdate"),
]

# Role-assignment rule tables for each app family. Walked in order; first match wins.
# Adding a new role = one tuple here. Default role appears in classify_process_role.
# Note: "codex helper (renderer)" must precede "codex helper" (substring containment).
# Note: "claude helper (renderer)" must precede "claude helper" (substring containment).
# Note: docker "backend" must precede "backend_service" (more-specific backend guard).
_DOCKER_ROLE_RULES: List[Tuple[Any, str]] = [
    (lambda a: "com.docker.vmnetd" in a,                                                       "vmnetd"),
    (lambda a: "com.docker.virtualization" in a or "docker.raw" in a,                         "virtualization"),
    (lambda a: "com.docker.backend" in a and " services" not in a and " fork" not in a,       "backend"),
    (lambda a: "com.docker.backend services" in a,                                             "backend_service"),
    (lambda a: "docker-sandbox daemon" in a,                                                   "sandbox"),
]
_CODEX_ROLE_RULES: List[Tuple[Any, str]] = [
    (lambda a: "crashpad_handler" in a,                                                        "crashpad"),
    (lambda a: "/applications/codex.app/contents/macos/codex" in a,                           "codex_app"),
    (lambda a: "codex helper (renderer)" in a,                                                 "renderer"),
    (lambda a: "codex helper" in a,                                                            "helper"),
    (lambda a: "/resources/codex app-server" in a or "openai.chatgpt-" in a,                  "cli_service"),
    (lambda a: "sparkle" in a or "updater" in a,                                               "updater"),
]
_CLAUDE_ROLE_RULES: List[Tuple[Any, str]] = [
    (lambda a: "crashpad_handler" in a and "claude" in a,                                      "crashpad"),
    (lambda a: "/applications/claude.app/contents/macos/claude" in a,                         "claude_app"),
    (lambda a: "claude helper (renderer)" in a,                                                "renderer"),
    (lambda a: "claude helper" in a,                                                           "helper"),
    (lambda a: "shipit" in a,                                                                  "shipit"),
]

_STRONG_ROLES: Dict[str, frozenset] = {
    "docker": frozenset({"vmnetd", "backend", "backend_service", "virtualization", "sandbox", "docker_helper"}),
    "claude": frozenset({"claude_app", "vscode_cli"}),
    "codex": frozenset({"codex_app", "helper", "renderer", "cli_service"}),
    "crashpad": frozenset(),  # crashpad is never "strong" — it's always a helper
    "updater": frozenset(),   # updaters are never "strong" primary
}
_WEAK_ROLES: Dict[str, frozenset] = {
    "docker": frozenset({"docker_cli", "docker_cli_probe", "shell_docker_probe", "shell_docker_session"}),
    "claude": frozenset({"shipit", "crashpad"}),
    "codex": frozenset({"updater", "crashpad"}),
    "crashpad": frozenset({"crashpad"}),
    "updater": frozenset({"sparkle", "macos_softwareupdate", "shipit", "msupdate", "brew_autoupdate",
                           "google_software_update", "generic_updater"}),
}
_PRIMARY_ROLES: Dict[str, frozenset] = {
    "docker": frozenset({"vmnetd", "backend", "virtualization"}),
    "claude": frozenset({"claude_app", "vscode_cli"}),
    "codex": frozenset({"codex_app", "cli_service"}),
    "crashpad": frozenset(),  # crashpad is never primary
    "updater": frozenset(),   # autoupdaters are not "active primary" — they're transient
}
# Flat union used by classify_processes; derived from _PRIMARY_ROLES so both stay in sync.
_PRIMARY_ROLES_FLAT: frozenset = frozenset().union(*_PRIMARY_ROLES.values())


def summarize_family(
    family: str,
    processes: List[ProcessRecord],
    by_pid: Dict[int, ProcessRecord],
    self_pids: Iterable[int],
    docker_inventory: Optional[DockerInventory] = None,
) -> Dict[str, Any]:
    self_pid_set = set(self_pids)
    matches: List[Dict[str, Any]] = []
    ignored_matches: List[Dict[str, Any]] = []
    active_primary_pids: List[int] = []
    roles = set()

    strong_roles = _STRONG_ROLES[family]
    weak_roles = _WEAK_ROLES[family]
    primary_roles = _PRIMARY_ROLES[family]

    for record in processes:
        if record.family != family:
            continue
        if record.pid in self_pid_set or record.ppid in self_pid_set or record.role in {"self", "probe"}:
            ignored_matches.append(
                {
                    "pid": record.pid,
                    "reason": "self_match",
                    "role": record.role,
                    "args_excerpt": record.args[:180],
                }
            )
            continue
        strength = "weak"
        if record.role in strong_roles:
            strength = "strong"
        elif record.role in weak_roles:
            strength = "medium"
        matches.append(
            {
                "pid": record.pid,
                "ppid": record.ppid,
                "role": record.role,
                "strength": strength,
                "comm": record.command,
                "args_excerpt": record.args[:180],
            }
        )
        roles.add(record.role)
        if record.role in primary_roles:
            active_primary_pids.append(record.pid)

    paths_present = {}
    if family == "docker":
        paths_present["vm_data"] = PROTECTED_STATE_PATHS["docker_vm_data"].exists()
        paths_present["docker_raw"] = PROTECTED_STATE_PATHS["docker_raw"].exists()
    elif family == "claude":
        paths_present["vm_bundle"] = PROTECTED_STATE_PATHS["claude_vm_bundle"].exists()
        paths_present["support_root"] = PROTECTED_STATE_PATHS["claude_support"].exists()
    elif family == "codex":
        paths_present["support_root"] = PROTECTED_STATE_PATHS["codex_support"].exists()

    daemon_state = "n/a"
    inventory_counts: Dict[str, int] = {}
    if family == "docker" and docker_inventory is not None:
        daemon_state = docker_inventory.engine_state
        inventory_counts = dict(docker_inventory.reclaimable_summary)

    if active_primary_pids:
        state = "active"
        confidence = "high"
    elif family == "docker" and daemon_state == "reachable":
        state = "active"
        confidence = "medium"
    elif any(role in weak_roles for role in roles):
        state = "background_only" if family in {"claude", "codex"} else "cli_only"
        confidence = "medium"
    elif any(paths_present.values()):
        state = "residual_data_only"
        confidence = "medium"
    else:
        state = "inactive"
        confidence = "high"

    if family == "docker" and state == "active":
        allowed_actions = ["docker_system_prune"]
        blocked_actions = ["raw_vm_delete"]
        recommended_action = "docker_system_prune" if daemon_state == "reachable" else "protect_only"
        if active_primary_pids:
            reason = "backend, virtualization, or daemon-backed engine activity observed"
        else:
            reason = "Docker daemon responded even though no primary app process was classified"
    elif family == "docker" and state == "residual_data_only":
        allowed_actions = ["confirm_raw_vm_delete"]
        blocked_actions = []
        recommended_action = "confirm_raw_vm_delete"
        reason = "VM data exists without active engine processes"
    elif family == "docker":
        allowed_actions = []
        blocked_actions = ["raw_vm_delete"]
        recommended_action = "protect_only"
        reason = "Only CLI or background Docker evidence was observed"
    elif family == "claude" and state == "active":
        allowed_actions = []
        blocked_actions = ["prune_cache", "prune_vm"]
        recommended_action = "protect_only"
        reason = "Claude desktop or CLI integration is active"
    elif family == "claude" and state in {"inactive", "residual_data_only"}:
        allowed_actions = ["prune_cache"]
        if paths_present.get("vm_bundle"):
            allowed_actions.append("prune_vm")
        blocked_actions = []
        recommended_action = "prune_cache"
        reason = "Claude state exists without active processes"
    elif family == "codex" and state == "active":
        allowed_actions = []
        blocked_actions = ["prune_cache", "prune_support_root"]
        recommended_action = "protect_only"
        reason = "Codex desktop or app-server tree is active"
    elif family == "codex" and state == "background_only":
        allowed_actions = []
        blocked_actions = ["prune_cache", "prune_support_root"]
        recommended_action = "protect_only"
        reason = "Only updater or crash-style background Codex processes remain"
    else:
        allowed_actions = []
        blocked_actions = []
        recommended_action = "protect_only"
        reason = f"{family} is inactive or not observed"

    protected_library_caches: List[str] = []
    if family == "claude" and state in {"active", "background_only", "cli_only"}:
        protected_library_caches = CLAUDE_LIBRARY_CACHE_BASENAMES
    elif family == "codex" and state in {"active", "background_only"}:
        protected_library_caches = CODEX_LIBRARY_CACHE_BASENAMES

    return {
        "state": state,
        "daemon_state": daemon_state,
        "confidence": confidence,
        "roles": sorted(roles),
        "allowed_actions": allowed_actions,
        "blocked_actions": blocked_actions,
        "recommended_action": recommended_action,
        "reason": reason,
        "matches": matches,
        "ignored_matches": ignored_matches,
        "paths_present": paths_present,
        "protected_library_caches": protected_library_caches,
        "active_primary_pids": active_primary_pids,
        "inventory_counts": inventory_counts,
    }


# Each entry: (predicate(record, has_active_parent, state, stale_signal), classification, reason).
# reason may be a plain string or a callable with the same four-argument signature.
# Walked in order; first match wins. Forgetting to wire a new case → only the fallback changes,
# not a silent mis-classification into an existing bucket.
_CLASSIFICATION_RULES: List[Tuple[Any, str, Any]] = [
    (
        lambda r, ap, st, ss: r.role in _PRIMARY_ROLES_FLAT,
        "ACTIVE_PRIMARY",
        "primary runtime role",
    ),
    (
        lambda r, ap, st, ss: ap and st == "active",
        "ACTIVE_HELPER",
        "active parent chain",
    ),
    (
        lambda r, ap, st, ss: r.role in {"docker_cli_probe", "shell_docker_probe"} and ss,
        "STALE_CLI",
        "old docker probe chain with low activity",
    ),
    (
        lambda r, ap, st, ss: r.role in {"updater", "shipit", "crashpad"} and not ap,
        "BACKGROUND_ONLY",
        "background updater or crash handler without active root",
    ),
    (
        lambda r, ap, st, ss: r.role in {"helper", "renderer", "docker_helper", "sandbox", "backend_service"} and not ap and ss,
        "STALE_HELPER",
        "helper without active root and low activity",
    ),
    (
        lambda r, ap, st, ss: r.role in {"docker_cli", "shell_docker_session"},
        "BACKGROUND_ONLY",
        "interactive or non-probe docker CLI preserved conservatively",
    ),
    (
        lambda r, ap, st, ss: st in {"background_only", "cli_only"},
        "BACKGROUND_ONLY",
        lambda r, ap, st, ss: f"{r.family} state is {st}",
    ),
]


def classify_processes(processes: List[ProcessRecord], family_summaries: Dict[str, Dict[str, Any]]) -> None:
    by_pid = {process.pid: process for process in processes}
    active_primary_pids = {
        family: set(summary.get("active_primary_pids", []))
        for family, summary in family_summaries.items()
    }

    for record in processes:
        if record.family in {"self", "other"}:
            record.classification = "IGNORED" if record.family == "self" else "OTHER"
            continue

        family = record.family
        state = family_summaries[family]["state"]
        chain = ancestor_chain(record.ppid, by_pid)
        chain_pids = {proc.pid for proc in chain}
        has_active_parent = bool(chain_pids & active_primary_pids[family])
        stale_signal = (
            record.elapsed_seconds >= STALE_PROCESS_MIN_ELAPSED_SECONDS
            and record.cpu_percent <= STALE_PROCESS_MAX_CPU_PERCENT
        )

        for pred, cls, reason in _CLASSIFICATION_RULES:
            if pred(record, has_active_parent, state, stale_signal):
                record.classification = cls
                record.reasons.append(
                    reason(record, has_active_parent, state, stale_signal) if callable(reason) else reason
                )
                break
        else:
            record.classification = "ACTIVE_HELPER"
            record.reasons.append("conservative protection fallback")


def attach_classification_counts(processes: List[ProcessRecord], family_summaries: Dict[str, Dict[str, Any]]) -> None:
    for family in FAMILIES:
        family_processes = [process for process in processes if process.family == family]
        family_summaries[family]["process_counts"] = {
            "total": len(family_processes),
            "active_primary": sum(1 for process in family_processes if process.classification == "ACTIVE_PRIMARY"),
            "active_helper": sum(1 for process in family_processes if process.classification == "ACTIVE_HELPER"),
            "background_only": sum(1 for process in family_processes if process.classification == "BACKGROUND_ONLY"),
            "stale": sum(1 for process in family_processes if process.classification in {"STALE_CLI", "STALE_HELPER"}),
        }


def gather_storage_records(family_summaries: Dict[str, Dict[str, Any]]) -> Tuple[List[StorageRecord], List[StorageRecord], List[StorageRecord]]:
    pending: List[Tuple[str, Path, str, str, str]] = []

    def add_record(label: str, path: Path, family: str, classification: str, notes: str) -> None:
        # Defer sizing — collect candidates now, du them all in parallel below.
        if not path.exists():
            return
        pending.append((label, path, family, classification, notes))

    for label, path in SAFE_CACHE_PATHS.items():
        add_record(label, path, "system", "SAFE_CACHE", "Regenerable cache or developer artifact.")

    for key, family, classification, notes in _PROTECTED_STATE_RECORDS:
        add_record(key, PROTECTED_STATE_PATHS[key], family, classification, notes)

    library_caches = SAFE_CACHE_PATHS["library_caches"]
    for basename in CLAUDE_LIBRARY_CACHE_BASENAMES + CODEX_LIBRARY_CACHE_BASENAMES:
        path = library_caches / basename
        if path.exists():
            family = "claude" if "anthropic" in basename or "claude" in basename else "codex"
            classification = "PROTECTED_STATE" if basename in family_summaries.get(family, {}).get("protected_library_caches", []) else "SAFE_CACHE"
            add_record(f"library_cache:{basename}", path, family, classification, "Protected if the owning app family is active.")

    for dirname in CLAUDE_SUPPORT_CACHE_DIRS:
        path = PROTECTED_STATE_PATHS["claude_support"] / dirname
        if path.exists():
            classification = "SAFE_CACHE" if family_summaries["claude"]["state"] in {"inactive", "residual_data_only"} else "PROTECTED_STATE"
            add_record(f"claude_support_cache:{dirname}", path, "claude", classification, "Claude support cache directory.")

    for dirname in CODEX_SUPPORT_CACHE_DIRS:
        path = PROTECTED_STATE_PATHS["codex_support"] / dirname
        if path.exists():
            classification = "SAFE_CACHE" if family_summaries["codex"]["state"] == "inactive" else "PROTECTED_STATE"
            add_record(f"codex_support_cache:{dirname}", path, "codex", classification, "Codex support cache directory.")

    size_map = du_bytes_many([path for _, path, _, _, _ in pending])
    records: List[StorageRecord] = []
    protected: List[StorageRecord] = []
    manual: List[StorageRecord] = []
    for label, path, family, classification, notes in pending:
        record = StorageRecord(
            label=label,
            path=str(path),
            family=family,
            classification=classification,
            size_bytes=size_map.get(str(path), 0),
            notes=notes,
        )
        records.append(record)
        if classification == "PROTECTED_STATE":
            protected.append(record)
        elif classification == "REVIEW_VM":
            manual.append(record)
    return records, protected, manual


def list_docker_inventory() -> DockerInventory:
    info_result = run_command(["docker", "info", "--format", "{{json .}}"], timeout=3)
    engine_state = "reachable" if info_result["ok"] else "timed_out" if info_result["timed_out"] else "unreachable"
    inventory = DockerInventory(engine_available=info_result["ok"], engine_state=engine_state)
    if info_result["timed_out"]:
        inventory.timed_out_commands.append("docker info")
    elif info_result["ok"]:
        try:
            inventory.info = json.loads(info_result["stdout"].strip())
        except json.JSONDecodeError:
            inventory.raw_text["docker_info"] = info_result["stdout"]

    def json_lines(command: List[str], timeout: int, field: str) -> List[Dict[str, Any]]:
        result = run_command(command, timeout=timeout)
        if result["timed_out"]:
            inventory.timed_out_commands.append(" ".join(command[:3]))
            return []
        if not result["ok"]:
            log.debug("docker inventory: %s exited %s: %s", " ".join(command[:3]), result.get("returncode"), result.get("stderr", "")[:200])
            return []
        rows: List[Dict[str, Any]] = []
        for line in result["stdout"].splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                log.debug("docker inventory: non-JSON output from %s; captured in raw_text[%r]", " ".join(command[:3]), field)
                inventory.raw_text[field] = result["stdout"]
                return []
        return rows

    inventory.containers = json_lines(["docker", "ps", "-a", "--format", "{{json .}}"], 4, "containers")
    inventory.dangling_images = json_lines(
        ["docker", "image", "ls", "--filter", "dangling=true", "--format", "{{json .}}"],
        4,
        "images",
    )
    inventory.volumes = json_lines(["docker", "volume", "ls", "--format", "{{json .}}"], 4, "volumes")
    inventory.networks = json_lines(["docker", "network", "ls", "--format", "{{json .}}"], 4, "networks")
    system_df = run_command(["docker", "system", "df", "-v"], timeout=6)
    if system_df["timed_out"]:
        inventory.timed_out_commands.append("docker system df")
    elif system_df["ok"]:
        inventory.raw_text["system_df"] = system_df["stdout"]

    running_containers = 0
    exited_containers = 0
    for row in inventory.containers:
        state = str(row.get("State", "")).lower()
        status = str(row.get("Status", "")).lower()
        if state == "running" or status.startswith("up "):
            running_containers += 1
        else:
            exited_containers += 1

    inventory.reclaimable_summary = {
        "running_containers": running_containers,
        "exited_containers": exited_containers,
        "dangling_images": len(inventory.dangling_images),
        "volumes": len(inventory.volumes),
        "networks": len(inventory.networks),
    }
    return inventory


def capture_memory_state() -> Dict[str, Any]:
    """Honest macOS RAM breakdown via vm_stat (stdlib). Inactive/cached memory is
    reported but explicitly NOT counted as reclaimable — the kernel reuses it."""
    state: Dict[str, Any] = {"available": False, "total_bytes": 0}
    sysctl = run_command(["sysctl", "-n", "hw.memsize"], timeout=3)
    if sysctl["ok"]:
        try:
            state["total_bytes"] = int(sysctl["stdout"].strip())
        except ValueError as exc:
            log.debug("hw.memsize parse failed: %s", exc)
    result = run_command(["vm_stat"], timeout=3)
    if not result["ok"]:
        return state
    page_size = 4096
    pages: Dict[str, int] = {}
    for line in result["stdout"].splitlines():
        match = re.search(r"page size of (\d+) bytes", line)
        if match:
            page_size = int(match.group(1))
            continue
        key, _, value = line.partition(":")
        number = value.strip().rstrip(".")
        if number.isdigit():
            pages[key.strip()] = int(number)

    def by(key: str) -> int:
        return pages.get(key, 0) * page_size

    wired = by("Pages wired down")
    active = by("Pages active")
    compressed = by("Pages occupied by compressor")
    used = wired + active + compressed
    total = state["total_bytes"]
    state.update(
        {
            "available": True,
            "wired_bytes": wired,
            "active_bytes": active,
            "inactive_bytes": by("Pages inactive"),  # kernel-managed; not "wasted"
            "compressed_bytes": compressed,
            "free_bytes": by("Pages free") + by("Pages speculative"),
            "used_bytes": used,
            "pressure_pct": round(100.0 * used / total, 1) if total else 0.0,
        }
    )
    return state


def list_loaded_models() -> List[Dict[str, Any]]:
    """Ollama models currently resident in RAM (`ollama ps`), each reclaimable
    with `ollama stop <name>` — reversible (re-loads on next inference). Empty if
    ollama isn't installed. This is usually the single biggest RAM line item."""
    if not shutil.which("ollama"):
        return []
    result = run_command(["ollama", "ps"], timeout=4)
    if not result["ok"]:
        return []
    lines = [line for line in result["stdout"].splitlines() if line.strip()]
    if len(lines) <= 1:
        return []
    models: List[Dict[str, Any]] = []
    for line in lines[1:]:  # skip header (NAME ID SIZE PROCESSOR UNTIL)
        parts = line.split()
        if len(parts) < 3:
            continue
        size_bytes = 0
        for index, token in enumerate(parts[:-1]):
            if re.match(r"^\d+(\.\d+)?$", token) and parts[index + 1].upper() in {"B", "KB", "MB", "GB", "TB"}:
                size_bytes = parse_size_to_bytes(token + parts[index + 1])
                break
        models.append(
            {
                "name": parts[0],
                "size_bytes": size_bytes,
                "action": f"ollama stop {parts[0]}",
                "reversible": True,
            }
        )
    return models


def capture_snapshot(mode: str = "balanced") -> Dict[str, Any]:
    started_at = now_iso()
    run_id = uuid.uuid4().hex[:12]
    disk = shutil.disk_usage(str(Path.home()))
    processes = list_processes()
    for process in processes:
        classify_process_role(process)
    by_pid = {process.pid: process for process in processes}
    current_pid = os.getpid()
    docker_inventory = list_docker_inventory()
    family_summaries = {
        family: summarize_family(
            family,
            processes,
            by_pid,
            {current_pid, os.getppid()},
            docker_inventory=docker_inventory if family == "docker" else None,
        )
        for family in FAMILIES
    }
    classify_processes(processes, family_summaries)
    attach_classification_counts(processes, family_summaries)
    storage_records, protected_items, manual_review_items = gather_storage_records(family_summaries)
    project_signals = gather_project_signals(processes)
    detector_findings = annotate_detector_findings(gather_detector_findings(), project_signals)
    project_summary = project_activity_summary(project_signals)
    memory_state = capture_memory_state()
    loaded_models = list_loaded_models()

    return {
        "run_id": run_id,
        "memory_state": memory_state,
        "loaded_models": loaded_models,
        "started_at": started_at,
        "finished_at": now_iso(),
        "mode": mode,
        "host_disk_total_bytes": disk.total,
        "host_disk_used_bytes": disk.used,
        "host_disk_free_bytes": disk.free,
        "processes": [process.to_dict() for process in processes],
        "process_summary": family_summaries,
        "storage_records": [record.to_dict() for record in storage_records],
        "detector_findings": detector_findings,
        "project_signals": project_signals,
        "project_summary": project_summary,
        "protected_items": [record.to_dict() for record in protected_items],
        "manual_review_items": [record.to_dict() for record in manual_review_items],
        "docker_inventory": docker_inventory.to_dict(),
    }


def protected_library_cache_basenames(snapshot: Dict[str, Any]) -> List[str]:
    protected: List[str] = []
    for family in ("claude", "codex"):
        protected.extend(snapshot["process_summary"][family].get("protected_library_caches", []))
    return sorted(set(protected))


def family_summary_from_actions(
    snapshot: Dict[str, Any],
    actions: List[CleanupAction],
) -> Dict[str, Dict[str, Any]]:
    summary: Dict[str, Dict[str, Any]] = {}
    for family in ("docker", "claude", "codex", "system"):
        family_actions = [action for action in actions if action.family == family]
        process_summary = snapshot.get("process_summary", {}).get(family, {})
        summary[family] = {
            "state": process_summary.get("state", "n/a"),
            "recommended_action": process_summary.get("recommended_action", "protect_only"),
            "process_counts": process_summary.get("process_counts", {}),
            "inventory_counts": process_summary.get("inventory_counts", {}),
            "actions": len(family_actions),
            "bytes_reclaimed": sum(action.bytes_reclaimed for action in family_actions),
            "results": {
                result: sum(1 for action in family_actions if action.result == result)
                for result in {"planned", "deleted", "blocked", "kept", "skipped", "missing", "failed", "terminated"}
            },
        }
    return summary


def _path_overlaps_any(candidate: Path, planned: Iterable[str]) -> bool:
    """True if candidate equals, contains, or is contained by any planned path —
    so two cleanup actions can't target overlapping trees (double-count/missing)."""
    for planned_str in planned:
        other = Path(planned_str)
        if candidate == other or other in candidate.parents or candidate in other.parents:
            return True
    return False


def plan_cleanup(snapshot: Dict[str, Any], mode: str = "balanced") -> List[CleanupAction]:
    """Plan cleanup actions for the requested tier.

    Tiers (cleaning power is never removed — only re-characterized by tier):

    * ``safe``     — previews the standard tier without deleting anything. Every
                     action is marked ``apply_allowed=False`` so ``--apply`` is a
                     no-op guarantee.
    * ``balanced`` — the default. Standard, low-blast-radius reclaim: regenerable
                     developer/tool caches, Docker prune, and stale-process trim.
    * ``max``      — aggressive. Everything ``balanced`` does PLUS the broad
                     ``~/Library/Caches`` sweep and inactive app support caches.

    The wholesale ``~/Library/Caches`` sweep lived in ``balanced`` (and even ran
    in ``safe``); it is now ``max``-only so the default and the unattended
    scheduled run stay fast but conservative.
    """
    actions: List[CleanupAction] = []
    preview_only = mode == "safe"
    applies = not preview_only

    processes = [ProcessRecord(**item) for item in snapshot["processes"]]
    for process in processes:
        if process.classification not in {"STALE_CLI", "STALE_HELPER"}:
            continue
        actions.append(
            CleanupAction(
                target=str(process.pid),
                target_type="process",
                family=process.family,
                classification=process.classification,
                result="planned",
                bytes_reclaimed=process.rss_kb * 1024,
                reason=(
                    "Would terminate stale helper or CLI probe process; preview only in safe mode."
                    if preview_only
                    else "Stale helper or CLI probe process with low activity and no active parent chain."
                ),
                details={
                    "pid": process.pid,
                    "args": process.args,
                    "elapsed_seconds": process.elapsed_seconds,
                    "apply_allowed": applies,
                },
            )
        )

    def safe_delete_action(label: str, path: Path, family: str, reason: str, apply_allowed: bool = True) -> None:
        actions.append(
            CleanupAction(
                target=str(path),
                target_type="path",
                family=family,
                classification="SAFE_CACHE",
                result="planned",
                bytes_reclaimed=du_bytes(path),
                reason=reason,
                details={"label": label, "apply_allowed": apply_allowed},
            )
        )

    # Standard tier — regenerable developer/tool caches (re-download on demand).
    # Present in balanced and max; previewed (never deleted) in safe.
    for key, reason in _STANDARD_TIER_CACHES:
        safe_delete_action(key, SAFE_CACHE_PATHS[key], "system", reason, apply_allowed=applies)

    process_summary = snapshot["process_summary"]
    if process_summary["docker"]["recommended_action"] == "docker_system_prune":
        actions.append(
            CleanupAction(
                target="docker_system_prune",
                target_type="docker",
                family="docker",
                classification="SAFE_CACHE",
                result="planned",
                bytes_reclaimed=0,
                reason="Prune stopped containers, dangling images, and build cache via Docker daemon.",
                details={
                    "apply_allowed": applies,
                    "inventory_counts": process_summary["docker"].get("inventory_counts", {}),
                },
            )
        )

    # Aggressive tier (max only) — broad caches with a wider blast radius.
    if mode == "max":
        safe_delete_action(
            "library_caches",
            SAFE_CACHE_PATHS["library_caches"],
            "system",
            "Remove all unprotected ~/Library/Caches entries (aggressive; max mode only).",
        )
        claude_state = process_summary["claude"]["state"]
        codex_state = process_summary["codex"]["state"]
        if claude_state in {"inactive", "residual_data_only"}:
            for dirname in CLAUDE_SUPPORT_CACHE_DIRS:
                path = PROTECTED_STATE_PATHS["claude_support"] / dirname
                safe_delete_action(f"claude_support_cache:{dirname}", path, "claude", "Claude support cache while inactive.")
        if codex_state == "inactive":
            for dirname in CODEX_SUPPORT_CACHE_DIRS:
                path = PROTECTED_STATE_PATHS["codex_support"] / dirname
                safe_delete_action(f"codex_support_cache:{dirname}", path, "codex", "Codex support cache while inactive.")

        # Smart reclaim: stale, regenerable, unguarded detector caches that live
        # outside ~/Library/Caches. Model data is never auto-deleted (review only).
        planned_paths = {action.target for action in actions if action.target_type == "path"}
        for finding in snapshot.get("detector_findings", []):
            if finding.get("reclaim_policy") != "regenerable":
                continue
            if finding.get("safety_state") == "guarded_by_active_projects":
                continue
            touched = finding.get("last_touched_days")
            if touched is None or touched < STALE_DETECTOR_DAYS:
                continue
            for observed in finding.get("observed_paths", []):
                if observed.get("label") not in RECLAIMABLE_CACHE_LABELS:
                    continue
                candidate = observed.get("path", "")
                if not candidate or _path_overlaps_any(Path(candidate), planned_paths):
                    continue
                safe_delete_action(
                    f"{finding['key']}:{observed['label']}",
                    Path(candidate),
                    "system",
                    f"Stale regenerable {finding['key']} cache (last touched {touched}d ago).",
                )
                planned_paths.add(candidate)

        # Memory reclaim: unload RAM-resident Ollama models (reversible — re-loads
        # on next inference). Aggressive tier + confirm; never deletes the model.
        for model in snapshot.get("loaded_models", []):
            actions.append(
                CleanupAction(
                    target=model["name"],
                    target_type="memory",
                    family="ollama",
                    classification="LOADED_MODEL",
                    result="planned",
                    bytes_reclaimed=int(model.get("size_bytes", 0)),
                    reason="Unload idle Ollama model from RAM (reversible — re-loads on next use).",
                    details={
                        "apply_allowed": True,
                        "action": model.get("action", f"ollama stop {model['name']}"),
                        "reversible": True,
                    },
                )
            )

    return actions


def reclaim_ceiling(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """The maximum reclaimable right now as a sum of NAMED, actionable sources —
    never an unattributed aggregate. RAM = stale-terminable processes + loaded
    Ollama models; disk = everything a max-mode plan would clear. Inactive/cached
    memory is deliberately excluded (kernel-managed, not 'wasted')."""
    ram_sources: List[Dict[str, Any]] = []
    for proc in snapshot.get("processes", []):
        if proc.get("classification") in {"STALE_CLI", "STALE_HELPER"}:
            ram_sources.append(
                {
                    "source": f"idle {proc.get('family', 'tool')} process (pid {proc.get('pid')})",
                    "bytes": int(proc.get("rss_kb", 0)) * 1024,
                    "action": "terminate",
                    "reversible": False,
                }
            )
    for model in snapshot.get("loaded_models", []):
        ram_sources.append(
            {
                "source": f"Ollama model '{model['name']}' resident in RAM",
                "bytes": int(model.get("size_bytes", 0)),
                "action": model.get("action", "ollama stop"),
                "reversible": True,
            }
        )
    # Disk from already-measured snapshot data — no second du pass, no re-plan.
    disk_sources: List[Dict[str, Any]] = []
    for record in snapshot.get("storage_records", []):
        label = record.get("label", "")
        # Skip per-basename children — the whole "library_caches" record covers them.
        if record.get("classification") != "SAFE_CACHE" or label.startswith("library_cache:"):
            continue
        size = record.get("size_bytes", 0)
        if size > 0:
            disk_sources.append({"source": label, "bytes": size, "action": "trash/delete", "reversible": False})
    for finding in snapshot.get("detector_findings", []):
        reclaimable = finding.get("reclaimable_bytes", 0)
        if reclaimable > 0 and finding.get("safety_state") != "guarded_by_active_projects":
            disk_sources.append(
                {"source": f"{finding.get('key')} cache", "bytes": reclaimable, "action": "trash/delete", "reversible": False}
            )
    ram_sources.sort(key=lambda item: item["bytes"], reverse=True)
    disk_sources.sort(key=lambda item: item["bytes"], reverse=True)
    return {
        "ram_bytes": sum(item["bytes"] for item in ram_sources),
        "disk_bytes": sum(item["bytes"] for item in disk_sources),
        "ram_sources": ram_sources[:8],
        "disk_sources": disk_sources[:8],
    }


def _trash_dir() -> Path:
    return Path.home() / ".Trash"


def trash_path(path: Path) -> Optional[Path]:
    """Move a path into the macOS Trash (restorable via Finder). On the same
    volume this is a fast rename, not a copy. Returns the destination or None."""
    trash_dir = _trash_dir()
    try:
        trash_dir.mkdir(exist_ok=True)
    except OSError as exc:
        log.warning("Trash mkdir failed for %s: %s", trash_dir, exc)
        return None
    dest = trash_dir / path.name
    if dest.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        dest = trash_dir / f"{path.name}.{stamp}-{uuid.uuid4().hex[:6]}"
    shutil.move(str(path), str(dest))
    return dest


def path_delete(path: Path, trash: bool = False) -> None:
    # Remove a symlink itself rather than following it — never traverse out of
    # the intended tree (and avoid shutil.rmtree raising on a symlinked dir).
    if path.is_symlink():
        if trash:
            trash_path(path)
        else:
            path.unlink(missing_ok=True)
        return
    if not path.exists():
        return
    if trash:
        trash_path(path)
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def prune_history_files(output_dir: Path, keep: int = DEFAULT_RETENTION_COUNT) -> List[str]:
    removed: List[str] = []
    if keep < 1 or not output_dir.exists():
        return removed
    for pattern in TIMESTAMPED_REPORT_GLOBS:
        matches = sorted(output_dir.glob(pattern), key=lambda item: item.stat().st_mtime, reverse=True)
        for path in matches[keep:]:
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return removed


def prune_rotated_logs(output_dir: Path, keep: int = DEFAULT_LOG_RETENTION_COUNT) -> List[str]:
    removed: List[str] = []
    if keep < 0 or not output_dir.exists():
        return removed
    for stem in ("launchd.stdout.log", "launchd.stderr.log"):
        matches = sorted(output_dir.glob(f"{stem}.*"), key=lambda item: item.stat().st_mtime, reverse=True)
        for path in matches[keep:]:
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return removed


def remove_unprotected_library_caches(protected_basenames: List[str], trash: bool = False) -> int:
    cache_root = SAFE_CACHE_PATHS["library_caches"]
    if not cache_root.exists():
        return 0
    reclaimed = 0
    for child in cache_root.iterdir():
        if child.name in protected_basenames:
            continue
        reclaimed += du_bytes(child)
        path_delete(child, trash=trash)
    return reclaimed


def terminate_process(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    time.sleep(0.4)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    time.sleep(0.2)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def process_args(pid: int) -> Optional[str]:
    """Current argument string for a live PID, or None if it no longer exists.

    Distinguishes "PID gone" (ps exits 0, stdout empty) from "ps failed for
    other reasons" (non-zero exit). When ps fails — permissions, timeout,
    command-not-found — we raise rather than return None, because the
    caller's interpretation of None is "process exited," which would lead
    apply_actions() to wrongly record a 'terminated' result for a process
    we never actually terminated (Codex P1 review on PR #30).
    """
    result = run_command(["ps", "-p", str(pid), "-o", "args="], timeout=3)
    if not result["ok"]:
        # ps -p <pid> returns exit code 1 when the PID doesn't exist —
        # that's the only "ok=False" we treat as "gone." Anything else
        # (timeout, error message in stderr) we surface so the caller can
        # decide not to record termination.
        if result.get("returncode") == 1 and not result.get("stderr", "").strip():
            return None
        raise RuntimeError(f"ps -p {pid} failed: {result.get('stderr', '?')[:200]}")
    text = result["stdout"].strip()
    return text or None


def process_family(pid: int) -> Optional[str]:
    """Re-classify a live PID's family now, to guard against PID reuse.

    Returns None if the PID no longer exists.
    """
    args = process_args(pid)
    if args is None:
        return None
    record = ProcessRecord(
        pid=pid, ppid=0, etime="", elapsed_seconds=0,
        cpu_percent=0.0, mem_percent=0.0, rss_kb=0, command="", args=args,
    )
    classify_process_role(record)
    return record.family


def apply_actions(
    snapshot: Dict[str, Any],
    actions: List[CleanupAction],
    dry_run: bool,
    trash: bool = False,
) -> List[CleanupAction]:
    protected_caches = protected_library_cache_basenames(snapshot)
    applied: List[CleanupAction] = []
    for action in actions:
        realized = CleanupAction(**asdict(action))
        if dry_run:
            realized.result = "planned"
            applied.append(realized)
            continue

        try:
            if not action.details.get("apply_allowed", True):
                realized.result = "kept"
                realized.reason = "This action is preview-only in safe mode."
                applied.append(realized)
                continue
            if action.target_type == "process":
                pid = int(action.target)
                # Guard against PID reuse between scan and apply: confirm the PID
                # still belongs to the family we classified before sending a signal.
                try:
                    current_family = process_family(pid)
                except RuntimeError as e:
                    # ps lookup failed for a non-"process-gone" reason — don't
                    # claim termination on what we can't observe.
                    realized.result = "blocked"
                    realized.reason = f"Could not verify process state via ps: {e}"
                    applied.append(realized)
                    continue
                if current_family is None:
                    realized.result = "terminated"
                    realized.reason = "Process already exited before apply."
                elif current_family != action.family:
                    realized.result = "blocked"
                    realized.reason = (
                        f"PID {pid} now classifies as '{current_family}', not "
                        f"'{action.family}' — likely reused; not terminated."
                    )
                else:
                    success = terminate_process(pid)
                    realized.result = "terminated" if success else "blocked"
                    if not success:
                        realized.reason = "Process could not be terminated safely."
            elif action.target_type == "path":
                path = Path(action.target)
                if action.target.endswith("Library/Caches"):
                    realized.bytes_reclaimed = remove_unprotected_library_caches(protected_caches, trash=trash)
                    realized.result = "deleted"
                elif path.exists():
                    realized.bytes_reclaimed = du_bytes(path)
                    path_delete(path, trash=trash)
                    realized.result = "deleted"
                else:
                    realized.result = "missing"
                if trash and realized.result == "deleted":
                    realized.details["trashed"] = True
            elif action.target_type == "memory":
                command = str(action.details.get("action", "")).split()
                if not command:
                    realized.result = "skipped"
                else:
                    outcome = run_command(command, timeout=10)
                    realized.result = "unloaded" if outcome["ok"] else "blocked"
                    if not outcome["ok"]:
                        realized.reason = "Could not unload from RAM."
            elif action.target_type == "docker":
                if snapshot["process_summary"]["docker"]["recommended_action"] != "docker_system_prune":
                    realized.result = "blocked"
                    realized.reason = "Docker daemon state did not allow safe prune."
                else:
                    for command in (
                        ["docker", "container", "prune", "-f"],
                        ["docker", "image", "prune", "-f"],
                        ["docker", "builder", "prune", "-f"],
                    ):
                        run_command(command, timeout=10)
                    realized.result = "deleted"
            else:
                realized.result = "skipped"
        except Exception as exc:  # pragma: no cover - defensive fallback
            log.exception("apply_actions: unexpected error on %s target %r", action.target_type, action.target)
            realized.result = "failed"
            realized.reason = f"{action.reason} ({exc})"
        applied.append(realized)
    return applied


def build_cleanup_report(
    before_snapshot: Dict[str, Any],
    after_snapshot: Dict[str, Any],
    actions: List[CleanupAction],
    mode: str,
    dry_run: bool,
) -> CleanupReport:
    storage_before = before_snapshot["host_disk_used_bytes"]
    storage_after = after_snapshot["host_disk_used_bytes"]
    # Disk reclamation only counts actions that ACTUALLY freed disk on this
    # filesystem. Excludes:
    #   - blocked / failed / skipped / missing / kept / planned (didn't happen)
    #   - trashed paths (still occupy disk under ~/.Trash until emptied)
    # Per PR #30 review (Gemini HIGH + Codex P2 on core.py:1642/1669).
    storage_reclaimed = sum(
        action.bytes_reclaimed
        for action in actions
        if action.target_type in {"path", "docker"}
        and action.result == "deleted"
        and not action.details.get("trashed", False)
    )

    memory_before = sum(item["rss_kb"] for item in before_snapshot["processes"]) / 1024.0
    # RAM reclamation only counts actions that ACTUALLY unloaded RAM:
    #   - process: result == 'terminated' (NOT planned/blocked/failed/kept)
    #   - memory:  result == 'unloaded'    (NOT skipped/blocked)
    memory_reclaimed = sum(
        action.bytes_reclaimed
        for action in actions
        if (action.target_type == "process" and action.result == "terminated")
        or (action.target_type == "memory" and action.result == "unloaded")
    ) / (1024.0 * 1024.0)
    memory_after = max(0.0, memory_before - memory_reclaimed)

    # planned counts toward "would do" stats only in dry_run; otherwise only
    # actually-completed actions count toward trim/prune.
    success_results_disk = {"deleted"}
    success_results_proc = {"terminated"}
    if dry_run:
        success_results_disk = success_results_disk | {"planned"}
        success_results_proc = success_results_proc | {"planned"}
    processes_trimmed = sum(
        1 for action in actions
        if action.target_type == "process" and action.result in success_results_proc
    )
    objects_pruned = sum(
        1 for action in actions
        if action.target_type != "process" and action.result in success_results_disk
    )

    return CleanupReport(
        run_id=before_snapshot["run_id"],
        started_at=before_snapshot["started_at"],
        finished_at=after_snapshot["finished_at"],
        mode=mode,
        dry_run=dry_run,
        storage_before_bytes=storage_before,
        storage_after_bytes=storage_after,
        storage_reclaimed_bytes=storage_reclaimed,
        memory_before_estimate_mb=round(memory_before, 2),
        memory_after_estimate_mb=round(memory_after, 2),
        memory_reclaimed_estimate_mb=round(memory_reclaimed, 2),
        processes_scanned=len(before_snapshot["processes"]),
        processes_trimmed=processes_trimmed,
        objects_pruned=objects_pruned,
        protected_items=before_snapshot["protected_items"],
        manual_review_items=before_snapshot["manual_review_items"],
        family_summaries=family_summary_from_actions(before_snapshot, actions),
        actions=actions,
        snapshot=before_snapshot,
    )


def default_report_dir() -> Path:
    REPORT_ROOT.mkdir(parents=True, exist_ok=True)
    return REPORT_ROOT
