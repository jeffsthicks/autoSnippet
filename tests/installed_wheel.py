"""Smoke-test the installed distribution from outside the source tree."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen

binary = str(Path(sys.executable).with_name("autoformalizer.exe" if os.name == "nt" else "autoformalizer"))
with tempfile.TemporaryDirectory() as tmp:
    repo = Path(tmp) / "paper"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    label = "art:wheel"
    data = b'%label:"art:wheel"\nA packaged reader.\n'
    (repo / "paper.tex").write_bytes(data)
    (repo / "paper.json").write_text(json.dumps({"id": label, "sources": [
        {"id": label, "path": "paper.tex", "sha256": hashlib.sha256(data).hexdigest()}]}), encoding="utf-8")
    (repo / "autoformalizer.json").write_text(json.dumps({"format": "autoformalizer.repository.v1",
        "name": "wheel", "title": "Installed reader", "articles": [{"manifest": "paper.json"}]}), encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                    "-c", "commit.gpgSign=false", "commit", "-qm", "Reader fixture"], cwd=repo, check=True)
    # Only Git is supplied on PATH. Run outside both the source tree and fixture.
    bindir = Path(tmp) / "bin"
    bindir.mkdir()
    git = Path(shutil.which("git"))
    if os.name == "nt":
        # Git for Windows discovers its runtime relative to its executable.
        bindir = git.parent
    else:
        (bindir / "git").symlink_to(git)
    env = {**{k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE")},
           "PATH": str(bindir), "HOME": tmp, "USERPROFILE": tmp, "TEMP": tmp, "TMP": tmp, "TMPDIR": tmp}
    result = subprocess.check_output([binary, "validate-companion", "--repo", repo], cwd=tmp, env=env)
    assert json.loads(result)["articles"] == 1
    with subprocess.Popen([binary, "serve", "--repo", repo, "--port", "0"], cwd=tmp, env=env,
                          stdout=subprocess.PIPE, text=True) as server:
        try:
            address = server.stdout.readline().split()[-1]
            with urlopen(address + "api/articles", timeout=10) as response:
                assert json.load(response)[0]["article"] == label
            for path in ("snippets", "vendor/tex-svg.js"):
                with urlopen(address + path, timeout=10) as response:
                    assert response.status == 200 and response.read(1)
        finally:
            if os.name == "nt" and server.poll() is None:
                import psutil
                for child in reversed(psutil.Process(server.pid).children(recursive=True)):
                    try:
                        child.terminate()
                    except psutil.NoSuchProcess:
                        pass
            if server.poll() is None:
                server.terminate()
