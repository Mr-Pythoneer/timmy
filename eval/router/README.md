# Router eval set

`prompts.yaml` holds 140 made-up user messages (70 chat, 70 tool), each labelled with the answer the router should give.

- `route`: `chat` means the tiny chat model answers alone. `tool` means the agent model with tools must act or fetch something.
- `needs_vision`: answering needs a look at the screen or an attached image.
- `needs_browser`: answering needs a web search or a web page.
- `category`: chat is `greeting`, `smalltalk`, `knowledge`, `opinion`, `joke`, `advice` or `math`. Tool is `os_action`, `file_op`, `app_control`, `web_search`, `web_read`, `screen_question`, `image_question`, `messaging` (sends something outward, so it needs confirmation), `system_info` or `multi_step`. `ambiguous` is for follow-ups that need the previous turn; they carry a best-guess route and a `note`.
- `note`: why a label was chosen. Notes starting with `TRICKY` mark the 25 deliberately hard cases.

**Rule of thumb:** asks HOW = chat. Asks Timmy to DO something, or needs live or local info = tool.

- "how do I rename a file" is chat; "rename these files" is tool.
- "can you open Notes?" is tool: a question that really asks for an action.
- Anything that changes over time (scores, weather, prices, "latest version") is tool with `needs_browser: true`.
- "this" or "here" with nothing attached points at the screen, so it is tool with `needs_vision: true`.
- Facts only this Mac knows (battery, macOS version, file contents) are tool, even when phrased as trivia.
