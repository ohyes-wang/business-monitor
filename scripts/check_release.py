"""Check the exact files being released and inspect the NSIS and PyInstaller payloads."""

from __future__ import annotations

import argparse
from io import BytesIO
import json
import lzma
import marshal
import os
from pathlib import Path, PurePosixPath
import re
import struct
import subprocess
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_FILE = re.compile(
    r"(?:^|/)agent_probe/(?!server_probe\.py$)|(?:^|/)(?:\.git|data|browser-profiles|chrome-profile|"
    r"playwright-artifacts|webview2-desktop|secrets\.enc|local-run\.json|site-check-before-[^/]+|"
    r"cookies|login data|local state)(?:/|$)|(?:\.sqlite\d?|\.db)(?:[-.][^/]*)?$|"
    r"\.(?:dpapi|enc|pfx|har|log|env|jsonl)$", re.I,
)
CREDENTIAL = re.compile(
    rb"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|"
    rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    rb"https?://[^ \x22\x27<>\r\n]{1,200}[?&](?:token|key|access_token)=[A-Za-z0-9_-]{20,}", re.I,
)
MACHINE_PATH = re.compile(
    rb"[A-Z]:[/\\](?:Users|GitRepos|Projects|Work|Workspace|Dev|Code|Repos)[/\\][^/\\\s\x00|()\[\]\"\x27]+[/\\]|"
    rb"(?:/Users/|/home/)[^/\s\x00|()\[\]\"\x27]+/",
    re.I,
)
FIRST_PARTY_PY_PREFIXES = (
    "installer/python/backend",
    "installer/python/agent_probe",
    "installer/sidecar/sidecar_entry",
)


def _local_path_markers() -> list[bytes]:
    roots: list[str] = [str(ROOT)]
    for env_key in ("USERPROFILE", "HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            roots.append(val)
    markers: list[bytes] = []
    seen: set[bytes] = set()
    for raw in roots:
        norm = raw.rstrip("/\\").lower()
        if len(norm) < 4:
            continue
        for sep in ("/", "\\"):
            candidate = norm.replace("\\", sep).replace("/", sep).encode("utf-8", errors="ignore")
            if candidate and candidate not in seen:
                seen.add(candidate)
                markers.append(candidate)
    return markers


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def source_tree(tree: str):
    if tree == "worktree":
        raw_paths = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    elif tree == "index":
        raw_paths = git("ls-files", "--cached", "-z")
    else:
        raw_paths = git("ls-tree", "-r", "--name-only", "-z", tree)
    paths = sorted({name.decode("utf-8") for name in raw_paths.split(b"\0") if name})
    if not paths:
        raise ValueError(f"Empty source tree: {tree}")
    for name in paths:
        if tree == "worktree":
            path = ROOT / name
            if path.is_symlink() or path.resolve() != path:
                raise ValueError(f"Linked source file: {name}")
            yield name, path.read_bytes()
        else:
            yield name, git("show", f"{'' if tree == 'index' else tree}:{name}")


def nsis_blocks(data: bytes):
    marker = b"\xef\xbe\xad\xdeNullsoftInst"
    start = data.index(marker) + 24
    props = data[start]
    dictionary = int.from_bytes(data[start + 1:start + 5], "little")
    decoder = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW,
        filters=[{"id": lzma.FILTER_LZMA1, "dict_size": dictionary,
                  "lc": props % 9, "lp": (props // 9) % 5, "pb": props // 45}],
    )
    reader = BytesIO(decoder.decompress(data[start + 5:]))
    while size := reader.read(4):
        (length,) = struct.unpack("<I", size)
        block = reader.read(length)
        if len(block) != length:
            raise ValueError("Truncated NSIS block")
        yield block


def pyinstaller_entries(binary: bytes):
    marker = b"MEI\x0c\x0b\x0a\x0b\x0e"
    cookie = binary.rindex(marker)
    _, package_size, offset, length, _, _ = struct.unpack_from("!8sIIII64s", binary, cookie)
    package = cookie + 88 - package_size
    position = package + offset
    limit = position + length
    while position < limit:
        length, offset, compressed_size, _, compressed, _ = struct.unpack_from("!IIIIBc", binary, position)
        if length < 18 or position + length > limit:
            raise ValueError("Invalid PyInstaller table")
        name = binary[position + 18:position + length].rstrip(b"\0").decode("utf-8")
        start = package + offset
        data = binary[start:start + compressed_size]
        yield name, zlib.decompress(data) if compressed else data
        position += length


def installer_tree(path: Path, expected: dict[str, bytes]):
    payload = list(nsis_blocks(path.read_bytes()))
    for name in ("config/app.example.yaml", "config/modules.example.yaml", "LICENSE", "THIRD_PARTY_LICENSES.txt"):
        if expected[name] not in payload:
            raise ValueError(f"Missing or stale installer resource: {name}")
    executables = [block for block in payload if block.startswith(b"MZ") and b"MEI\x0c\x0b\x0a\x0b\x0e" in block]
    if len(executables) != 1:
        raise ValueError("Expected one Python sidecar")
    for i, block in enumerate(payload):
        yield f"installer/block-{i}", block
    for name, content in pyinstaller_entries(executables[0]):
        yield f"installer/sidecar/{name}", content
        if name.endswith(".pyz"):
            offset = int.from_bytes(content[8:12], "big")
            for module, (_, start, size) in marshal.loads(content[offset:]):
                yield f"installer/python/{module}", zlib.decompress(content[start:start + size]) if size else b""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tree", default="worktree", help="worktree, index, or a Git tree/ref")
    parser.add_argument("--history", metavar="GIT_RANGE")
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--source-zip", type=Path)
    parser.add_argument("--release-notes", type=Path, action="append", default=[])
    parser.add_argument("--private-markers-file", type=Path, help="Local-only JSON list of strings")
    args = parser.parse_args()
    markers = json.loads(args.private_markers_file.read_bytes()) if args.private_markers_file else []
    if any(not isinstance(marker, str) or len(marker) < 4 for marker in markers):
        raise ValueError("Markers must be strings of at least four characters")
    markers = [marker.lower().encode(encoding) for marker in markers for encoding in ("utf-8", "utf-16-le")]
    errors = []
    upstream_paths = set()
    local_markers = _local_path_markers()

    def check(location, content, binary=False):
        if not location.startswith("installer/python/") and (PRIVATE_FILE.search(location.replace("\\", "/")) or PurePosixPath(location).name in ("app.yaml", "modules.yaml")):
            errors.append((location, "private file class"))
        if CREDENTIAL.search(content):
            errors.append((location, "credential pattern"))
        path_data = content.replace(b"\0", b"").lower() if binary else content.lower()
        has_local_marker = any(marker in path_data for marker in local_markers)
        has_gitrepos = b":\\gitrepos\\" in path_data or b":/gitrepos/" in path_data
        if has_local_marker or MACHINE_PATH.search(path_data):
            is_first_party = location.startswith(FIRST_PARTY_PY_PREFIXES)
            if (
                location.startswith(("installer/sidecar/", "installer/python/"))
                and not is_first_party
                and not has_local_marker
                and not has_gitrepos
            ):
                upstream_paths.add(location)
            else:
                errors.append((location, "machine path"))
        lower = content.lower()
        if any(marker in lower for marker in markers):
            errors.append((location, "private marker"))

    source = dict(source_tree(args.tree))
    for name, content in source.items():
        check(name, content)
    if args.history:
        for revision in git("rev-list", args.history).decode().splitlines():
            check(f"commit/{revision}", git("cat-file", "commit", revision))
            for name, content in source_tree(revision):
                check(name, content)
    if args.source_zip:
        with zipfile.ZipFile(args.source_zip) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            if len({item.filename.casefold() for item in files}) != len(files):
                raise ValueError("Source archive has duplicate file paths")
            exported = {item.filename: archive.read(item) for item in files}
        if exported != source:
            raise ValueError("Source archive differs from the checked tree")
    if args.installer:
        for name, content in installer_tree(args.installer, source):
            check(name, content, binary=True)
    for notes in args.release_notes:
        check(f"release/{notes.name}", notes.read_bytes())
    for name, category in sorted(set(errors)):
        print(f"{category} | {name}")
    for name in sorted(upstream_paths):
        print(f"upstream dependency build path | {name}")
    if not errors:
        print(f"Checked {len(source)} source files and the requested release artifacts")
    raise SystemExit(bool(errors))


if __name__ == "__main__":
    main()
