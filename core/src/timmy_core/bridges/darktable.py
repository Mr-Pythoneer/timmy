"""darktable's own command line, with a throwaway config and an empty library in memory: the user's library isn't touched."""
import shutil
import tempfile
from pathlib import Path

from .lib import Bridge, in_path, made, out_path, run

bridge = Bridge("darktable", "org.darktable", """
develop_photo turns a raw file or a photo into a new JPEG or PNG, with darktable's default look or the edits saved in the
.xmp file next to it. It can't change the original or the darktable library.""")

_PHOTOS = (".arw", ".cr2", ".cr3", ".crw", ".dng", ".nef", ".nrw", ".orf", ".pef", ".raf", ".raw", ".rw2", ".srw", ".3fr", ".iiq",
           ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".avif", ".jxl", ".webp", ".exr", ".hdr", ".pfm")


@bridge.tool(1)
def develop_photo(file: str, output: str, format: str = "jpg", max_size: int = 2048) -> str:
    """Make a JPEG or PNG from a raw file or photo. format is jpg or png. max_size: longest side in pixels, 0 for full size."""
    fmt = {"jpeg": "jpg"}.get(format.lower().lstrip("."), format.lower().lstrip("."))
    if fmt not in ("jpg", "png"):
        return "format is jpg or png."
    src, out = in_path(file, *_PHOTOS), out_path(output, f".{fmt}")
    size = max(0, min(int(max_size), 20000))
    with tempfile.TemporaryDirectory(prefix="timmy-darktable-") as tmp:
        # darktable reads $(…) in an output name as a variable, so it gets a plain name first
        got = Path(tmp) / f"out.{fmt}"
        run([bridge.path / "Contents/MacOS/darktable-cli", src, got, "--width", size, "--height", size, "--core",
             "--configdir", f"{tmp}/config", "--cachedir", f"{tmp}/cache", "--library", ":memory:",
             "--disable-opencl", "--conf", "write_sidecar_files=never"], timeout=55, cwd=Path(tmp))
        made(got)
        shutil.move(got, out)
    return made(out)


def setup(ws: Path) -> None:
    (ws / "photo.jpg").write_bytes(b"\xff\xd8\xff")


SAMPLES = {"develop_photo": {"file": "photo.jpg", "output": "small", "max_size": 800}}
