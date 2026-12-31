"""Rekordbox's beat grids without Rekordbox (SPEC.md §20.21, thread #202): builds what src/music_hunter/rbgrid.py runs.

    python3 rbgrid/build.py [installer.zip]     (on the PC; downloads ~850 MB, keeps ~17 MB in rbgrid/built/, not in git)

It makes two things:

- `built/rbgrid`: the beat-grid part of DEADBEA7 (github.com/DEADBA5E/BEA7, MIT), an open copy of Rekordbox 7's analysis,
  behind main.go. One exact version, read for anything malicious on 2026-12-29 and checked here by its git tree, so
  what's built is what was read. Only `engines/go/pipeline` and what it needs is compiled; the parts that download things
  or start other programs (engines/ml, backend/plugin, cmd/) aren't. errors/ replaces the one library that brings in
  networking code, and the build stops if any networking or program-starting code is in it after all.
- `built/assets/`: the model files it needs, copied out of Rekordbox's Mac installer (nothing in it is run). Rekordbox's
  licence doesn't allow copying them out; for my own use only, my decision (2026-12-29). They never go into git or to the Pi.
"""
import gzip
import hashlib
import io
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET

HERE = Path(__file__).resolve().parent
BUILT = HERE / "built"

COMMIT = "fe9547c39e04aeb708b4b8a36c7951c90f52cf12"
TREE = "c4291757db2e6f61aa583eef556e5dcab21b0496"            # that commit's git tree: every file's content
SOURCE = f"https://codeload.github.com/DEADBA5E/BEA7/tar.gz/{COMMIT}"
GO = ("https://go.dev/dl/go1.27.5.linux-amd64.tar.gz", "174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91")
# Rekordbox 7.3.0 for Mac: its model files are the ones DEADBEA7 was tested with (each is checked in check.go).
INSTALLER = ("https://cdn.rekordbox.com/files/20261127144217/Install_rekordbox_7_3_0.pkg_.zip",
             "b43d73b8c0bb718da3ec41d40a5d46ead44ac70d296122baa49ede5f63372633")
WANTED = ("Contents/Resources/models/detect_beat/model8/", "Contents/MacOS/rekordbox")
NOT_ALLOWED = ("net", "os/exec", "plugin", "crypto/tls")


def fetch(url: str, to: Path, sha256: str | None = None) -> Path:
    print(f"Downloading {url}", flush=True)
    h = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as r, open(to, "wb") as f:
        while b := r.read(1 << 20):
            f.write(b)
            h.update(b)
    if sha256 and h.hexdigest() != sha256:
        raise SystemExit(f"{url} isn't the file that was checked ({h.hexdigest()})")
    return to


# --- the source ---------------------------------------------------------------------------------------------------------

def git_tree(files: dict) -> str:
    """The git tree id of {path: (mode, content)}: the same one GitHub signs in the commit."""
    def sha(kind: bytes, b: bytes) -> bytes:
        return hashlib.sha1(kind + b" " + str(len(b)).encode() + b"\0" + b).digest()

    def tree(node: dict) -> bytes:
        out = b""
        for name in sorted(node, key=lambda n: n + "/" if isinstance(node[n], dict) else n):
            x = node[name]
            mode, oid = (b"40000", tree(x)) if isinstance(x, dict) else (x[0], sha(b"blob", x[1]))
            out += mode + b" " + name.encode() + b"\0" + oid
        return sha(b"tree", out)
    root: dict = {}
    for p, v in files.items():
        *dirs, name = p.split("/")
        node = root
        for d in dirs:
            node = node.setdefault(d, {})
        node[name] = v
    return tree(root).hex()


def source(tgz: Path, to: Path) -> None:
    files = {}
    with tarfile.open(tgz) as t:
        for m in t:
            name = m.name.split("/", 1)[1] if "/" in m.name else ""
            if m.issym():
                files[name] = (b"120000", m.linkname.encode())
            elif m.isfile():
                files[name] = (b"100755" if m.mode & 0o100 else b"100644", t.extractfile(m).read())
    if (got := git_tree(files)) != TREE:
        raise SystemExit(f"The source isn't the version that was checked (tree {got})")
    for name, (mode, content) in files.items():
        if mode == b"120000":
            continue
        f = to / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content)


def compile_(work: Path) -> Path:
    with tarfile.open(fetch(GO[0], work / "go.tgz", GO[1])) as t:
        t.extractall(work, filter="data")
    build = work / "build"
    build.mkdir()
    for f in ("main.go", "check.go", "go.mod", "go.sum"):
        shutil.copy(HERE / f, build)
    shutil.copytree(HERE / "errors", build / "errors")
    source(fetch(SOURCE, work / "source.tgz"), build / "src")
    env = {"PATH": f"{work / 'go/bin'}:/usr/bin:/bin", "HOME": str(work), "GOPATH": str(work / "gopath"),
           "GOCACHE": str(work / "gocache"), "GOTOOLCHAIN": "local", "GOTELEMETRY": "off", "CGO_ENABLED": "1"}
    go = lambda *a: subprocess.run(["go", *a], cwd=build, env=env, check=True, stdout=subprocess.PIPE, text=True).stdout
    bad = [d for d in go("list", "-deps", ".").split() if d in NOT_ALLOWED or d.startswith("net/")]
    if bad:
        raise SystemExit(f"The build would include {', '.join(bad)}")
    go("build", "-trimpath", "-ldflags", "-s -w", "-o", str(work / "rbgrid"), ".")
    subprocess.run(["chmod", "-R", "u+w", str(work / "gopath")], check=False)   # (Go keeps its downloads read-only)
    return work / "rbgrid"


# --- the model files ------------------------------------------------------------------------------------------------------

class Pbzx(io.RawIOBase):
    """An Apple installer's payload: xz (or plain) blocks, one after the other."""

    def __init__(self, f):
        if f.read(4) != b"pbzx":
            raise SystemExit("The installer's payload isn't in the format expected")
        self.f, self.buf = f, b""
        self.flags = struct.unpack(">Q", f.read(8))[0]

    def read(self, n: int = -1) -> bytes:
        while n < 0 or len(self.buf) < n:
            head = self.f.read(16) if self.flags & (1 << 24) else b""
            if len(head) < 16:
                break
            self.flags, size = struct.unpack(">QQ", head)
            block = self.f.read(size)
            self.buf += lzma.decompress(block) if block[:6] == b"\xfd7zXZ\0" else block
        if n < 0:
            n = len(self.buf)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


class Part:
    """`size` bytes of a stream."""

    def __init__(self, f, size: int):
        self.f, self.left = f, size

    def read(self, n: int = -1) -> bytes:
        b = self.f.read(self.left if n < 0 else min(n, self.left))
        self.left -= len(b)
        return b


def payload(pkg):
    """The payload of an installer (a xar archive) as a stream."""
    magic, head, _, packed, _, _ = struct.unpack(">4sHHQQI", pkg.read(28))
    if magic != b"xar!":
        raise SystemExit("The installer isn't in the format expected")
    pkg.read(head - 28)
    toc = ET.fromstring(zlib.decompress(pkg.read(packed)))
    for f in toc.iter("file"):
        if f.findtext("name") == "Payload":
            pkg.read(int(f.findtext("data/offset")))         # (counted from the end of the table just read)
            return Part(pkg, int(f.findtext("data/length")))
    raise SystemExit("No payload in the installer")


def unpack(zipped: Path, to: Path) -> Path:
    """Only the files needed, out of the installer. Returns the app's folder."""
    with zipfile.ZipFile(zipped) as z, z.open(z.infolist()[0]) as pkg:
        raw = io.BufferedReader(_Raw(payload(pkg)), 1 << 20)
        cpio = gzip.open(raw) if raw.peek(2)[:2] == b"\x1f\x8b" else io.BufferedReader(_Raw(Pbzx(raw)), 1 << 20)
        app = None
        while True:
            h = cpio.read(76)
            if h[:6] != b"070707":
                raise SystemExit("The installer's payload isn't in the format expected")
            mode, name_n, size = int(h[18:24], 8), int(h[59:65], 8), int(h[65:76], 8)
            name = cpio.read(name_n).rstrip(b"\0").decode()
            if name == "TRAILER!!!":
                break
            i = name.find(".app/")
            inside = name[i + 5:] if i >= 0 else ""
            take = (mode & 0o170000) == 0o100000 and ".." not in name and inside.startswith(WANTED[0]) or inside == WANTED[1]
            if take:
                app = to / "rekordbox.app"
                f = app / inside
                f.parent.mkdir(parents=True, exist_ok=True)
            out = open(f, "wb") if take else None
            while size:
                b = cpio.read(min(size, 1 << 20))
                if not b:
                    raise SystemExit("The installer ends too soon")
                size -= len(b)
                if out:
                    out.write(b)
            if out:
                out.close()
    if app is None:
        raise SystemExit("Rekordbox isn't in the installer")
    return app


class _Raw(io.RawIOBase):
    def __init__(self, f):
        self.f = f

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        d = self.f.read(len(b))
        b[:len(d)] = d
        return len(d)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="rbgrid-") as d:
        work = Path(d)
        exe = compile_(work)
        given = [Path(a) for a in sys.argv[1:]]              # (an installer already downloaded; checked all the same)
        zipped = given[0] if given else fetch(INSTALLER[0], work / "installer.zip")
        if hashlib.file_digest(open(zipped, "rb"), "sha256").hexdigest() != INSTALLER[1]:
            raise SystemExit("The installer isn't the one that was checked")
        print("Taking the model files out of the installer", flush=True)
        app = unpack(zipped, work / "app")
        assets = work / "assets"
        subprocess.run([exe, "-export", app, assets], check=True, env={})
        new = HERE / "built.new"
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir()
        shutil.copytree(assets, new / "assets")
        shutil.copy(exe, new / "rbgrid")
        os.chmod(new / "rbgrid", 0o755)
        (new / "version.json").write_text(json.dumps({"commit": COMMIT, "tree": TREE, "installer": INSTALLER[0]}, indent=1))
        shutil.rmtree(BUILT, ignore_errors=True)
        new.rename(BUILT)
    print(f"Done: {BUILT}")


if __name__ == "__main__":
    main()
