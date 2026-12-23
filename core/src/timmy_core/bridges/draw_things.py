"""Draw Things through its own HTTP server on this Mac. It is off until the user switches it on."""
import base64
import binascii

from .lib import Bridge, BridgeError, http_json, made, out_path

bridge = Bridge("Draw Things", "com.liuliu.draw-things", """
make_image makes a picture from a description, with the model chosen in Draw Things. It can take up to a minute.
is_ready says whether Draw Things is listening and which model it uses.""")

_URL = "http://127.0.0.1:7860/sdapi/v1/"
_OFF = ("Draw Things isn't listening. The user can switch it on: open Draw Things, Settings → Advanced → API Server, "
        "protocol HTTP, port 7860, localhost only.")


def _options() -> dict:
    try:
        d = http_json(_URL + "options", timeout=5, app="Draw Things")
    except BridgeError:
        raise BridgeError(_OFF) from None
    if not isinstance(d, dict) or "guidance_scale" not in d:
        raise BridgeError(f"Something else is answering on port 7860. {_OFF}")
    return d


@bridge.tool(0)
def is_ready() -> str:
    """Is Draw Things ready to make images, and with which model and settings?"""
    d = _options()
    return f"Ready. Model {d.get('model') or 'not chosen yet'}, {d.get('width')}x{d.get('height')}, {d.get('steps')} steps."


@bridge.tool(1)
def make_image(prompt: str, output: str, width: int = 0, height: int = 0, avoid: str = "") -> str:
    """Make a new PNG picture from a description. avoid: what shouldn't be in it. width and height up to 1024, 0 keeps the app's setting."""
    if not prompt.strip():
        return "Say what should be in the picture."
    out = out_path(output, ".png")
    now = _options()
    body: dict = {"prompt": prompt.strip(), "negative_prompt": avoid.strip(), "seed": -1, "batch_count": 1, "batch_size": 1}
    for key, v in (("width", width), ("height", height)):
        # bigger ones don't fit in one answer; the app wants multiples of 64
        body[key] = max(256, min(int(v) or int(now.get(key) or 512), 1024)) // 64 * 64
    try:
        d = http_json(_URL + "txt2img", body, timeout=48, app="Draw Things")
    except BridgeError as e:
        if "timed out" in str(e):
            raise BridgeError("The picture wasn't finished in time. Draw Things may still be making it: look there, or try a smaller size.") from None
        raise BridgeError(f"Draw Things didn't make the picture. Is a model downloaded and chosen? ({e})") from None
    images = d.get("images") if isinstance(d, dict) else None
    try:
        png = base64.b64decode(str(images[0]).split(",")[-1], validate=True) if images else b""
    except binascii.Error:
        png = b""
    if not png.startswith(b"\x89PNG"):
        raise BridgeError("Draw Things gave no picture back.")
    with open(out, "xb") as f:
        f.write(png)
    return f"{made(out)} {body['width']}x{body['height']}."


SAMPLES = {"is_ready": {}, "make_image": {"prompt": "a red bicycle in the snow", "output": "bicycle", "width": 512, "height": 512}}
