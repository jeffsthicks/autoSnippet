"""Build persistent SVG assets from native TikZ snippets."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from formalization_viewer.figures import CAPTION, CAPTION_FREE, TIKZ, checked_svg, reader_svg, svg_path

from .locking import worker_lock
from .files import digest, tex_source_id
from .tex_preamble import group, uncomment


STAMP = re.compile(rb"\n<!-- autoformalizer-tikz: ([0-9a-f]{64}) -->\n\Z")
WRAPPER = r"""\documentclass[border=2pt,varwidth=400pt,float=false]{standalone}
\usepackage{amsmath,amssymb,tikz,tikz-cd,subcaption}
\usetikzlibrary{arrows.meta,calc,decorations.markings,decorations.pathmorphing,decorations.pathreplacing,positioning,shapes.misc}
"""
FIGURE_BODY = r"""\begin{document}
\input{snippet.tex}
\end{document}
"""


def source_file(checkout, path):
    root = checkout.resolve()
    path = Path(path)
    if path.is_relative_to(checkout):
        path = path.relative_to(checkout)
    path = root / path
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        raise ValueError(f"Expected a regular input file inside the snippets checkout: {path}")
    return path


def read_asset(path):
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular SVG path inside the snippets checkout: {path}")
    return path.read_bytes() if path.exists() else None


@contextmanager
def figure_lock(tags):
    if os.name == "nt":
        key = hashlib.sha256(os.path.normcase(str(tags.resolve())).encode("utf-8")).hexdigest()
        with worker_lock(Path(tempfile.gettempdir()) / ("autoformalizer-figures-" + key + ".lock"), wait=True):
            yield
        return
    import fcntl
    fd = os.open(tags, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def run_tool(executable, arguments, directory):
    program = shutil.which(executable)
    if not program:
        raise ValueError(f"Figure renderer executable not found: {executable}")
    try:
        result = subprocess.run([str(Path(program).absolute()), *arguments], cwd=directory,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{executable} exceeded the figure rendering timeout") from error
    if result.returncode:
        raise ValueError(f"{executable} failed:\n{result.stdout[-6000:].decode(errors='replace').strip()}")


def figure_source(source):
    """Remove captions from the temporary TeX input while retaining its exact source separately."""
    text = source.decode("utf-8")
    visible = re.sub(r"(?<!\\)%[^\r\n]*", lambda match: " " * len(match[0]), text)
    pieces, offset = [], 0
    while match := CAPTION.search(visible, offset):
        start = match.end()
        if visible[start:start + 1] == "[":
            end = start + 1
            while end < len(visible) and visible[end] != "]":
                if visible[end] == "{":
                    _, end = group(visible, end)
                else:
                    end += 2 if visible[end] == "\\" else 1
            start = end + 1
        _, end = group(visible, start)
        pieces.append(text[offset:match.start()])
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces).encode("utf-8")


def compile_svg(source, preambles, wrapper, tectonic, pdftocairo):
    with tempfile.TemporaryDirectory(prefix="autoformalizer-figure-") as scratch:
        directory = Path(scratch)
        (directory / "figure.tex").write_text(wrapper, encoding="utf-8", newline="")
        (directory / "snippet.tex").write_bytes(figure_source(source))
        for i, raw in enumerate(preambles):
            (directory / f"preamble-{i}.tex").write_bytes(raw)
        run_tool(tectonic, ["--untrusted", "figure.tex"], directory)
        run_tool(pdftocairo, ["-svg", "figure.pdf", "figure.svg"], directory)
        return checked_svg((directory / "figure.svg").read_bytes())


def save_svg(path, raw):
    path.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tikz-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(raw)
            stream.close()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def render(root, sources=(), preambles=(), *, tectonic="tectonic", pdftocairo="pdftocairo", force=False):
    checkout = Path(root).absolute()
    root = checkout.resolve()
    tags = root / "tags"
    if not tags.is_dir() or tags.is_symlink():
        raise ValueError("Use a snippets checkout with a tags directory as the figure root")
    candidates = sources or sorted([*tags.glob("fig_*.tex"), *tags.glob("dig_*.tex")])
    paths = list(dict.fromkeys(source_file(checkout, p) for p in candidates))
    preamble_paths = [source_file(checkout, p) for p in preambles]
    reports = []
    with figure_lock(tags):
        preamble_data = [path.read_bytes() for path in preamble_paths]
        wrapper = WRAPPER + "".join(f"\\input{{preamble-{i}.tex}}\n" for i in range(len(preamble_data)))
        wrapper += FIGURE_BODY
        for path in paths:
            output = svg_path(path)
            if not output or path.parent != tags:
                raise ValueError(f"Expected tags/fig_*.tex or tags/dig_*.tex: {path.relative_to(root)}")
            source = path.read_bytes()
            text = source.decode("utf-8")
            report = {"source": path.relative_to(root).as_posix(), "source_id": tex_source_id(text, path.stem),
                      "svg": output.relative_to(root).as_posix()}
            if not TIKZ.search(uncomment(text)):
                reports.append({**report, "status": "skipped", "reason": "No TikZ in the snippet"})
                continue
            previous = read_asset(output)
            stamp = STAMP.search(previous) if previous is not None else None
            fingerprint = digest({"recipe": 2, "wrapper": wrapper,
                                  "inputs": [hashlib.sha256(data).hexdigest() for data in [source, *preamble_data]]})
            if not force and previous is not None:
                if stamp is None:
                    reports.append({**report, "status": "existing"})
                    continue
                if stamp[1].decode() == fingerprint:
                    reports.append({**report, "status": "up_to_date"})
                    continue
            try:
                raw = compile_svg(source, preamble_data, wrapper, tectonic, pdftocairo)
                if path.read_bytes() != source or [p.read_bytes() for p in preamble_paths] != preamble_data:
                    raise ValueError("Inputs changed during rendering. Run the command again.")
                if read_asset(output) != previous:
                    raise ValueError("The destination changed during rendering. Run the command again.")
                save_svg(output, raw + CAPTION_FREE + f"\n<!-- autoformalizer-tikz: {fingerprint} -->\n".encode())
            except (OSError, ValueError) as error:
                reports.append({**report, "status": "error", "reason": str(error)})
            else:
                reports.append({**report, "status": "rendered"})
    return reports
