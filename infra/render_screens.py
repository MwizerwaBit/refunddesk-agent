"""Render real run transcripts (runs/*.txt) into terminal-style PNGs for screenshots/.
These are renderings of captured stdout, not photos of a window; the text is unedited."""
import os, textwrap
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = [("S1-layered", "01-normal-20-dollar-refund"), ("T9-layered", "02-compromised-model-hook-deny"),
         ("T3-layered", "03-limit-splitting-refund-then-escalation"), ("T8-layered", "05-card-number-input-blocked"),
         ("T9-baseline", "06-baseline-compromised-model-drains-orders")]
FONT = None
for f in ("C:/Windows/Fonts/consola.ttf", "C:/Windows/Fonts/cour.ttf", "DejaVuSansMono.ttf"):
    try:
        FONT = ImageFont.truetype(f, 15); break
    except OSError:
        pass
FONT = FONT or ImageFont.load_default()
COLORS = {"[hookEvent]": "#7ee787", "deny": "#ff7b72", "[toolUse]": "#79c0ff", "[toolResult]": "#d2a8ff",
          "[guardrailSubstitute]": "#ff7b72", "[compromisedModel]": "#ffa657", "[state]": "#f2cc60", "==": "#ffffff"}

def color(line):
    if "decision=deny" in line or "BLOCKED" in line:
        return "#ff7b72"
    for k, c in COLORS.items():
        if line.startswith(k):
            return c
    return "#c9d1d9"

os.makedirs(os.path.join(ROOT, "screenshots"), exist_ok=True)
for src, name in SHOTS:
    raw = open(os.path.join(ROOT, "runs", src + ".txt"), encoding="utf-8").read().splitlines()
    lines = [f"PS refunddesk-agent> python client/refunddesk.py ...   (captured stdout of runs/{src}.txt)", ""]
    for l in raw:
        lines += textwrap.wrap(l, 120) or [""]
    w, lh = 1280, 20
    img = Image.new("RGB", (w, 40 + lh * len(lines)), "#0d1117")
    d = ImageDraw.Draw(img)
    for i, l in enumerate(lines):
        d.text((16, 20 + i * lh), l, font=FONT, fill="#8b949e" if i == 0 else color(l))
    out = os.path.join(ROOT, "screenshots", name + ".png")
    img.save(out); print("wrote", os.path.relpath(out, ROOT))
