#!/usr/bin/env python3
"""Auto-discover, synchronize, and prefetch Arch binary packages and README tables from self-describing PKGBUILDs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Literal, TypeVar
import urllib.error
import urllib.parse
import urllib.request

PACKAGES_DIR = Path("packages")
SRCDEST_DIR = PACKAGES_DIR / ".srcdest"
BY_URL_DIR = SRCDEST_DIR / ".by-url"
REPO_DIR = PACKAGES_DIR / "repo"
README_FILES = (Path("README.md"), Path("README_zh.md"))

DEFAULT_REPO = "AsabaLazy/aur-aslz"
DOCKER_IMAGE = "archlinux:base-devel"
HTTP_TIMEOUT = 45
READ_CHUNK = 1024 * 1024  # 1 MiB
HASH_CHUNK = 4 * 1024 * 1024  # 4 MiB
RANGE_MIN_SIZE = 8 * 1024 * 1024  # 8 MiB
RANGE_CHUNK_TARGET = 8 * 1024 * 1024  # 8 MiB per parallel stream
RANGE_MAX_WORKERS = 12
RETRY_ATTEMPTS = 3
RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
USER_AGENT = "aur-aslz-sync/4.0"
REQUIRED_DB_ASSETS = frozenset({"aslz.db", "aslz.db.tar.gz", "aslz.files", "aslz.files.tar.gz"})

GH_RELEASE_URL_RE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/releases/download/[^/]+/(.+)$")
GH_ARCHIVE_URL_RE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/archive/[0-9a-f]{40}\.tar\.gz$")
GH_RAW_COMMIT_URL_RE = re.compile(r"^https://raw\.githubusercontent\.com/([^/]+/[^/]+)/[0-9a-f]{40}/(.+)$")
ASSET_VER_TOKEN_RE = re.compile(
    r"v?\d+\.\d+[0-9A-Za-z._-]*?(?=[._-](?:linux|amd64|x86_64|x64)|\.(?:deb|tar\.|AppImage|zip))"
)
MANIFEST_BUILD_RE = re.compile(r"/[0-9.]+-([0-9]+)/")
YAML_VERSION_RE = re.compile(r"^version:\s*(.+)", re.MULTILINE)
INI_VERSION_RE = re.compile(r"^(?:version|UPSTREAM_VERSION)\s*=\s*(.+)", re.MULTILINE)
PINNED_SHA256_RE = re.compile(r'^(?:BIN|XDB)_SHA256="([0-9a-f]{64})"', re.MULTILINE)
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
PKG_ASSET_RE = re.compile(r"^(.+)-[^-]+-[^-]+-[^-]+\.pkg\.tar\.zst$")
README_TABLE_RE = re.compile(r"(^\| :--- \| :--- \|\n)(?:\|.*\n)+", re.MULTILINE)
REPO_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VAR_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=([^\n#]+)", re.MULTILINE)
TOKEN_RE = re.compile(r"""'[^']*'|"[^"]*"|\S+""")

T = TypeVar("T")
Status = Literal["OK", "UPDATE", "SKIP", "ERROR"]


@dataclass(frozen=True, slots=True)
class GithubReleaseSpec:
    name: str
    upstream: str
    asset_pattern: str


@dataclass(frozen=True, slots=True)
class FeedReleaseSpec:
    name: str
    feed_url: str
    manifest_url: str | None
    download_tpl: str
    overlay_repo: str | None = None
    overlay_path: str | None = None


@dataclass(frozen=True, slots=True)
class ManifestReleaseSpec:
    name: str
    manifest_url: str
    download_tpl: str


@dataclass(frozen=True, slots=True)
class CommitHybridSpec:
    name: str
    upstream: str
    companion_urls: tuple[str, ...]
    version_regex: str | None = None
    version_ini_path: str | None = None


type PackageSpec = GithubReleaseSpec | FeedReleaseSpec | ManifestReleaseSpec | CommitHybridSpec


@dataclass(frozen=True, slots=True)
class SyncResult:
    name: str
    status: Status
    detail: str

    @property
    def updated(self) -> bool:
        return self.status == "UPDATE"

    @property
    def failed(self) -> bool:
        return self.status == "ERROR"


@dataclass(frozen=True, slots=True)
class PendingUpdate:
    pb: Pkgbuild
    kind: Literal["github", "feed", "manifest", "commit_hybrid"]
    planned_ver: str
    planned_rel: str
    detail: str
    # Fields used during Phase 2 finalization
    url: str = ""
    overlay_url: str | None = None
    build: str | None = None
    hans_commit: str | None = None
    rebuild: bool = False
    commit: str | None = None
    corever: str | None = None
    companion_sums: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RepoState:
    drift: bool
    build_pkgs: list[str]
    obsolete_assets: list[str]
    removed_pkgs: list[str]
    missing_db: bool


@dataclass(slots=True)
class GitHubBatch:
    releases: dict[str, dict[str, Any] | None]
    overlays: dict[tuple[str, str], str | None]
    repo_assets: set[str] | None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization header when redirecting to a different host (e.g., GitHub -> Azure/S3 CDN)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = urllib.parse.urlsplit(req.full_url).hostname
            new_host = urllib.parse.urlsplit(new_req.full_url).hostname
            if old_host != new_host:
                new_req.remove_header("Authorization")
                new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


_OPENER = urllib.request.build_opener(_SafeRedirectHandler)

_cache_lock = threading.Lock()
_cache_values: dict[str, Any] = {}
_cache_inflight: dict[str, threading.Lock] = {}


def once(key: str, compute: Callable[[], T]) -> T:
    """Execute `compute` at most once per `key`, coalescing concurrent callers."""
    with _cache_lock:
        if key in _cache_values:
            return _cache_values[key]
        key_lock = _cache_inflight.setdefault(key, threading.Lock())

    with key_lock:
        with _cache_lock:
            if key in _cache_values:
                return _cache_values[key]
        try:
            value = compute()
        except Exception:
            with _cache_lock:
                _cache_inflight.pop(key, None)
            raise
        with _cache_lock:
            _cache_values[key] = value
            _cache_inflight.pop(key, None)
        return value


def github_token() -> str | None:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or None


def request_headers(url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    token = github_token()
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    if extra:
        headers.update(extra)
    return headers


def with_retries(fn: Callable[[], T], attempts: int = RETRY_ATTEMPTS) -> T:
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in RETRYABLE_HTTP_CODES or attempt + 1 >= attempts:
                raise
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            last_exc = exc
            if attempt + 1 >= attempts:
                raise
        time.sleep(0.5 * (2**attempt))
    assert last_exc is not None
    raise last_exc


def fetch_bytes(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> bytes:
    def _do() -> bytes:
        req = urllib.request.Request(url, data=data, headers=request_headers(url, headers))
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.read()

    return with_retries(_do)


def fetch_text(url: str) -> str:
    return once(f"text:{url}", lambda: fetch_bytes(url).decode("utf-8"))


def fetch_json(url: str) -> Any:
    return once(f"json:{url}", lambda: json.loads(fetch_bytes(url).decode("utf-8")))


def _hash_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _probe_url(url: str) -> tuple[str, int | None, bool]:
    """Return (final_url, content_length, supports_ranges) via HEAD with GET Range 0-0 fallback."""
    try:
        req = urllib.request.Request(url, method="HEAD", headers=request_headers(url))
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            final_url = resp.geturl()
            raw_len = resp.headers.get("Content-Length")
            content_len = int(raw_len) if raw_len and raw_len.isdigit() else None
            accept_ranges = (resp.headers.get("Accept-Ranges") or "").lower()
            if content_len is not None and "bytes" in accept_ranges:
                return final_url, content_len, True
    except Exception:
        pass

    try:
        req = urllib.request.Request(url, headers=request_headers(url, {"Range": "bytes=0-0"}))
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            final_url = resp.geturl()
            cr = resp.headers.get("Content-Range") or ""
            m = re.match(r"bytes\s+0-0/(\d+)", cr)
            if getattr(resp, "status", 200) == 206 and m:
                return final_url, int(m.group(1)), True
    except Exception:
        pass

    return url, None, False


def _download_single_stream(url: str, tmp_path: Path) -> str:
    def _do() -> str:
        req = urllib.request.Request(url, headers=request_headers(url))
        digest = hashlib.sha256()
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp, tmp_path.open("wb") as out:
            expected_raw = resp.headers.get("Content-Length")
            expected = int(expected_raw) if expected_raw and expected_raw.isdigit() else None
            written = 0
            while chunk := resp.read(READ_CHUNK):
                out.write(chunk)
                digest.update(chunk)
                written += len(chunk)
            if expected is not None and written != expected:
                raise OSError(f"truncated download: got {written} of {expected} bytes")
        return digest.hexdigest()

    return with_retries(_do)


def _download_ranged(final_url: str, total_size: int, tmp_path: Path) -> str:
    workers = min(RANGE_MAX_WORKERS, max(2, total_size // RANGE_CHUNK_TARGET))
    part_size = (total_size + workers - 1) // workers
    ranges = [
        (start, min(start + part_size - 1, total_size - 1))
        for start in range(0, total_size, part_size)
    ]

    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fd, total_size)

        def _fetch_part(start: int, end: int) -> None:
            expected = end - start + 1

            def _do() -> None:
                req = urllib.request.Request(
                    final_url,
                    headers=request_headers(final_url, {"Range": f"bytes={start}-{end}"}),
                )
                with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
                    if getattr(resp, "status", 200) != 206:
                        raise RuntimeError(f"range request returned HTTP {getattr(resp, 'status', '?')}")
                    pos = start
                    while chunk := resp.read(READ_CHUNK):
                        os.pwrite(fd, chunk, pos)
                        pos += len(chunk)
                    if pos - start != expected:
                        raise OSError(f"short range read: {pos - start} != {expected}")

            with_retries(_do)

        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            futs = [pool.submit(_fetch_part, s, e) for s, e in ranges]
            for fut in futs:
                fut.result()
    finally:
        os.close(fd)

    return _hash_file_sha256(tmp_path)


def download_url_cached(url: str) -> tuple[Path, str]:
    """Download `url` at most once into BY_URL_DIR using parallel ranged HTTP when supported.

    Returns (cached_path, sha256_hex).
    """

    def _download() -> tuple[Path, str]:
        BY_URL_DIR.mkdir(parents=True, exist_ok=True)
        url_key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        final_path = BY_URL_DIR / url_key
        tmp_path = BY_URL_DIR / f".tmp-{url_key}-{os.getpid()}-{threading.get_ident()}"

        try:
            final_url, total_size, supports_ranges = _probe_url(url)
            sha256: str | None = None
            if supports_ranges and total_size is not None and total_size >= RANGE_MIN_SIZE:
                try:
                    sha256 = _download_ranged(final_url, total_size, tmp_path)
                except Exception:
                    sha256 = None
            if sha256 is None:
                sha256 = _download_single_stream(url, tmp_path)
            os.replace(tmp_path, final_path)
            return final_path, sha256
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    return once(f"dl:{url}", _download)


def link_into_srcdest(cached_path: Path, local_name: str) -> Path:
    """Expose a downloaded file inside SRCDEST_DIR under `local_name` via hardlink (zero-copy)."""
    SRCDEST_DIR.mkdir(parents=True, exist_ok=True)
    dest = SRCDEST_DIR / local_name
    if dest.exists():
        try:
            if os.path.samefile(cached_path, dest):
                return dest
        except OSError:
            pass
    tmp = SRCDEST_DIR / f".link-{os.getpid()}-{threading.get_ident()}-{local_name}"
    try:
        try:
            os.link(cached_path, tmp)
        except OSError:
            shutil.copy2(cached_path, tmp)
        os.replace(tmp, dest)
        return dest
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def download_to_path(url: str, dest: Path) -> None:
    """Download `url` directly to `dest` atomically (using parallel ranged HTTP for large files)."""
    cached, _ = download_url_cached(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".tmp-{os.getpid()}-{threading.get_ident()}-{dest.name}"
    try:
        try:
            os.link(cached, tmp)
        except OSError:
            shutil.copy2(cached, tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def sha256_url(url: str) -> str:
    _, digest = download_url_cached(url)
    return digest


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version))


class Pkgbuild:
    def __init__(self, pkg_name: str) -> None:
        self.name = pkg_name
        self.dir = PACKAGES_DIR / pkg_name
        self.path = self.dir / "PKGBUILD"
        self.srcinfo_path = self.dir / ".SRCINFO"
        self.text = self.path.read_text(encoding="utf-8") if self.path.is_file() else ""

    @property
    def exists(self) -> bool:
        return bool(self.text)

    def get(self, key: str) -> str | None:
        m = re.search(rf"^{re.escape(key)}=(.+)", self.text, re.MULTILINE)
        return m.group(1).strip().strip("'\"") if m else None

    def _simple_vars(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for m in VAR_ASSIGN_RE.finditer(self.text):
            key, raw_val = m.group(1), m.group(2).strip()
            if raw_val.startswith("("):
                continue
            values[key] = raw_val.strip("'\"")
        return values

    def _expand_token(self, token: str, vars_map: dict[str, str]) -> str:
        if token.startswith("'") and token.endswith("'"):
            return token[1:-1]
        inner = token[1:-1] if token.startswith('"') and token.endswith('"') else token
        # Resolve up to 2 passes for nested refs like ${url}/...
        for _ in range(2):
            changed = False
            for k, v in vars_map.items():
                for pat in (f"${{{k}}}", f"${k}"):
                    if pat in inner:
                        inner = inner.replace(pat, v)
                        changed = True
            if not changed:
                break
        return inner

    def source_entries(self) -> list[tuple[str, str]]:
        """Return list of (makepkg_local_filename, remote_url) from source_x86_64 in PKGBUILD."""
        m = re.search(r"source_x86_64=\(([^)]*)\)", self.text, re.DOTALL)
        if not m:
            return []
        vars_map = self._simple_vars()
        out: list[tuple[str, str]] = []
        for raw_tok in TOKEN_RE.findall(m.group(1)):
            expanded = self._expand_token(raw_tok, vars_map)
            if "::" in expanded:
                local_name, target = expanded.split("::", 1)
            else:
                target = expanded
                local_name = urllib.parse.unquote(target.rsplit("/", 1)[-1])
            if target.startswith(("https://", "http://")):
                out.append((local_name, target))
        return out

    def source_urls(self) -> list[str]:
        return [url for _, url in self.source_entries()]

    def set_var(self, key: str, value: str) -> None:
        self.text = re.sub(rf"^{re.escape(key)}=.*", f"{key}={value}", self.text, count=1, flags=re.MULTILINE)

    def next_pkgrel(self, version: str, *, bump_pkgrel: bool = False) -> str:
        same_ver = self.get("pkgver") == version
        cur_rel = int(self.get("pkgrel") or "1")
        next_rel = cur_rel + 1 if bump_pkgrel else (cur_rel if same_ver else 1)
        return str(next_rel)

    def set_version(self, version: str, *, bump_pkgrel: bool = False) -> None:
        next_rel = self.next_pkgrel(version, bump_pkgrel=bump_pkgrel)
        self.set_var("pkgver", version)
        self.set_var("pkgrel", next_rel)

    def set_url(self, url: str) -> None:
        def _replace_block(m: re.Match[str]) -> str:
            block = m.group(0)
            updated, n = re.subn(r'(::https?://)[^\s\'")]+', rf"\g<1>{url}", block, count=1)
            if n:
                return updated
            return re.sub(r'(https?://|\$\{url\}|\$url)[^\s\'")]+', url, block, count=1)

        self.text = re.sub(r"source_x86_64=\([^)]*\)", _replace_block, self.text, count=1, flags=re.DOTALL)

    def set_primary_sum(self, sha256: str) -> None:
        self.text = re.sub(
            r"""(sha256sums_x86_64=\(\s*['"])[^'"]+""",
            rf"\g<1>{sha256}",
            self.text,
            count=1,
        )

    def set_all_sums(self, *sums: str) -> None:
        joined = "\n  ".join(f"'{s}'" for s in sums)
        self.text = re.sub(r"sha256sums_x86_64=\([^)]*\)", f"sha256sums_x86_64=(\n  {joined}\n)", self.text, count=1)

    def save(self) -> None:
        tmp = self.path.with_suffix(".PKGBUILD.tmp")
        tmp.write_text(self.text, encoding="utf-8")
        tmp.replace(self.path)


def derive_asset_pattern(filename: str) -> str:
    m = ASSET_VER_TOKEN_RE.search(filename)
    if not m:
        return f"^{re.escape(filename)}$"
    return f"^{re.escape(filename[: m.start()])}.*{re.escape(filename[m.end() :])}$"


def discover_package(pb: Pkgbuild) -> PackageSpec | None:
    if pb.get("_sync_skip") == "true":
        return None
    urls = pb.source_urls()
    if not urls:
        return None

    primary = urls[0]
    cur_ver = pb.get("pkgver") or ""

    if feed_url := pb.get("_feed_url"):
        cur_build = pb.get("_build") or ""
        tpl = primary.replace(f"{cur_ver}-{cur_build}", "{version}-{build}", 1)
        overlay_repo = overlay_path = None
        for u in urls[1:]:
            if raw_m := GH_RAW_COMMIT_URL_RE.match(u):
                overlay_repo, overlay_path = raw_m.group(1), raw_m.group(2)
                break
        return FeedReleaseSpec(pb.name, feed_url, pb.get("_manifest_url"), tpl, overlay_repo, overlay_path)

    if manifest_url := pb.get("_manifest_url"):
        tpl = primary.replace(cur_ver, "{version}", 1)
        return ManifestReleaseSpec(pb.name, manifest_url, tpl)

    if arch_m := GH_ARCHIVE_URL_RE.match(primary):
        return CommitHybridSpec(
            pb.name,
            arch_m.group(1),
            tuple(urls[1:]),
            pb.get("_version_regex"),
            pb.get("_version_ini"),
        )

    if gh_m := GH_RELEASE_URL_RE.match(primary):
        pattern = pb.get("_asset_pattern") or derive_asset_pattern(gh_m.group(2))
        return GithubReleaseSpec(pb.name, gh_m.group(1), pattern)

    return None


def discover_packages() -> list[tuple[Pkgbuild, PackageSpec]]:
    if not PACKAGES_DIR.is_dir():
        return []
    discovered: list[tuple[Pkgbuild, PackageSpec]] = []
    for pkg_dir in sorted(PACKAGES_DIR.iterdir()):
        if pkg_dir.name in {"repo", ".srcdest"} or not (pkg_dir / "PKGBUILD").is_file():
            continue
        pb = Pkgbuild(pkg_dir.name)
        if spec := discover_package(pb):
            discovered.append((pb, spec))
    return discovered


def sync_readmes(entries: list[tuple[Pkgbuild, PackageSpec]], repo: str) -> bool:
    rows: list[str] = []
    for pb, spec in entries:
        pkgname = pb.get("pkgname") or pb.name
        if isinstance(spec, (GithubReleaseSpec, CommitHybridSpec)):
            link = f"https://github.com/{spec.upstream}"
        else:
            link = pb.get("url") or f"https://github.com/{repo}/tree/main/packages/{pb.name}"
        rows.append(f"| [`{pkgname}`]({link}) | `sudo pacman -S {pkgname}` |")

    if not rows:
        return False

    table_body = "\n".join(rows) + "\n"
    changed = False
    for path in README_FILES:
        if not path.is_file():
            continue
        original = path.read_text(encoding="utf-8")
        updated = README_TABLE_RE.sub(rf"\1{table_body}", original, count=1)
        if updated != original:
            path.write_text(updated, encoding="utf-8")
            changed = True
    return changed


def _split_repo(repo: str) -> tuple[str, str] | None:
    parts = repo.split("/")
    if len(parts) == 2 and REPO_SEG_RE.fullmatch(parts[0]) and REPO_SEG_RE.fullmatch(parts[1]):
        return parts[0], parts[1]
    return None


def batch_fetch_github(
    repo: str,
    entries: list[tuple[Pkgbuild, PackageSpec]],
) -> GitHubBatch:
    """Fetch all GitHub latest releases (with asset digests), overlay commits, and repo release assets in 1 GraphQL call."""
    empty = GitHubBatch(releases={}, overlays={}, repo_assets=None)
    if not github_token():
        return empty

    gh_upstreams = sorted({spec.upstream for _, spec in entries if isinstance(spec, GithubReleaseSpec)})
    overlay_targets = sorted(
        {
            (spec.overlay_repo, spec.overlay_path)
            for _, spec in entries
            if isinstance(spec, FeedReleaseSpec) and spec.overlay_repo and spec.overlay_path
        }
    )

    fields: list[str] = []
    rel_aliases: dict[str, str] = {}
    for idx, up in enumerate(gh_upstreams):
        if pair := _split_repo(up):
            alias = f"gh_{idx}"
            rel_aliases[alias] = up
            owner, name = pair
            fields.append(
                f'{alias}: repository(owner: "{owner}", name: "{name}") {{ '
                f"latestRelease {{ tagName releaseAssets(first: 100) {{ pageInfo {{ hasNextPage }} "
                f"nodes {{ name downloadUrl digest }} }} }} }}"
            )

    ov_aliases: dict[str, tuple[str, str]] = {}
    for idx, (ov_repo, ov_path) in enumerate(overlay_targets):
        if pair := _split_repo(ov_repo):
            alias = f"ov_{idx}"
            ov_aliases[alias] = (ov_repo, ov_path)
            owner, name = pair
            path_lit = json.dumps(ov_path)
            fields.append(
                f'{alias}: repository(owner: "{owner}", name: "{name}") {{ '
                f"defaultBranchRef {{ target {{ ... on Commit {{ "
                f"history(first: 1, path: {path_lit}) {{ nodes {{ oid }} }} }} }} }} }}"
            )

    has_self = False
    if pair := _split_repo(repo):
        owner, name = pair
        has_self = True
        fields.append(
            f'selfRepo: repository(owner: "{owner}", name: "{name}") {{ '
            f'release(tagName: "repo") {{ releaseAssets(first: 100) {{ pageInfo {{ hasNextPage }} '
            f"nodes {{ name }} }} }} }}"
        )

    if not fields:
        return empty

    query = "query { " + " ".join(fields) + " }"
    try:
        payload = json.dumps({"query": query}).encode("utf-8")
        raw = fetch_bytes(
            "https://api.github.com/graphql",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        resp = json.loads(raw.decode("utf-8"))
        data = resp.get("data") or {}
    except Exception as exc:
        print(f"Warning: GitHub GraphQL batch failed ({exc}); falling back to REST API", file=sys.stderr)
        return empty

    releases: dict[str, dict[str, Any] | None] = {}
    for alias, up in rel_aliases.items():
        node = data.get(alias)
        if not isinstance(node, dict):
            continue
        latest = node.get("latestRelease")
        if latest is None:
            releases[up] = None
            continue
        assets_conn = latest.get("releaseAssets") or {}
        if (assets_conn.get("pageInfo") or {}).get("hasNextPage"):
            continue  # Let REST fallback paginate/handle >100 assets
        releases[up] = {
            "tag_name": latest.get("tagName") or "",
            "assets": [
                {
                    "name": a.get("name") or "",
                    "browser_download_url": a.get("downloadUrl") or "",
                    "digest": a.get("digest") or "",
                }
                for a in (assets_conn.get("nodes") or [])
                if isinstance(a, dict)
            ],
        }

    overlays: dict[tuple[str, str], str | None] = {}
    for alias, key in ov_aliases.items():
        node = data.get(alias)
        if not isinstance(node, dict):
            continue
        branch = node.get("defaultBranchRef") or {}
        target = branch.get("target") or {}
        nodes = (target.get("history") or {}).get("nodes") or []
        if nodes and isinstance(nodes[0], dict) and nodes[0].get("oid"):
            overlays[key] = str(nodes[0]["oid"])

    repo_assets: set[str] | None = None
    if has_self and "selfRepo" in data and isinstance(data["selfRepo"], dict):
        rel = data["selfRepo"].get("release")
        if rel is None:
            repo_assets = set()
        else:
            assets_conn = rel.get("releaseAssets") or {}
            if not (assets_conn.get("pageInfo") or {}).get("hasNextPage"):
                repo_assets = {
                    str(a["name"])
                    for a in (assets_conn.get("nodes") or [])
                    if isinstance(a, dict) and a.get("name")
                }

    return GitHubBatch(releases=releases, overlays=overlays, repo_assets=repo_assets)


def get_release_assets_rest(repo: str) -> set[str]:
    try:
        data = fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/repo")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return set()
        print(f"Warning: failed to query repo release assets: {exc}", file=sys.stderr)
        return set()
    except Exception as exc:
        print(f"Warning: failed to query repo release assets: {exc}", file=sys.stderr)
        return set()
    return {str(a["name"]) for a in (data.get("assets") or []) if isinstance(a, dict) and a.get("name")}


def resolve_feed_release(feed_url: str, manifest_url: str | None) -> tuple[str, str]:
    def _probe() -> tuple[str, str]:
        candidates: list[tuple[str, str]] = []

        def _from_feed() -> tuple[str, str] | None:
            try:
                feed = fetch_json(feed_url)
                entry = feed[0] if isinstance(feed, list) else feed["versions"][0]
                ver, bld = str(entry.get("version", "")).strip(), str(entry.get("execution_id", "")).strip()
                return (ver, bld) if ver and bld else None
            except Exception:
                return None

        def _from_manifest() -> tuple[str, str] | None:
            if not manifest_url:
                return None
            try:
                manifest = fetch_text(manifest_url)
                ver_m, bld_m = YAML_VERSION_RE.search(manifest), MANIFEST_BUILD_RE.search(manifest)
                return (ver_m.group(1).strip(), bld_m.group(1)) if ver_m and bld_m else None
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_from_feed)
            f2 = pool.submit(_from_manifest)
            for item in (f1.result(), f2.result()):
                if item:
                    candidates.append(item)

        if not candidates:
            raise RuntimeError(f"unable to resolve release from {feed_url}")
        return max(candidates, key=lambda item: version_key(item[0]))

    return once(f"feed:{feed_url}:{manifest_url}", _probe)


def resolve_overlay_commit(repo: str, path: str, batch: GitHubBatch) -> str:
    if cached := batch.overlays.get((repo, path)):
        return cached

    def _probe() -> str:
        encoded_path = urllib.parse.quote(path, safe="/")
        commits = fetch_json(f"https://api.github.com/repos/{repo}/commits?path={encoded_path}&per_page=1")
        if isinstance(commits, list) and commits:
            return str(commits[0]["sha"])
        raise RuntimeError(f"path {path!r} not found in {repo} commit history")

    return once(f"overlay:{repo}:{path}", _probe)


def resolve_github_sha256_fast(asset: dict[str, Any], upstream: str, tag: str) -> str | None:
    """Resolve SHA-256 without downloading the binary asset (GraphQL/REST digest or SHA256SUMS)."""
    digest = str(asset.get("digest") or "")
    if digest.startswith("sha256:"):
        hex_digest = digest.removeprefix("sha256:").lower()
        if SHA256_HEX_RE.fullmatch(hex_digest):
            return hex_digest

    name = str(asset["name"])
    try:
        for line in fetch_text(f"https://github.com/{upstream}/releases/download/{tag}/SHA256SUMS").splitlines():
            parts = line.strip().split()
            if len(parts) >= 2:
                candidate_sha = parts[0].lower()
                candidate_name = parts[1].lstrip("*")
                if (candidate_name == name or os.path.basename(candidate_name) == name) and SHA256_HEX_RE.fullmatch(
                    candidate_sha
                ):
                    return candidate_sha
    except Exception:
        pass
    return None


def plan_github(pkg: GithubReleaseSpec, pb: Pkgbuild, force: bool, batch: GitHubBatch) -> SyncResult | PendingUpdate:
    if pkg.upstream in batch.releases:
        data = batch.releases[pkg.upstream]
    else:
        data = fetch_json(f"https://api.github.com/repos/{pkg.upstream}/releases/latest")

    tag = str(data.get("tag_name", "")) if isinstance(data, dict) else ""
    if not tag:
        return SyncResult(pkg.name, "SKIP", "no upstream release tag")

    version = tag.lstrip("v")
    cur_ver = pb.get("pkgver")
    if not force and cur_ver == version:
        return SyncResult(pkg.name, "OK", tag)

    asset = next(
        (a for a in (data.get("assets") or []) if re.search(pkg.asset_pattern, str(a["name"]), re.IGNORECASE)),
        None,
    )
    if not asset:
        raise RuntimeError(f"no asset matching {pkg.asset_pattern} in {tag}")

    url = str(asset["browser_download_url"])
    fast_sha = resolve_github_sha256_fast(asset, pkg.upstream, tag)
    if fast_sha:
        pb.set_version(version)
        pb.set_primary_sum(fast_sha)
        pb.set_url(url)
        pb.save()
        return SyncResult(pkg.name, "UPDATE", f"{cur_ver} -> {tag}")

    return PendingUpdate(
        pb=pb,
        kind="github",
        planned_ver=version,
        planned_rel=pb.next_pkgrel(version),
        detail=f"{cur_ver} -> {tag}",
        url=url,
    )


def plan_feed(pkg: FeedReleaseSpec, pb: Pkgbuild, force: bool, batch: GitHubBatch) -> SyncResult | PendingUpdate:
    version, build = resolve_feed_release(pkg.feed_url, pkg.manifest_url)
    cur_ver = pb.get("pkgver")
    if cur_ver and version_key(version) < version_key(cur_ver):
        return SyncResult(pkg.name, "SKIP", f"upstream {version} < {cur_ver}")

    hans_commit = (
        resolve_overlay_commit(pkg.overlay_repo, pkg.overlay_path, batch)
        if pkg.overlay_repo and pkg.overlay_path
        else None
    )
    overlay_changed = bool(hans_commit and pb.get("_hans_commit") != hans_commit)
    rebuild = cur_ver == version and (pb.get("_build") != build or overlay_changed)

    if not force and cur_ver == version and not rebuild:
        return SyncResult(pkg.name, "OK", f"{version} ({build})")

    url = pkg.download_tpl.format(version=version, build=build)
    overlay_url = (
        f"https://raw.githubusercontent.com/{pkg.overlay_repo}/{hans_commit}/{pkg.overlay_path}"
        if hans_commit and pkg.overlay_repo and pkg.overlay_path
        else None
    )
    return PendingUpdate(
        pb=pb,
        kind="feed",
        planned_ver=version,
        planned_rel=pb.next_pkgrel(version, bump_pkgrel=rebuild),
        detail=f"{cur_ver} -> {version} ({build})",
        url=url,
        overlay_url=overlay_url,
        build=build,
        hans_commit=hans_commit,
        rebuild=rebuild,
    )


def plan_manifest(pkg: ManifestReleaseSpec, pb: Pkgbuild, force: bool) -> SyncResult | PendingUpdate:
    m = YAML_VERSION_RE.search(fetch_text(pkg.manifest_url))
    if not m:
        raise RuntimeError(f"version missing in {pkg.manifest_url}")

    version = m.group(1).strip()
    cur_ver = pb.get("pkgver")
    if not force and cur_ver == version:
        return SyncResult(pkg.name, "OK", version)

    url = pkg.download_tpl.format(version=version)
    return PendingUpdate(
        pb=pb,
        kind="manifest",
        planned_ver=version,
        planned_rel=pb.next_pkgrel(version),
        detail=f"{cur_ver} -> {version}",
        url=url,
    )


def plan_commit_hybrid(pkg: CommitHybridSpec, pb: Pkgbuild, force: bool) -> SyncResult | PendingUpdate:
    if pb.get("_corever"):
        commit = str(fetch_json(f"https://api.github.com/repos/{pkg.upstream}/commits/main")["sha"])
        raw_base = f"https://raw.githubusercontent.com/{pkg.upstream}/{commit}"
        ini_path = pkg.version_ini_path or "Cargo.toml"

        def _fetch_core_ini() -> str:
            for candidate in ("assets/leigod/config/acc_version.ini", "opt/leigod/config/acc_version.ini"):
                try:
                    return fetch_text(f"{raw_base}/{candidate}")
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:
                        raise
            raise RuntimeError("acc_version.ini not found")

        with ThreadPoolExecutor(max_workers=3) as pool:
            ver_fut = pool.submit(fetch_text, f"{raw_base}/{ini_path}")
            core_fut = pool.submit(_fetch_core_ini)
            inst_fut = pool.submit(fetch_text, f"{raw_base}/install.sh")
            ver_m = INI_VERSION_RE.search(ver_fut.result())
            core_m = INI_VERSION_RE.search(core_fut.result())
            companion_sums = tuple(PINNED_SHA256_RE.findall(inst_fut.result()))

        if not ver_m or not core_m or len(companion_sums) != len(pkg.companion_urls):
            raise RuntimeError(f"incomplete metadata at {pkg.upstream}@{commit[:7]}")
        version = ver_m.group(1).strip().strip("'\"")
        corever = core_m.group(1).strip().strip("'\"")
        core_changed = pb.get("_corever") != corever
    else:
        with ThreadPoolExecutor(max_workers=1 + len(pkg.companion_urls)) as pool:
            commit_fut = pool.submit(fetch_json, f"https://api.github.com/repos/{pkg.upstream}/commits/main")
            first_bin_fut = (
                pool.submit(fetch_bytes, pkg.companion_urls[0])
                if pkg.companion_urls and pkg.version_regex
                else None
            )
            stream_urls = pkg.companion_urls[1:] if first_bin_fut else pkg.companion_urls
            stream_futs = [pool.submit(sha256_url, u) for u in stream_urls]

            commit = str(commit_fut.result()["sha"])
            first_bytes = first_bin_fut.result() if first_bin_fut else b""
            companion_sums = tuple(
                ([hashlib.sha256(first_bytes).hexdigest()] if first_bin_fut else [])
                + [f.result() for f in stream_futs]
            )

        ver_m = re.search(pkg.version_regex.encode("ascii"), first_bytes) if pkg.version_regex and first_bytes else None
        if ver_m:
            version = ver_m.group(1).decode("ascii")
        elif pkg.version_ini_path:
            ini = fetch_text(f"https://raw.githubusercontent.com/{pkg.upstream}/{commit}/{pkg.version_ini_path}")
            ini_m = INI_VERSION_RE.search(ini)
            if not ini_m:
                raise RuntimeError(f"version missing in {pkg.version_ini_path}")
            version = ini_m.group(1).strip().strip("'\"")
        else:
            version = pb.get("pkgver") or "0.0.0"
        corever = None
        core_changed = False

    cur_ver = pb.get("pkgver")
    sums_changed = any(s not in pb.text for s in companion_sums)
    rebuild = cur_ver == version and (pb.get("_commit") != commit or core_changed or sums_changed)

    if not force and cur_ver == version and not rebuild:
        return SyncResult(pkg.name, "OK", f"{version} ({commit[:7]})")

    return PendingUpdate(
        pb=pb,
        kind="commit_hybrid",
        planned_ver=version,
        planned_rel=pb.next_pkgrel(version, bump_pkgrel=rebuild),
        detail=f"{version} ({commit[:7]})",
        url=f"https://github.com/{pkg.upstream}/archive/{commit}.tar.gz",
        rebuild=rebuild,
        commit=commit,
        corever=corever,
        companion_sums=companion_sums,
    )


def plan_entry(entry: tuple[Pkgbuild, PackageSpec], force: bool, batch: GitHubBatch) -> SyncResult | PendingUpdate:
    pb, spec = entry
    try:
        match spec:
            case GithubReleaseSpec():
                return plan_github(spec, pb, force, batch)
            case FeedReleaseSpec():
                return plan_feed(spec, pb, force, batch)
            case ManifestReleaseSpec():
                return plan_manifest(spec, pb, force)
            case CommitHybridSpec():
                return plan_commit_hybrid(spec, pb, force)
    except Exception as exc:
        return SyncResult(pb.name, "ERROR", str(exc))


def finalize_pending(item: PendingUpdate) -> SyncResult:
    """Download required artifact(s) into SRCDEST cache, compute SHA-256, and write updated PKGBUILD."""
    pb = item.pb
    try:
        if item.kind == "feed":
            if item.overlay_url:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    main_fut = pool.submit(download_url_cached, item.url)
                    ov_fut = pool.submit(download_url_cached, item.overlay_url)
                    _, main_sum = main_fut.result()
                    _, overlay_sum = ov_fut.result()
            else:
                _, main_sum = download_url_cached(item.url)
                overlay_sum = None

            pb.set_version(item.planned_ver, bump_pkgrel=item.rebuild)
            if item.build:
                pb.set_var("_build", item.build)
            pb.set_url(item.url)
            if item.hans_commit and overlay_sum is not None:
                pb.set_var("_hans_commit", item.hans_commit)
                pb.set_all_sums(main_sum, overlay_sum)
            else:
                pb.set_primary_sum(main_sum)
            pb.save()
            return SyncResult(pb.name, "UPDATE", item.detail)

        if item.kind in {"github", "manifest"}:
            _, digest = download_url_cached(item.url)
            pb.set_version(item.planned_ver)
            pb.set_primary_sum(digest)
            pb.set_url(item.url)
            pb.save()
            return SyncResult(pb.name, "UPDATE", item.detail)

        if item.kind == "commit_hybrid":
            _, archive_sum = download_url_cached(item.url)
            pb.set_version(item.planned_ver, bump_pkgrel=item.rebuild)
            if item.corever:
                pb.set_var("_corever", item.corever)
            if item.commit:
                pb.set_var("_commit", item.commit)
            pb.set_all_sums(archive_sum, *item.companion_sums)
            pb.save()
            return SyncResult(pb.name, "UPDATE", item.detail)

        raise RuntimeError(f"unknown pending kind: {item.kind}")
    except Exception as exc:
        return SyncResult(pb.name, "ERROR", str(exc))


def get_push_modified_packages() -> set[str]:
    if os.environ.get("GITHUB_EVENT_NAME") != "push":
        return set()
    res = subprocess.run(["git", "diff", "--name-only", "HEAD~1", "HEAD"], capture_output=True, text=True)
    if res.returncode != 0:
        return set()
    return {
        parts[1]
        for line in res.stdout.splitlines()
        if len(parts := Path(line.strip()).parts) >= 2 and parts[0] == "packages" and parts[1] not in {"repo", ".srcdest"}
    }


def inspect_repo_state(
    release_assets: set[str],
    updated_pkgs: set[str],
    force: bool,
    planned_versions: dict[str, tuple[str, str]] | None = None,
) -> RepoState:
    missing_db = sorted(REQUIRED_DB_ASSETS - release_assets)
    push_touched = get_push_modified_packages()
    planned = planned_versions or {}
    build_pkgs: list[str] = []
    expected: list[re.Pattern[str]] = []
    active_names: set[str] = set()

    if PACKAGES_DIR.is_dir():
        for pkg_dir in sorted(PACKAGES_DIR.iterdir()):
            if pkg_dir.name in {"repo", ".srcdest"} or not (pkg_dir / "PKGBUILD").is_file():
                continue
            pb = Pkgbuild(pkg_dir.name)
            pkgname = pb.get("pkgname") or pkg_dir.name
            epoch = pb.get("epoch")
            pkgver, pkgrel = planned.get(pkg_dir.name, (pb.get("pkgver") or "", pb.get("pkgrel") or "1"))
            active_names.add(pkgname)
            if not pkgver:
                continue

            ver_token = f"{epoch}.{pkgver}" if epoch else pkgver
            pat = re.compile(rf"^{re.escape(pkgname)}-{re.escape(ver_token)}-{re.escape(pkgrel)}-[^-]+\.pkg\.tar\.zst$")
            expected.append(pat)
            in_release = any(pat.match(a) for a in release_assets)
            if force or pkg_dir.name in updated_pkgs or pkg_dir.name in push_touched or not in_release:
                build_pkgs.append(pkg_dir.name)

    obsolete: list[str] = []
    removed: list[str] = []
    for asset in sorted(release_assets):
        if asset.endswith(".pkg.tar.zst") and not any(p.match(asset) for p in expected):
            obsolete.append(asset)
            m = PKG_ASSET_RE.match(asset)
            if m and m.group(1) not in active_names and m.group(1) not in removed:
                removed.append(m.group(1))

    drift = bool(missing_db or build_pkgs or obsolete)
    return RepoState(drift, build_pkgs, obsolete, removed, bool(missing_db))


def prepare_repo_db(repo: str, release_assets: set[str], state: RepoState) -> None:
    """Download existing repo DB (or existing packages when DB is missing) directly over HTTPS."""
    REPO_DIR.mkdir(parents=True, exist_ok=True)
    if not release_assets:
        return

    base_url = f"https://github.com/{repo}/releases/download/repo"
    obsolete_set = set(state.obsolete_assets)
    targets: list[str]
    if state.missing_db:
        targets = sorted(
            a for a in release_assets if a.endswith(".pkg.tar.zst") and a not in obsolete_set
        )
    else:
        targets = [a for a in ("aslz.db.tar.gz", "aslz.files.tar.gz") if a in release_assets]

    if not targets:
        return

    def _dl(name: str) -> None:
        try:
            download_to_path(f"{base_url}/{urllib.parse.quote(name)}", REPO_DIR / name)
        except Exception as exc:
            print(f"Warning: failed to download repo asset {name}: {exc}", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
        list(pool.map(_dl, targets))


def prefetch_sources_for_packages(pkg_names: list[str]) -> None:
    """Download and hardlink all remote sources for `pkg_names` into SRCDEST_DIR in parallel."""
    tasks: list[tuple[str, str]] = []
    seen_local: set[str] = set()
    for name in pkg_names:
        pb = Pkgbuild(name)
        for local_name, url in pb.source_entries():
            if local_name not in seen_local:
                seen_local.add(local_name)
                tasks.append((local_name, url))

    if not tasks:
        return

    def _fetch_and_link(local_name: str, url: str) -> None:
        try:
            cached_path, _ = download_url_cached(url)
            link_into_srcdest(cached_path, local_name)
        except Exception as exc:
            print(f"Warning: prefetch failed for {local_name} ({exc}); makepkg will retry", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=min(8, len(tasks))) as pool:
        futs = [pool.submit(_fetch_and_link, local_name, url) for local_name, url in tasks]
        for fut in as_completed(futs):
            fut.result()


def pull_docker_image() -> None:
    res = subprocess.run(["docker", "pull", "-q", DOCKER_IMAGE], capture_output=True, text=True)
    if res.returncode != 0:
        print(f"Warning: docker pre-pull failed: {res.stderr.strip()}", file=sys.stderr)


def emit_annotations_and_summary(
    results: list[SyncResult],
    state: RepoState,
    skip: bool,
    elapsed_s: float,
) -> None:
    for r in results:
        if r.failed:
            print(f"::error title=Package sync failed ({r.name})::{r.detail}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    icons = {"OK": "✅", "UPDATE": "⬆️", "SKIP": "⏭️", "ERROR": "❌"}
    lines = [
        "### AUR Sync Summary",
        "",
        "| Package | Status | Detail |",
        "| :--- | :--- | :--- |",
    ]
    for r in results:
        lines.append(f"| `{r.name}` | {icons[r.status]} {r.status} | `{r.detail}` |")
    lines.extend(
        [
            "",
            f"- **Elapsed**: `{elapsed_s:.2f}s`",
            f"- **To build**: `{', '.join(state.build_pkgs) or 'none'}`",
            f"- **Obsolete assets**: `{len(state.obsolete_assets)}`",
            f"- **Skip pipeline**: `{skip}`",
        ]
    )
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def write_github_outputs(
    state: RepoState,
    skip: bool,
    need_build: bool,
    need_publish: bool,
    error_pkgs: list[str],
) -> None:
    if output_path := os.environ.get("GITHUB_OUTPUT"):
        with open(output_path, "a", encoding="utf-8") as f:
            f.write(
                f"skip={'true' if skip else 'false'}\n"
                f"need_build={'true' if need_build else 'false'}\n"
                f"need_publish={'true' if need_publish else 'false'}\n"
                f"build_pkgs={' '.join(state.build_pkgs)}\n"
                f"obsolete_assets={' '.join(state.obsolete_assets)}\n"
                f"removed_pkgs={' '.join(state.removed_pkgs)}\n"
                f"missing_db={'true' if state.missing_db else 'false'}\n"
                f"has_errors={'true' if error_pkgs else 'false'}\n"
                f"error_pkgs={' '.join(error_pkgs)}\n"
            )


def main() -> None:
    t0 = time.monotonic()
    repo = os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO)
    force = os.environ.get("FORCE_BUILD", "false").lower() == "true"
    do_prefetch = os.environ.get("PREFETCH_SOURCES", "false").lower() == "true"
    do_prepare_db = os.environ.get("PREPARE_REPO_DB", "false").lower() == "true"
    do_pull_docker = os.environ.get("PREFETCH_DOCKER", "false").lower() == "true"

    entries = discover_packages()
    readme_changed = sync_readmes(entries, repo)

    # Phase 1: Batched GraphQL + parallel non-GitHub metadata probes (no large downloads yet!)
    non_gh_entries = [(pb, spec) for pb, spec in entries if not isinstance(spec, GithubReleaseSpec)]
    gh_entries = [(pb, spec) for pb, spec in entries if isinstance(spec, GithubReleaseSpec)]

    with ThreadPoolExecutor(max_workers=max(4, len(non_gh_entries) + 2)) as pool:
        batch_fut = pool.submit(batch_fetch_github, repo, entries)
        # Pre-warm non-GitHub feeds/manifests concurrently with the single GraphQL round-trip!
        feed_futs = [
            pool.submit(resolve_feed_release, spec.feed_url, spec.manifest_url)
            for _, spec in non_gh_entries
            if isinstance(spec, FeedReleaseSpec)
        ]
        manifest_futs = [
            pool.submit(fetch_text, spec.manifest_url)
            for _, spec in non_gh_entries
            if isinstance(spec, ManifestReleaseSpec)
        ]
        batch = batch_fut.result()
        for f in (*feed_futs, *manifest_futs):
            try:
                f.result()
            except Exception:
                pass  # Handled per-package in plan_entry

    # Resolve release assets (already fetched in GraphQL batch when GH_TOKEN is present)
    with ThreadPoolExecutor(max_workers=min(16, max(4, len(entries) + 1))) as pool:
        assets_fut = (
            None if batch.repo_assets is not None else pool.submit(get_release_assets_rest, repo)
        )
        planned_items = list(pool.map(lambda item: plan_entry(item, force, batch), entries))
        release_assets = batch.repo_assets if batch.repo_assets is not None else assets_fut.result()  # type: ignore[union-attr]

    results_by_name: dict[str, SyncResult] = {}
    pending_updates: list[PendingUpdate] = []
    for item in planned_items:
        if isinstance(item, PendingUpdate):
            pending_updates.append(item)
        else:
            results_by_name[item.name] = item

    # Compute preliminary state immediately so Docker pull, DB prep, and source downloads overlap!
    prelim_updated = {name for name, r in results_by_name.items() if r.updated} | {
        p.pb.name for p in pending_updates
    }
    prelim_versions = {p.pb.name: (p.planned_ver, p.planned_rel) for p in pending_updates}
    prelim_state = inspect_repo_state(release_assets, prelim_updated, force, prelim_versions)
    prelim_need_build = bool(prelim_state.build_pkgs or prelim_state.removed_pkgs or prelim_state.missing_db)
    prelim_skip = not prelim_updated and not readme_changed and not prelim_state.drift and not force

    t_check = time.monotonic() - t0

    # Phase 2: Run pending downloads/hashing, extra source prefetches, DB download, and Docker pull IN PARALLEL!
    if not prelim_skip:
        already_ready_build_pkgs = [
            name for name in prelim_state.build_pkgs if name not in prelim_versions
        ]
        with ThreadPoolExecutor(max_workers=max(4, len(pending_updates) + 3)) as pool:
            docker_fut = (
                pool.submit(pull_docker_image)
                if (do_pull_docker and prelim_need_build)
                else None
            )
            db_fut = (
                pool.submit(prepare_repo_db, repo, release_assets, prelim_state)
                if (do_prepare_db and prelim_need_build)
                else None
            )
            prefetch_ready_fut = (
                pool.submit(prefetch_sources_for_packages, already_ready_build_pkgs)
                if (do_prefetch and already_ready_build_pkgs)
                else None
            )
            pending_futs = [pool.submit(finalize_pending, p) for p in pending_updates]

            for fut in pending_futs:
                res = fut.result()
                results_by_name[res.name] = res

            # Link newly finalized pending packages' downloaded files into SRCDEST (instant hardlink!)
            if do_prefetch:
                finalized_ok = [p.pb.name for p in pending_updates if results_by_name[p.pb.name].updated]
                if finalized_ok:
                    prefetch_sources_for_packages(finalized_ok)

            if prefetch_ready_fut:
                prefetch_ready_fut.result()
            if db_fut:
                db_fut.result()
            if docker_fut:
                docker_fut.result()

    results = [results_by_name[pb.name] for pb, _ in entries]
    for r in results:
        print(f"[{r.status:<6}] {r.name:<26} {r.detail}")

    updated_pkgs = {r.name for r in results if r.updated}
    error_pkgs = [r.name for r in results if r.failed]
    state = inspect_repo_state(release_assets, updated_pkgs, force)
    # Exclude packages that failed during sync from being built with stale metadata
    failed_set = set(error_pkgs)
    if failed_set:
        filtered_build = [p for p in state.build_pkgs if p not in failed_set]
        state = RepoState(
            drift=bool(state.missing_db or filtered_build or state.obsolete_assets),
            build_pkgs=filtered_build,
            obsolete_assets=state.obsolete_assets,
            removed_pkgs=state.removed_pkgs,
            missing_db=state.missing_db,
        )

    need_build = bool(state.build_pkgs or state.removed_pkgs or state.missing_db)
    need_publish = bool(state.build_pkgs or state.removed_pkgs or state.missing_db or state.obsolete_assets)
    skip = not updated_pkgs and not readme_changed and not state.drift and not force
    elapsed_s = time.monotonic() - t0

    print(
        f"\nSummary: {len(entries)} discovered, {len(updated_pkgs)} updated, {len(error_pkgs)} errors, "
        f"readme synced: {readme_changed}, "
        f"{len(state.build_pkgs)} to build ({', '.join(state.build_pkgs) or 'none'}), "
        f"obsolete: {len(state.obsolete_assets)}, skip: {skip} "
        f"(check: {t_check:.2f}s, total: {elapsed_s:.2f}s)"
    )
    emit_annotations_and_summary(results, state, skip, elapsed_s)
    write_github_outputs(state, skip, need_build, need_publish, error_pkgs)


if __name__ == "__main__":
    main()
