"""OpenSCAD through its command line. It opens no window when it gets an output file."""
import re
import tempfile
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("OpenSCAD", "org.openscad.OpenSCAD", """
Works on .scad files. check_scad shows errors and warnings: use it after every change to a .scad file.
render_picture makes a PNG to look at. export_model makes an STL or 3MF for printing.""")

_NOISE = re.compile(r"^(Geometr|CGAL|Total rendering|Compiling|Normalized|\s*(Status|Genus|Convex):|Top level)")


def _scad(src: Path, out: Path, *flags: object) -> tuple[str, list[str]]:
    """Run it, then look at what it read: a .scad file can include or import any other file, protected ones too."""
    with tempfile.TemporaryDirectory(prefix="timmy-scad-") as tmp:
        deps = Path(tmp) / "deps"
        said = run([bridge.path / "Contents/MacOS/OpenSCAD", "-o", out, "-d", deps, *flags, src], timeout=55, ok=(0, 1), cwd=src.parent)
        text = deps.read_text(errors="replace") if deps.is_file() else ""
    used = [re.sub(r"\\(.)", r"\1", d) for d in re.findall(r"^\t((?:\\.|[^\\\n])+?)(?: \\)?$", text, re.M)]
    try:
        for d in used:
            if (src.parent / d).is_file():
                in_path(str(src.parent / d))
    except BridgeError:
        out.unlink(missing_ok=True)
        raise
    return "\n".join(x for x in said.splitlines() if x.strip() and not _NOISE.match(x)), used


def _export(src: Path, out: Path, *flags: object) -> str:
    said, _ = _scad(src, out, *flags)
    if not out.is_file():
        raise BridgeError(f"OpenSCAD made nothing: {said[-1500:] or 'no reason given'}")
    return f"{made(out)}\n{said}"


@bridge.tool(0)
def check_scad(file: str) -> str:
    """Check a .scad file: errors, warnings, echo output and the other files it uses."""
    src = in_path(file, ".scad")
    with tempfile.TemporaryDirectory(prefix="timmy-scad-") as tmp:
        out = Path(tmp) / "x.csg"
        said, used = _scad(src, out)
        good = out.is_file() and "ERROR:" not in said
    other = [Path(d).name for d in used if (src.parent / d).resolve() != src]
    return "\n".join(filter(None, [("No errors." if "WARNING:" in said else "No errors or warnings.") if good else "It has errors.",
                                   said, f"Uses: {', '.join(other)}" if other else ""]))


@bridge.tool(1)
def render_picture(file: str, output: str, width: int = 1024, height: int = 768) -> str:
    """Make a PNG picture of a .scad model, with the whole model in view."""
    src, out = in_path(file, ".scad"), out_path(output, ".png")
    size = ",".join(str(max(64, min(int(v), 4096))) for v in (width, height))
    return _export(src, out, "--render", "true", "--autocenter", "--viewall", "--imgsize", size)


@bridge.tool(1)
def export_model(file: str, output: str, format: str = "stl") -> str:
    """Export a .scad model to a new file for printing, and say how big it is. format is stl or 3mf."""
    fmt = format.lower().lstrip(".")
    if fmt not in ("stl", "3mf"):
        return "format is stl or 3mf."
    src, out = in_path(file, ".scad"), out_path(output, f".{fmt}")
    return _export(src, out, "--export-format", "binstl" if fmt == "stl" else "3mf", "--summary", "bounding-box")


def setup(ws: Path) -> None:
    (ws / "box.scad").write_text("cube([20, 20, 10]);\n")


SAMPLES = {"check_scad": {"file": "box.scad"}, "render_picture": {"file": "box.scad", "output": "box.png"},
           "export_model": {"file": "box.scad", "output": "box", "format": "3mf"}}
