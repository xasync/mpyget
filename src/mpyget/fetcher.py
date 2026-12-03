import hashlib
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

from mpyget import __version__

DEFAULT_INDEX = "https://micropython.org"
MIP_API_PATH = "/pi/v2"
MPY_SOURCE_TAG = "py"
MAX_WORKERS = 8
MAX_RETRIES = 3

def _normalize_index_url(raw_url: str) -> str:
    """Ensure the index URL always ends with the standard /pi/v2 endpoint."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned.endswith(MIP_API_PATH):
        cleaned = f"{cleaned}{MIP_API_PATH}"
    return cleaned


class MpyGetError(Exception):
    """Custom exception for package retrieval and validation errors."""


@dataclass(frozen=True)
class DownloadTask:
    url: str
    rel_path: str
    expected_sha256: str | None = None


def get_mpyget_home() -> Path:
    """Return the root user directory (~/.mpyget) for cache, state, and config."""
    return Path.home() / ".mpyget"


def get_default_cache_dir() -> Path:
    """Return the default global cache directory (~/.mpyget/cache)."""
    return get_mpyget_home() / "cache"


def get_config_file() -> Path:
    """Return the global configuration file path (~/.mpyget/config.toml)."""
    return get_mpyget_home() / "config.toml"


def load_config() -> dict:
    """Load user settings from ~/.mpyget/config.toml if present."""
    cfg_path = get_config_file()
    if not cfg_path.is_file():
        return {}
    try:
        return tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


class PackageFetcher:
    def __init__(
        self,
        target_dir: Path,
        index_url: str | None = None,
        github_proxy: str | None = None,
        workers: int = MAX_WORKERS,
        use_cache: bool = True,
        cache_dir: Path | None = None,
    ):
        cfg = load_config()
        self.target_dir = target_dir.resolve()
        raw_index = index_url or cfg.get("index_url") or DEFAULT_INDEX
        self.index_url = _normalize_index_url(raw_index)

        raw_proxy = github_proxy if github_proxy is not None else cfg.get("github_proxy", "")
        self.github_proxy = raw_proxy.strip().rstrip("/") + "/" if raw_proxy.strip() else ""

        self.workers = workers
        self.use_cache = use_cache
        self.cache_dir = (cache_dir or get_default_cache_dir()).resolve()
        self._lock = threading.Lock()
        self._visited: set[tuple[str, str]] = set()
        self._tasks: dict[str, DownloadTask] = {}
        self._resolved_meta: dict[str, dict] = {}
        self.downloaded_count = 0
        self.cached_count = 0
        self.removed_count = 0

    def _apply_proxy(self, url: str) -> str:
        """Prepend GitHub mirror proxy if configured and target is GitHub."""
        if self.github_proxy and "githubusercontent.com" in url and not url.startswith(self.github_proxy):
            return f"{self.github_proxy}{url}"
        return url

    def install_many(self, pkg_specs: list[str]) -> None:
        self._resolve_all(pkg_specs, is_root=True)
        if not self._tasks:
            return

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = [pool.submit(self._execute_download, task) for task in self._tasks.values()]
            for fut in as_completed(futures):
                fut.result()

        state = self.load_project_state()
        for pkg_name, meta in self._resolved_meta.items():
            existing = state["packages"].get(pkg_name, {})
            is_direct = meta["direct"] or existing.get("direct", False)
            state["packages"][pkg_name] = {
                "version": meta["version"],
                "source": meta["source"],
                "direct": is_direct,
                "files": sorted(set(meta["files"])),
            }
        self._save_project_state(state)

    def uninstall_many(self, pkg_specs: list[str], include_deps: bool = False) -> None:
        """Remove package files via local state, falling back to remote manifest for untracked files."""
        state = self.load_project_state()
        packages = state.get("packages", {})

        to_remove: set[str] = set()
        untracked_specs: list[str] = []

        for spec in pkg_specs:
            pkg_name = spec.rsplit("@", 1)[0] if ("@" in spec and not spec.startswith("github:")) else spec
            if pkg_name in packages:
                to_remove.add(pkg_name)
            else:
                untracked_specs.append(spec)

        if include_deps:
            for pkg_name, meta in list(packages.items()):
                if not meta.get("direct", True):
                    to_remove.add(pkg_name)

        protected_files: set[str] = set()
        for pkg_name, meta in packages.items():
            if pkg_name not in to_remove:
                protected_files.update(meta.get("files", []))

        candidate_files: set[str] = set()
        for pkg_name in to_remove:
            candidate_files.update(packages[pkg_name].get("files", []))
            del packages[pkg_name]

        # Fallback: resolve manifest for untracked/legacy files in ./lib
        if untracked_specs:
            self._tasks.clear()
            self._visited.clear()
            self._resolve_all(untracked_specs, is_root=True)
            for rel_path in self._tasks:
                if (self.target_dir / rel_path).is_file():
                    candidate_files.add(rel_path)

        if not candidate_files and untracked_specs:
            raise MpyGetError(f"Package(s) not found in state or {self.target_dir}: {', '.join(untracked_specs)}")

        for rel_path in sorted(candidate_files - protected_files):
            dest = self._safe_dest_path(rel_path)
            if dest.is_file():
                dest.unlink()
                self.removed_count += 1
                print(f"  - {self._format_display_path(dest)}")
                self._cleanup_empty_parents(dest.parent)

        self._save_project_state(state)


    def _cleanup_empty_parents(self, directory: Path) -> None:
        """Remove empty parent directories up to target_dir."""
        curr = directory
        while curr != self.target_dir and self.target_dir in curr.parents:
            try:
                if not any(curr.iterdir()):
                    curr.rmdir()
                    curr = curr.parent
                else:
                    break
            except OSError:
                break

    def _resolve_all(self, pkg_specs: list[str], is_root: bool = True) -> None:
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = [pool.submit(self._resolve_pkg, spec, "latest", is_root) for spec in pkg_specs]
            for fut in as_completed(futures):
                fut.result()

    def _resolve_pkg(self, pkg_spec: str, version: str, is_root: bool) -> None:
        if "@" in pkg_spec and not pkg_spec.startswith("github:"):
            pkg_spec, version = pkg_spec.rsplit("@", 1)

        state_key = (pkg_spec, version)
        with self._lock:
            if state_key in self._visited:
                if is_root and pkg_spec in self._resolved_meta:
                    self._resolved_meta[pkg_spec]["direct"] = True
                return
            self._visited.add(state_key)

        if pkg_spec.startswith("github:"):
            self._resolve_github(pkg_spec, version, is_root)
        else:
            self._resolve_official(pkg_spec, version, is_root)

    def _fetch_bytes(self, url: str) -> bytes:
        """Fetch raw bytes from URL with exponential backoff retry."""
        target_url = self._apply_proxy(url)
        last_err: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                req = urllib.request.Request(
                    target_url,
                    headers={"User-Agent": f"mpyget/{__version__}"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500 and e.code != 429:
                    raise MpyGetError(f"HTTP {e.code} when fetching {target_url}") from e
                last_err = e
            except Exception as e:
                last_err = e

            if attempt < MAX_RETRIES:
                time.sleep(0.3 * (2 ** (attempt - 1)))

        raise MpyGetError(f"Failed after {MAX_RETRIES} retries fetching {target_url}: {last_err}")

    def _fetch_json(self, url: str) -> dict:
        raw = self._fetch_bytes(url)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise MpyGetError(f"Invalid JSON manifest from {url}") from e

    def _add_task(self, task: DownloadTask) -> None:
        with self._lock:
            self._tasks[task.rel_path] = task
    def _record_meta(self, pkg_name: str, version: str, source: str, is_root: bool, files: list[str]) -> None:
        with self._lock:
            existing = self._resolved_meta.get(pkg_name)
            self._resolved_meta[pkg_name] = {
                "version": version,
                "source": source,
                "direct": is_root or (existing["direct"] if existing else False),
                "files": files,
            }

    def _resolve_official(self, pkg_name: str, version: str, is_root: bool) -> None:
        print(f"Resolving {pkg_name} ({version})...")
        manifest_url = f"{self.index_url}/package/{MPY_SOURCE_TAG}/{pkg_name}/{version}.json"
        data = self._fetch_json(manifest_url)

        deps = data.get("deps", [])
        if deps:
            with ThreadPoolExecutor(max_workers=min(len(deps), self.workers)) as pool:
                dep_futures = [pool.submit(self._resolve_pkg, d_name, d_ver, False) for d_name, d_ver in deps]
                for fut in as_completed(dep_futures):
                    fut.result()

        pkg_files: list[str] = []
        for rel_path, file_hash in data.get("hashes", []):
            file_url = f"{self.index_url}/file/{file_hash[:2]}/{file_hash}"
            self._add_task(DownloadTask(url=file_url, rel_path=rel_path, expected_sha256=file_hash))
            pkg_files.append(rel_path)

        self._record_meta(pkg_name, version, "official", is_root, pkg_files)

    def _resolve_github(self, pkg_spec: str, branch: str, is_root: bool) -> None:
        path_part = pkg_spec[len("github:") :]
        if "@" in path_part:
            path_part, branch = path_part.rsplit("@", 1)
        elif branch == "latest":
            branch = "HEAD"

        parts = path_part.strip("/").split("/")
        if len(parts) < 2:
            raise MpyGetError(f"Invalid GitHub specification: {pkg_spec}")

        org, repo = parts[0], parts[1]
        sub_dir = "/".join(parts[2:])
        raw_repo_root = f"https://githubusercontent.com{org}/{repo}/{branch}"
        manifest_dir = f"{raw_repo_root}/{sub_dir}" if sub_dir else raw_repo_root

        print(f"Resolving github:{path_part} ({branch})...")
        data = self._fetch_json(f"{manifest_dir}/package.json")

        deps = data.get("deps", [])
        if deps:
            with ThreadPoolExecutor(max_workers=min(len(deps), self.workers)) as pool:
                dep_futures = [pool.submit(self._resolve_pkg, d_name, d_ver, False) for d_name, d_ver in deps]
                for fut in as_completed(dep_futures):
                    fut.result()

        pkg_files: list[str] = []
        for target_rel, src_url in data.get("urls", []):
            if src_url.startswith("github:"):
                sub_repo = src_url[len("github:") :].lstrip("/")
                src_url = f"https://githubusercontent.com{sub_repo}"
            elif not src_url.startswith(("http://", "https://")):
                src_url = f"{manifest_dir}/{src_url.lstrip('/')}"
            self._add_task(DownloadTask(url=src_url, rel_path=target_rel))
            pkg_files.append(target_rel)

        self._record_meta(f"github:{path_part}", branch, "github", is_root, pkg_files)

    def _safe_dest_path(self, rel_path: str) -> Path:
        dest = (self.target_dir / rel_path).resolve()
        if self.target_dir not in dest.parents and dest != self.target_dir:
            raise MpyGetError(f"Unsafe target path detected: {rel_path}")
        return dest

    def _format_display_path(self, dest: Path) -> str:
        try:
            return dest.relative_to(Path.cwd()).as_posix()
        except ValueError:
            return dest.as_posix()

    def _atomic_write(self, dest: Path, content: bytes) -> None:
        """Write bytes atomically via a temporary file to prevent partial corruption."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp_mpyget_")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            tmp_path.replace(dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def _get_cache_file(self, task: DownloadTask) -> Path:
        key = task.expected_sha256 or hashlib.sha256(task.url.encode("utf-8")).hexdigest()
        return self.cache_dir / "blobs" / key[:2] / key

    def _execute_download(self, task: DownloadTask) -> None:
        dest = self._safe_dest_path(task.rel_path)
        display_path = self._format_display_path(dest)

        # 1. Check local target hash
        if self.use_cache and task.expected_sha256 and dest.is_file():
            if hashlib.sha256(dest.read_bytes()).hexdigest().startswith(task.expected_sha256):
                with self._lock:
                    self.cached_count += 1
                print(f"  = {display_path} (local ok)")
                return

        # 2. Check global cache (~/.mpyget/cache)
        cache_file = self._get_cache_file(task)
        if self.use_cache and cache_file.is_file():
            cached_bytes = cache_file.read_bytes()
            if not task.expected_sha256 or hashlib.sha256(cached_bytes).hexdigest().startswith(task.expected_sha256):
                self._atomic_write(dest, cached_bytes)
                with self._lock:
                    self.cached_count += 1
                print(f"  = {display_path} (global cache)")
                return

        # 3. Fetch from remote and save to both global cache and target
        content = self._fetch_bytes(task.url)
        if task.expected_sha256:
            actual_hash = hashlib.sha256(content).hexdigest()
            if not actual_hash.startswith(task.expected_sha256):
                raise MpyGetError(
                    f"Checksum mismatch for {task.rel_path}: expected {task.expected_sha256[:12]}..., got {actual_hash[:12]}..."
                )

        if self.use_cache:
            self._atomic_write(cache_file, content)
        self._atomic_write(dest, content)

        with self._lock:
            self.downloaded_count += 1
        print(f"  + {display_path}")

    def _get_state_file(self) -> Path:
        """Return ~/.mpyget/state/<project_name>_<hash>.json mapped to target_dir."""
        project_dir = self.target_dir.parent if self.target_dir.name == "lib" else self.target_dir
        raw_name = project_dir.name or "default"
        safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in raw_name)
        short_hash = hashlib.sha256(str(self.target_dir).encode("utf-8")).hexdigest()[:8]
        return get_mpyget_home() / "state" / f"{safe_name}_{short_hash}.json"

    def load_project_state(self) -> dict:
        """Load project state and reconcile tracked files against actual disk contents."""
        state_file = self._get_state_file()
        if not state_file.is_file():
            return {"target": str(self.target_dir), "packages": {}}
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            return {"target": str(self.target_dir), "packages": {}}

        packages = state.get("packages", {})
        dirty = False
        stale_pkgs = []
        for pkg_name, meta in packages.items():
            existing_files = [f for f in meta.get("files", []) if (self.target_dir / f).is_file()]
            if len(existing_files) != len(meta.get("files", [])):
                meta["files"] = existing_files
                dirty = True
            if not existing_files:
                stale_pkgs.append(pkg_name)

        for pkg_name in stale_pkgs:
            del packages[pkg_name]
            dirty = True

        if dirty:
            self._save_project_state(state)
        return state

    def _save_project_state(self, state: dict) -> None:
        state_file = self._get_state_file()
        if not state.get("packages"):
            if state_file.exists():
                state_file.unlink(missing_ok=True)
            return
        self._atomic_write(state_file, json.dumps(state, indent=2).encode("utf-8"))

    def scan_unmanaged_files(self, state: dict) -> list[str]:
        """Scan target_dir for files not owned by any tracked package."""
        if not self.target_dir.exists():
            return []
        tracked: set[str] = set()
        for meta in state.get("packages", {}).values():
            tracked.update(meta.get("files", []))

        all_disk_files = {
            p.relative_to(self.target_dir).as_posix()
            for p in self.target_dir.rglob("*")
            if p.is_file() and not p.name.startswith(".tmp_mpyget_")
        }
        return sorted(all_disk_files - tracked)
