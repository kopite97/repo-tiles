"""Loopback-only replay of the public, synthetic bytes captured by the H5 Docker drill."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from hashlib import sha256
import json

from h4.public import ASSETS
from h5_release import OUT, tag

WIDTHS = (301, 520, 897, 1080)
HOST = "127.0.0.1"
PORT = 8777
PATH = "/embed/w/" + "0" * 32
MIME = {
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".html": "text/html",
    ".json": "application/json",
}


def files():
    build = tag()
    source = OUT / (build + "-frames")
    if not (OUT / (build + "-drill.json")).is_file():
        raise ValueError("Run h5_release.py drill first")
    report = json.loads((OUT / (build + "-drill.json")).read_bytes())
    routes = {
        PATH: "index.html",
        PATH + "/activity.json": "activity.json",
        **{"/embed/assets/" + name: name for name in ASSETS},
    }
    data = {
        key: (MIME[Path(name).suffix], (source / name).read_bytes()) for key, name in routes.items()
    }
    if any(sha256(data[url][1]).hexdigest() != report["assets"][name] for url, name in routes.items()):
        raise ValueError("The captured assets changed. Run the drill again.")
    sample = json.loads(data[PATH + "/activity.json"][1])
    if len(sample["counts"]) != 365 or sample["title"] or sample["style"]["layout"] != "both":
        raise ValueError("Expected the default H5 fixture")
    return data


def page():
    cards = "".join(f'<button data-w="{w}">{w}px</button>' for w in WIDTHS)
    rows = "".join(f'<div><b>{w}px</b><output id="m{w}">검사 중</output></div>' for w in WIDTHS)
    frames = "".join(
        f'<iframe width="{w}" height="700" title="너비 {w}px" src="{PATH}"></iframe>' for w in WIDTHS
    )
    return (
        """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RepoTiles · H5 화면 크기 검증</title>
<style>
body{background:#f6f7fb;color:#262538;font:14px/1.6 "Segoe UI","Malgun Gothic",sans-serif;margin:16px}
main{margin:auto;max-width:1120px}h1{margin:0;font-size:21px;letter-spacing:-.7px}
p{margin:4px 0 14px;color:#66667a}
nav,section{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
section div{background:white;padding:8px 14px;border:1px solid #e7e5ee;border-radius:12px;flex:1;min-width:194px}
output{display:block;color:#626277;font-size:13px}
output[data-ok=true]{color:#007b5a}output[data-ok=false]{color:#ac3434}
button{border:1px solid #deddea;border-radius:9px;background:white;font:inherit;padding:5px 18px;cursor:pointer}
button[aria-pressed=true]{background:#6948ca;color:white}
article{overflow:auto}iframe{display:block;border:0;margin:auto;outline:1px dashed #c8c5d7}
iframe[data-off]{position:absolute;left:-5000px;top:0;visibility:hidden}
</style><main><h1>RepoTiles · 임베드 크기 검증</h1>
<p>H5 로컬 시험 · 모의 저장소의 일별 합계 · 모든 프레임 높이 700px</p>
<section>"""
        + rows
        + "</section><nav>"
        + cards
        + "</nav><article>"
        + frames
        + """</article>
<script>
const frames=[...document.querySelectorAll('iframe')];
function choose(width){
  frames.forEach(f=>f.toggleAttribute('data-off',f.width!==width));
  document.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.w===width)));
}
document.querySelectorAll('button').forEach(b=>b.onclick=()=>choose(b.dataset.w));
choose('301');
function check(){
  for(const f of frames){
    const doc=f.contentDocument, q=s=>doc.querySelector(s);
    if(!doc||!q('#board')||q('#board').hidden||!q('#chart svg')||!q('#grid button'))continue;
    const root=doc.documentElement,footer=q('footer').getBoundingClientRect(),cal=q('#scroll');
    const h=Math.ceil(q('main').getBoundingClientRect().height);
    const x=Math.max(0,root.scrollWidth-root.clientWidth,cal.scrollWidth-cal.clientWidth);
    const ok=h<=700&&x===0&&root.clientWidth===Number(f.width)&&root.scrollHeight<=700&&
      footer.height>0&&footer.bottom<=700&&q('#source').innerText.includes('KST')&&
      q('#policy').innerText&&q('#customize').getBoundingClientRect().height>0&&
      q('#points').children.length===14;
    const out=document.getElementById('m'+f.width);
    out.dataset.ok=String(ok);
    out.textContent=(ok?'통과':'점검 필요')+' · 높이 '+h+'px · 가로 초과 '+x+'px';
  }
}
setInterval(check,350);
</script></main></html>"""
    ).encode()


def main():
    routes = files()
    routes["/"] = ("text/html", page())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get_all("Host") != [f"{HOST}:{PORT}"] or self.path not in routes:
                return self.send_error(404)
            mime, content = routes[self.path]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'",
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer((HOST, PORT), Handler) as server:
        print(f"H5 local frame check http://{HOST}:{PORT}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
