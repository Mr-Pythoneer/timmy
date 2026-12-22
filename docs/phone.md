# Timmy on your phone

A small web page on your Mac that your phone can open. Ask Timmy things, watch him answer, stop him, and say yes or no when he asks first.
Nothing goes through a server of mine or anyone else's cloud: your phone talks to your Mac.

## Set it up

1. **On the Mac:** Timmy → Settings → **Phone** → tick **Let my phone talk to Timmy**.
2. **Give your phone a private road to your Mac.** Timmy's page only listens on the Mac itself (`127.0.0.1`), so nobody on the same Wi-Fi can open it, and neither can your phone yet. [Tailscale](https://tailscale.com/kb/1016/install-mac) makes an encrypted network of just your own devices. Install it on both, and sign in to the same account.
3. **Turn on HTTPS** in Tailscale's admin console: DNS → MagicDNS, then HTTPS Certificates → Enable. *Why:* the page refuses to work unencrypted. *Careful:* this puts your Mac's network name in a public list of certificates, so don't name your Mac something private.
4. **Pass the page on** (once; it comes back after a restart):

   ```bash
   tailscale serve --bg 8788
   ```

   To undo it: `tailscale serve reset` (that clears everything you share this way). **Never use `tailscale funnel` for this.** Funnel opens it to the whole internet. Settings warns you if it's on.
5. **Pair:** press **Pair a phone** and point the phone's camera at the square.

If you add the page to your Home Screen, it may ask you to pair again there. iPhones can keep that copy apart from Safari.

## What a paired phone can do

Everything you can do by typing to Timmy, with the same rules. Trust mode counts, because it's *your* phone. Things that can't be undone or that go out to other people still show a card with the exact action, and nothing happens until you tap yes. You get two minutes to answer, not twenty seconds. No answer means no.

It can't get past a login or a "prove you're human" page. Those still need you at the Mac.

The Mac has to be awake, with Timmy open. If you quit Timmy, the page is gone too.

**Lost the phone?** Settings → Phone → Remove. It's out at once, even if the page is open.

## Your own buttons

In `~/.timmy/config.yaml`. Each one just says something to Timmy:

```yaml
phone:
  buttons:
    - {label: Homework, say: "What homework is due this week?"}
```

## How it keeps others out

| Someone tries to… | What stops them |
|---|---|
| open the page from the school Wi-Fi | It listens on `127.0.0.1` only. |
| guess the code | About 850 billion codes, five guesses, five minutes. Then it's dead. |
| read the files on your Mac to get in | Only fingerprints (SHA-256) of codes and tokens are saved. You can't turn one back. |
| steal the token with a script | The cookie is `HttpOnly`, `Secure` and `SameSite=Strict`, and the page runs no code but its own. |
| make another website send Timmy orders from your phone | Orders must come from Timmy's own page (`Origin`), as JSON. |
| point a fake name at your Mac (DNS rebinding) | Only your Mac's own names are answered. |
| hide code in an answer | Everything is put on the page as plain text, never as HTML. |
| talk Timmy into pairing a phone | He may not run his own commands or touch `~/.timmy/state`. |

The attacks are in `core/tests/test_phone.py`. What this doesn't stop: someone holding your unlocked, paired phone. They can do what you can.

## Without the app

`uv run timmy-core phone serve | pair | list | remove <id> | address`

What you ask from the phone is kept in memory while the page's server runs, and never written down by it. Timmy's own audit log records what he *did*, as always.
