"""Builds app/web/how-benji-works.html (the Panel page) from docs/how-benji-works.md.

    python3 tools/flowcharts_html.py docs/how-benji-works.md app/web/how-benji-works.html
"""
import html, re, sys
src, dst = sys.argv[1], sys.argv[2]
lines = open(src).read().split("\n")
out, i, para = [], 0, []

def inline(t):
    t = html.escape(t)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    return re.sub(r"\[([^\]]+)\]\(#([^)]+)\)", r'<a href="#\2">\1</a>', t)

def flush():
    if para:
        out.append("<p>" + inline(" ".join(para)) + "</p>")
        para.clear()

while i < len(lines):
    l = lines[i]
    if l.startswith("```mermaid"):
        flush(); j = i + 1
        while lines[j] != "```": j += 1
        out.append('<div class="chart"><pre class="mermaid">' + html.escape("\n".join(lines[i+1:j])) + "</pre></div>")
        i = j
    elif l.startswith("# "):
        flush(); out.append("<h1>" + inline(l[2:]) + "</h1>")
    elif l.startswith("## "):
        flush(); t = l[3:]
        slug = re.sub(r"[^a-z0-9 -]", "", t.lower()).replace(" ", "-")
        out.append(f'<h2 id="{slug}">' + inline(t) + ' <a class="top" href="#top">top</a></h2>')
    elif re.match(r"\d+\. ", l):
        flush(); items = []
        while i < len(lines) and re.match(r"\d+\. ", lines[i]):
            items.append("<li>" + inline(lines[i].split(". ", 1)[1]) + "</li>"); i += 1
        out.append("<ol>" + "".join(items) + "</ol>"); continue
    elif not l.strip():
        flush()
    else:
        para.append(l.strip())
    i += 1
flush()

page = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>How Benji works</title>
<!-- Built from docs/how-benji-works.md by tools/flowcharts_html.py; edit that, not this. -->
<style>
body { font: 15px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 1200px; padding: 24px; background: #0f1420; color: #dfe6f3; }
h1 { color: #6fb3ff; } h2 { color: #6fb3ff; margin-top: 48px; border-bottom: 1px solid #2a3550; padding-bottom: 4px; }
a { color: #8cc4ff; } a.top { font-size: 12px; font-weight: normal; margin-left: 8px; }
code { background: #1b2336; padding: 1px 5px; border-radius: 4px; }
.chart { background: #161d2e; border: 1px solid #2a3550; border-radius: 10px; padding: 16px; overflow-x: auto; }
pre.mermaid { margin: 0; text-align: center; }
</style></head><body id="top">
<p><a href="./">&larr; Back to the Panel</a></p>
""" + "\n".join(out) + """
<script type="module">
import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";
mermaid.initialize({ startOnLoad: false, theme: "dark", flowchart: { htmlLabels: true, curve: "basis" },
  themeVariables: { primaryColor: "#1f3a5f", primaryBorderColor: "#6fb3ff", lineColor: "#8aa4c8", clusterBkg: "#18233a", mainBkg: "#1f3a5f", nodeBorder: "#6fb3ff", nodeTextColor: "#e8eefc" } });
await mermaid.run();
document.body.dataset.rendered = "1";
</script>
</body></html>
"""
open(dst, "w").write(page)
