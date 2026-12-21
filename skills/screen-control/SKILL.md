---
name: screen-control
description: "Operate any app's on-screen UI. Use when no direct tool or script can do it: read buttons and fields, click, press, type, and look at the screen."
license: MIT
metadata:
  timmy:
    tools: [ui_tree, ui_act, ocr, screenshot, look, input_click, input_type, input_key]
---
# Screen control

Cheapest and most reliable first:

1. `ui_tree` app="Name" (default: the front app). Lines look like `[12] AXButton "Save"`.
2. `ui_act` ref="12" action=press, or action=set_value value="text" for a field. Then `ui_tree` again to check what changed.
3. If the tree is empty or doesn't show what you need (games, canvases, some Electron apps): `screenshot`, then `ocr` path=<png> to read the text on screen.
4. Still unclear: `look` question="Where is the Export button?" (mode=point gives click coordinates).
5. Last resort, acting blind: `input_click` x y, `input_type` text, `input_key` keys="cmd+s". Focus the right app first, and check with ui_tree or a screenshot after each step.

Rules:
- One action, then check. Screens change; old refs and coordinates go stale.
- Coordinates are screen points, not screenshot pixels (a Retina screenshot is twice as big).
- Never type passwords, codes or card numbers: hand that step to the user.
- Buttons that send, buy, delete or post need the user's click; stop and ask if a dialog asks to confirm something like that.
