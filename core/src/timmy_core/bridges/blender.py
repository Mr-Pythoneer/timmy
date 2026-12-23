"""Blender in the background: no window, factory settings, and nothing inside a .blend file may run."""
import json
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("Blender", "org.blenderfoundation.blender", """
Works on .blend files in the background; it doesn't see what is open in Blender's window.
blend_info says what is in a file. render_frame makes a PNG picture. export_model makes a GLB or STL file.""")

# Fixed scripts. Values arrive after "--" and are only read as text or numbers.
_HEAD = """import bpy, json, sys
A = sys.argv[sys.argv.index("--") + 1:]
s = bpy.context.scene
def say(x): print("@@" + json.dumps(x))
"""
_INFO = _HEAD + """
o = list(s.objects)
say({"scene": s.name, "scenes": len(bpy.data.scenes), "frames": [s.frame_start, s.frame_end], "fps": s.render.fps,
     "engine": s.render.engine, "size": [s.render.resolution_x, s.render.resolution_y], "camera": s.camera.name if s.camera else None,
     "count": len(o), "objects": [[x.name, x.type.lower(), [round(v, 3) for v in x.dimensions],
                                   [m.name for m in x.material_slots if m.name]] for x in o[:int(A[0])]],
     "materials": [m.name for m in bpy.data.materials][:60]})
"""
# A .blend can carry File Output nodes, which would write files wherever it says; they go before rendering.
_RENDER = _HEAD + """
if not s.camera:
    say({"error": "The file has no camera, so there is nothing to render from."})
else:
    for g in bpy.data.node_groups:
        for n in [n for n in g.nodes if n.bl_idname == "CompositorNodeOutputFile"]:
            g.nodes.remove(n)
    r = s.render
    r.use_freestyle = False
    r.use_sequencer = False
    if int(A[1]) >= 0:
        s.frame_set(int(A[1]))
    r.resolution_percentage = max(1, min(100, int(100 * int(A[2]) / max(r.resolution_x, r.resolution_y))))
    r.image_settings.media_type = "IMAGE"
    r.image_settings.file_format = "PNG"
    r.filepath = A[0]
    if r.engine == "CYCLES":
        s.cycles.samples = min(s.cycles.samples, 64)
        s.cycles.shading_system = False
    bpy.ops.render.render(write_still=True)
    say({"frame": s.frame_current})
"""
_EXPORT = _HEAD + """
if A[1] == "glb":
    bpy.ops.export_scene.gltf(filepath=A[0], export_format="GLB")
else:
    bpy.ops.wm.stl_export(filepath=A[0])
say({})
"""


def _blender(file: Path, script: str, *args: object) -> dict:
    out = run([bridge.path / "Contents/MacOS/Blender", "-b", "--factory-startup", "--disable-autoexec", "--offline-mode", file,
               "--python-exit-code", 1, "--python-expr", script, "--", *args], timeout=55)
    for line in out.splitlines():
        if line.startswith("@@"):
            d = json.loads(line[2:])
            if "error" in d:
                raise BridgeError(d["error"])
            return d
    raise BridgeError(f"Blender couldn't work with {file.name}.")


@bridge.tool(0)
def blend_info(file: str) -> str:
    """What is in a .blend file: objects with size and materials, frames, camera, render engine."""
    d = _blender(in_path(file, ".blend"), _INFO, 60)
    lines = [f"Scene {d['scene']} ({d['scenes']} in the file), frames {d['frames'][0]} to {d['frames'][1]} at {d['fps']} fps, "
             f"{d['size'][0]}x{d['size'][1]}, engine {d['engine']}, camera: {d['camera'] or 'none'}", f"{d['count']} objects:"]
    lines += [f"- {n} ({t}), size {' x '.join(map(str, dim))}" + (f", materials: {', '.join(m)}" if m else "") for n, t, dim, m in d["objects"]]
    return "\n".join(lines) + f"\nMaterials: {', '.join(d['materials']) or 'none'}"


@bridge.tool(1)
def render_frame(file: str, output: str, frame: int = -1, max_size: int = 1280) -> str:
    """Render one frame of a .blend file to a new PNG. frame -1: the current one. max_size: longest side in pixels."""
    src, out = in_path(file, ".blend"), out_path(output, ".png")
    d = _blender(src, _RENDER, out, max(-1, int(frame)), max(64, min(int(max_size), 4096)))
    return f"{made(out)} Frame {d['frame']}."


@bridge.tool(1)
def export_model(file: str, output: str, format: str = "glb") -> str:
    """Export a .blend file to a new 3D file. format is glb or stl."""
    fmt = format.lower().lstrip(".")
    if fmt not in ("glb", "stl"):
        return "format is glb or stl."
    src, out = in_path(file, ".blend"), out_path(output, f".{fmt}")
    _blender(src, _EXPORT, out, fmt)
    return made(out)


def setup(ws: Path) -> None:
    (ws / "scene.blend").write_bytes(b"BLENDER")


SAMPLES = {"blend_info": {"file": "scene.blend"}, "render_frame": {"file": "scene.blend", "output": "scene.png", "frame": 1},
           "export_model": {"file": "scene.blend", "output": "scene", "format": "stl"}}
