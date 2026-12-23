"""BambuStudio's command line: look at models and slice them. Nothing here can reach a printer."""
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("BambuStudio", "com.bambulab.bambu-studio", """
model_info says how big an STL or 3MF model is. slice_model makes a sliced 3MF and says print time and filament.
It never prints: the user opens the sliced file in BambuStudio, checks it and presses print.""")

_MODELS = (".stl", ".3mf", ".obj", ".step", ".stp")


def _bambu(tmp: Path, *args: object, ok: tuple = (0,)) -> str:
    return run([bridge.path / "Contents/MacOS/BambuStudio", *args], timeout=55, cwd=tmp, ok=ok)     # it drops result.json in cwd


def _profile(kind: str, name: str) -> dict:
    """One of the app's own profiles, complete. The command line doesn't look up what a profile inherits: without this
    the printer's start code, limits and temperatures would silently be missing."""
    own = json.loads((_profiles() / kind / f"{name}.json").read_text("utf-8"))
    full: dict = {}
    for parent in [own.get("inherits"), *own.pop("include", [])]:
        if parent:
            full.update(_profile(kind, parent))
    return {**full, **own}


def _profiles() -> Path:
    return bridge.path / "Contents/Resources/profiles/BBL"


def _settings(printer: str, material: str) -> dict[str, dict]:
    names = {p.name.removeprefix("Bambu Lab ").removesuffix(" 0.4 nozzle.json"): p.stem for p in (_profiles() / "machine").glob("* 0.4 nozzle.json")}
    pick = next((v for k, v in names.items() if k.casefold() == re.sub(r"(?i)^bambu( ?lab)? ", "", printer.strip()).casefold()), None)
    if not pick:
        raise BridgeError(f"printer is one of: {', '.join(sorted(names))}.")
    machine = _profile("machine", pick)
    model = json.loads((_profiles() / "machine" / f"{machine['printer_model']}.json").read_text("utf-8"))
    process = _profile("process", machine["default_print_profile"])
    process["curr_bed_type"] = model.get("default_bed_type") or "Textured PEI Plate"
    found = {p.stem.split(" @")[0].removeprefix("Generic ").casefold(): p.stem for p in sorted((_profiles() / "filament").glob("Generic *.json"))
             if pick in json.loads(p.read_text("utf-8")).get("compatible_printers", [])}
    if machine.get("default_filament_profile"):         # the P1P has no plain "Generic PLA"
        found.setdefault("pla", machine["default_filament_profile"][0])
    if material.strip().casefold() not in found:
        raise BridgeError(f"material for the {printer} is one of: {', '.join(sorted(x.upper() for x in found))}.")
    return {"machine": machine, "process": process, "filament": _profile("filament", found[material.strip().casefold()])}


@bridge.tool(0)
def model_info(file: str) -> str:
    """Size in millimetres, volume and number of parts of an STL, 3MF, OBJ or STEP model."""
    src = in_path(file, *_MODELS)
    with tempfile.TemporaryDirectory(prefix="timmy-bambu-") as tmp:
        said = _bambu(Path(tmp), "--info", src)
    return "\n".join(x for x in said.splitlines() if " = " in x or re.fullmatch(r"\[[^\]]+\]", x)) or f"BambuStudio says nothing about {src.name}."


@bridge.tool(1)
def slice_model(file: str, output: str, printer: str = "", material: str = "PLA") -> str:
    """Slice a model to a new 3MF file with normal 0.20 mm settings. printer: A1, A1 mini, P1S, X1 Carbon, H2D and so on.
    Leave it empty only for a 3MF project that has its own settings."""
    src, out = in_path(file, *_MODELS), out_path(output, ".3mf")
    if not printer.strip() and src.suffix.lower() != ".3mf":
        return "Which printer? For example: A1, A1 mini, P1S, X1 Carbon, H2D."
    with tempfile.TemporaryDirectory(prefix="timmy-bambu-") as t:
        tmp, args = Path(t), []
        if printer.strip():
            for kind, d in _settings(printer, material).items():
                (tmp / f"{kind}.json").write_text(json.dumps(d))
            args = ["--load-settings", f"{tmp}/machine.json;{tmp}/process.json", "--load-filaments", f"{tmp}/filament.json",
                    "--arrange", 1, "--ensure-on-bed"]
        said = _bambu(tmp, "--debug", 2, *args, "--slice", 0, "--export-3mf", "sliced.3mf", "--outputdir", tmp, src, ok=tuple(range(256)))
        got = tmp / "sliced.3mf"
        if not got.is_file():
            try:
                why = json.loads((tmp / "result.json").read_text()).get("error_string")
            except (OSError, ValueError):
                why = said.strip()[-300:]
            raise BridgeError(f"BambuStudio couldn't slice {src.name}: {why}")
        with zipfile.ZipFile(got) as z:
            info = z.read("Metadata/slice_info.config").decode("utf-8", "replace")
        shutil.move(got, out)
    plates = [f"Plate {i}: about {int(float(s)) // 60} min, {g or '?'} g of filament." for i, (s, g) in enumerate(
        re.findall(r'key="prediction" value="([\d.]+)".*?key="weight" value="([\d.]*)"', info, re.S), 1)]
    warn = [f"Warning: {w}" for w in dict.fromkeys(re.findall(r"slicing warnings: (.+)", said))]
    return "\n".join([made(out), *plates, *warn, "Not printed. The user can open it in BambuStudio, check it and print."])


def setup(ws: Path) -> None:
    (ws / "box.stl").write_bytes(b"solid box\nendsolid box\n")


SAMPLES = {"model_info": {"file": "box.stl"}, "slice_model": {"file": "box.stl", "output": "box-sliced", "printer": "A1 mini"}}
