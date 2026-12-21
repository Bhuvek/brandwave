
"""Run:  python server.py   then open http://localhost:8000
Serves sift.html, forwards its Groq calls (so browser network/CORS blocks cannot stop them) and,
when LibreOffice is installed, converts Word/Excel/PowerPoint <-> PDF for the PDF tools.
Standard library only: nothing to install. The Groq key stays on this computer (.env or environment)."""
import logging, threading, os, sys, json, shutil, subprocess, tempfile, webbrowser, urllib.request, urllib.error
from urllib.parse import urlparse, parse_qs
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
UPSTREAM = os.environ.get("GROQ_UPSTREAM", "https://api.groq.com/openai/v1").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))

def _load_key():
    """GROQ_API_KEY from the environment, else from the .env file beside this script."""
    if os.environ.get("GROQ_API_KEY"): return os.environ["GROQ_API_KEY"].strip()
    f = HERE / ".env"
    if f.is_file():
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "GROQ_API_KEY": return v.strip().strip("'\"")
    return ""
KEY = _load_key()

MAX_BODY = 30 * 1024 * 1024
ORIGINS = {f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"}
HOSTS = {o.split("//")[1] for o in ORIGINS}
ROUTES = {("GET", "/groq/models"), ("POST", "/groq/chat/completions")}
SLOTS = threading.BoundedSemaphore(2)  # LibreOffice jobs running at once
log = logging.getLogger("sift")

def _find_soffice():
    for n in ("soffice", "libreoffice"):
        if shutil.which(n): return shutil.which(n)
    for p in (r"C:\Program Files\LibreOffice\program\soffice.exe", r"C:\Program Files (x86)\LibreOffice\program\soffice.exe", "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
        if os.path.exists(p): return p
SOFFICE = _find_soffice()
# target -> (LibreOffice --convert-to value, mime type, import filter used when the source is a PDF)
TARGETS = {
    "pdf": ("pdf", "application/pdf", None),
    "docx": ("docx:MS Word 2007 XML", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "writer_pdf_import"),
    "pptx": ("pptx:Impress MS PowerPoint 2007 XML", "application/vnd.openxmlformats-officedocument.presentationml.presentation", "impress_pdf_import"),
}

def convert(data, name, to):
    flt, _, pdf_in = TARGETS[to]
    ext = (os.path.splitext(name)[1] or ".bin").lower()
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as prof:
        src = Path(d) / ("in" + ext); src.write_bytes(data)
        cmd = [SOFFICE, "-env:UserInstallation=" + Path(prof).as_uri(), "--headless", "--norestore", "--nolockcheck"]
        if ext == ".pdf" and pdf_in: cmd.append("--infilter=" + pdf_in)
        cmd += ["--convert-to", flt, "--outdir", d, str(src)]
        try: subprocess.run(cmd, capture_output=True, timeout=240)
        except subprocess.TimeoutExpired: raise RuntimeError("Conversion timed out. Try a smaller file.")
        out = Path(d) / ("in." + to)
        if not out.is_file() or out.stat().st_size == 0: raise RuntimeError("LibreOffice could not convert this file.")
        return out.read_bytes()

class H(BaseHTTPRequestHandler):
    timeout = 60
    def log_message(self, fmt, *a): log.info(fmt, *a)
    def _allowed(self):
        """Refuse other websites and DNS-rebinding, and oversized or malformed bodies."""
        origin = self.headers.get("Origin")
        if self.headers.get("Host") not in HOSTS or (origin and origin not in ORIGINS):
            self._err(403, "Open Brandwave Innovation from its localhost address."); return False
        n = self.headers.get("Content-Length") or "0"
        if not n.isdigit(): self._err(400, "Bad request."); return False
        if int(n) > MAX_BODY: self._err(413, "File is larger than 30 MB."); return False
        return True
    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        safe = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
        for k, v in {**safe, **(extra or {})}.items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)
    def _err(self, code, msg): self._send(code, json.dumps({"error": {"message": msg}}).encode())
    def _convert(self):
        q = parse_qs(urlparse(self.path).query); to = (q.get("to") or [""])[0]; name = (q.get("name") or ["file"])[0]
        if not SOFFICE: return self._err(501, "LibreOffice was not found. Install it from libreoffice.org and restart server.py.")
        if to not in TARGETS: return self._err(400, "Unsupported conversion.")
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return self._err(400, "No file received.")
        data = self.rfile.read(n)
        if not SLOTS.acquire(blocking=False): return self._err(503, "Busy converting. Try again shortly.")
        try: out = convert(data, name, to)
        except Exception:
            log.exception("conversion failed")
            return self._err(500, "Could not convert this file.")
        finally: SLOTS.release()
        self._send(200, out, TARGETS[to][1])
    def do_GET(self):
        if not self._allowed(): return
        if self.path == "/api/capabilities": return self._send(200, json.dumps({"convert": bool(SOFFICE), "key": bool(KEY)}).encode())
        if self.path in ("/", "/sift.html"):
            return self._send(200, (HERE / "sift.html").read_bytes(), "text/html; charset=utf-8")
        if self.path.startswith("/groq/"): return self._proxy()
        self._send(404, b'{"error":{"message":"Not found"}}')
    def do_POST(self):
        if not self._allowed(): return
        if self.path.startswith("/api/convert"): return self._convert()
        if self.path.startswith("/groq/"): return self._proxy()
        self._send(404, b'{"error":{"message":"Not found"}}')
    def _proxy(self):
        if (self.command, self.path) not in ROUTES: return self._err(404, "Not found")
        n = int(self.headers.get("Content-Length") or 0); data = self.rfile.read(n) if n else None
        req = urllib.request.Request(UPSTREAM + self.path[len("/groq"):], data=data, method=self.command)
        for h in ("Authorization", "Content-Type"):
            if self.headers.get(h): req.add_header(h, self.headers[h])
        if KEY: req.add_header("Authorization", "Bearer " + KEY)  # server key wins; never sent to the browser
        req.add_header("User-Agent", "sift-local-proxy/1.0")
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                self._send(r.status, r.read(), r.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as e:
            extra = {"Retry-After": e.headers["Retry-After"]} if e.headers.get("Retry-After") else {}
            self._send(e.code, e.read(), e.headers.get("Content-Type", "application/json"), extra)
        except Exception as e:
            log.warning("Groq unreachable: %s", e)
            self._err(502, "Server could not reach Groq. Check your internet, VPN or firewall.")

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not (HERE / "sift.html").is_file(): sys.exit("Put server.py in the same folder as sift.html")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"Brandwave Innovation is running at http://localhost:{PORT}  (press Ctrl+C to stop)")
    print("LibreOffice: " + (SOFFICE if SOFFICE else "not found (Word/Excel/PowerPoint conversions fall back to the browser or are disabled)"))
    if not os.environ.get("NO_BROWSER"): webbrowser.open(f"http://localhost:{PORT}")
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
