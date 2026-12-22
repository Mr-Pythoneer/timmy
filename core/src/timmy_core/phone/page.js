"use strict";
// Everything that comes from Timmy is put on the page as text, never as HTML: it can hold words from any website.
const $ = id => document.getElementById(id);
let busy = false, live = null, step = null, source = null;

async function send(path, data = {}) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
  const said = await r.json().catch(() => ({}));
  if (r.status === 401) showPairing();
  if (!r.ok) throw new Error(said.error || "That didn't work.");
  return said;
}

function make(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}

function add(text, cls) {
  const talk = $("talk"), atEnd = talk.scrollHeight - talk.scrollTop - talk.clientHeight < 80;
  const li = make("li", text, cls);
  talk.append(li);
  if (atEnd || cls === "you") talk.scrollTop = talk.scrollHeight;
  return li;
}

function setBusy(on) {
  busy = on;
  $("send").hidden = on;
  $("stop").hidden = !on;
  for (const b of $("quick").children) b.disabled = on;
  if (on) $("status").textContent = "Working on it";
}

function clearLive() {
  live?.remove(); step?.remove();
  live = step = null;
}

// ---- questions

function card(ask) {
  document.getElementById("ask-" + ask.confirm_id)?.remove();
  const c = make("section", undefined, "card");
  c.id = "ask-" + ask.confirm_id;
  c.append(make("h2", ask.plain || "Timmy wants to do something"));
  if (ask.reason) c.append(make("p", ask.reason, "why"));
  if (ask.source) c.append(make("p", "Careful: this came up right after Timmy read " + ask.source + ". Did you ask for it?", "from"));
  const list = make("dl");
  for (const [k, v] of Object.entries(ask.args || {})) list.append(make("dt", k), make("dd", typeof v === "string" ? v : JSON.stringify(v)));
  if (list.children.length) c.append(list);
  const left = make("p", "", "left"), choice = make("div", undefined, "choice");
  const no = make("button", "Don't", "plain"), yes = make("button", ask.tier >= 3 ? "Yes, do it" : "Allow");
  yes.disabled = true;                       // a card can pop up right under your thumb
  setTimeout(() => { yes.disabled = false; }, 900);
  for (const [b, allow] of [[no, false], [yes, true]]) b.onclick = async () => {
    yes.disabled = no.disabled = true;
    try { await send("/confirm", { confirm_id: ask.confirm_id, allow }); } catch (e) { left.textContent = e.message; }
  };
  choice.append(no, yes);
  c.append(left, choice);
  $("cards").append(c);
  const until = Date.now() + ask.left_s * 1000;
  const tick = setInterval(() => {
    const s = Math.round((until - Date.now()) / 1000);
    if (!c.isConnected || s < 0) return clearInterval(tick), c.remove();
    if (!no.disabled) left.textContent = `No answer in ${s} s means no.`;
  }, 500);
}

function takeover(t) {
  $("takeover")?.remove();
  if (!t) return;
  const c = make("section", undefined, "card");
  c.id = "takeover";
  c.append(make("h2", "Timmy needs you at the Mac"), make("p", t.reason || "A page wants you to sign in or prove you're human.", "why"),
           make("p", "He can't do that for you, and it can't be done from here. Press Stop to give up.", "why"));
  $("cards").append(c);
}

// ---- hearing from the Mac

const heard = {
  state(s) {
    clearLive();
    $("talk").replaceChildren();
    $("cards").replaceChildren();
    for (const m of s.said) add(m.text, m.who === "you" ? "you" : m.ok === false ? "bad" : "");
    s.asks.forEach(card);
    takeover(s.takeover);
    setBusy(s.busy);
    if (!s.busy) $("status").textContent = "Ready";
  },
  you(e) { clearLive(); add(e.text, "you"); setBusy(true); },
  step(e) { step ??= add("", "step"); step.textContent = "Using " + e.tool.replaceAll("_", " "); },
  token(e) { step?.remove(); step = null; live ??= add(""); live.textContent += e.text; $("talk").scrollTop = $("talk").scrollHeight; },
  reset() { live?.remove(); live = null; },
  answer(e) { clearLive(); add(e.text, e.ok ? "" : "bad"); setBusy(false); $("status").textContent = "Ready"; },
  ask: card,
  ask_over(e) { document.getElementById("ask-" + e.confirm_id)?.remove(); },
  takeover,
  takeover_over() { takeover(null); },
  awake() {},
  out() { source?.close(); showPairing(); },
};

function listen() {
  source?.close();
  source = new EventSource("/events");
  source.onmessage = m => { const e = JSON.parse(m.data); heard[e.kind]?.(e); };
  source.onerror = async () => {
    $("status").textContent = "Can't reach your Mac";
    if (source.readyState !== EventSource.CLOSED) return;       // it tries again by itself
    const r = await fetch("/state").catch(() => null);
    if (r?.status === 401) showPairing(); else setTimeout(listen, 3000);
  };
}

// ---- what you do

$("ask").onsubmit = async e => {
  e.preventDefault();
  const text = $("text").value.trim();
  if (!text || busy) return;
  try { await send("/ask", { text }); $("text").value = ""; } catch (err) { add(err.message, "bad"); }
};
$("text").onkeydown = e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("ask").requestSubmit(); } };
$("stop").onclick = () => send("/stop").catch(e => add(e.message, "bad"));
$("menu").onclick = () => { const open = $("about").hidden; $("about").hidden = !open; $("menu").setAttribute("aria-expanded", open); };
$("leave").onclick = async () => {
  if (!confirm("Unpair this phone? You'll need a new code from your Mac to use it again.")) return;
  try { await send("/leave"); source?.close(); showPairing(); } catch (e) { add(e.message, "bad"); }
};
$("pair").onsubmit = async e => {
  e.preventDefault();
  $("pairwrong").textContent = "";
  try { await send("/pair", { code: $("code").value, name: $("name").value }); $("code").value = ""; start(); }
  catch (err) { $("pairwrong").textContent = err.message; }
};

function showPairing() {
  source?.close();
  $("timmy").hidden = true;
  $("pairing").hidden = false;
  const code = decodeURIComponent(location.hash.slice(1));      // from the QR code. What's after # never leaves the phone
  if (code) { $("code").value = code; history.replaceState(null, "", "/"); }
}

async function start() {
  const r = await fetch("/state").catch(() => null);
  if (!r?.ok) return showPairing();
  const s = await r.json();
  history.replaceState(null, "", "/");
  $("pairing").hidden = true;
  $("timmy").hidden = false;
  $("me").textContent = s.name;
  $("quick").replaceChildren(...s.buttons.map(b => {
    const e = make("button", b.label);
    e.type = "button";
    e.onclick = () => send("/ask", { text: b.say }).catch(err => add(err.message, "bad"));
    return e;
  }));
  listen();
}
start();
