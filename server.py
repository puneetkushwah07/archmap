import hashlib
import http.server
import json
import socketserver
import sys
import threading
import time
from pathlib import Path

PORT = 8765
HERE = Path(__file__).parent.resolve()

if len(sys.argv) < 2:
    print("Usage: python3 server.py <path/to/file.cpp>")
    sys.exit(1)

TARGET_FILE = Path(sys.argv[1]).resolve()
if not TARGET_FILE.exists():
    print(f"Error: File not found -> {TARGET_FILE}")
    sys.exit(1)

SIDECAR_FILE = TARGET_FILE.with_name(TARGET_FILE.name + ".archmap.json")

# Live SSE subscribers
subscribers = []
sub_lock = threading.Lock()
last_mtime = 0.0


def compute_depths(lines: list[str]) -> list[int]:
    """Brace-depth scanner that ignores strings, chars, // and /* */ comments."""
    depth = 0
    depths = []
    in_block_comment = False

    for line in lines:
        stripped = line.strip()
        starts_with_close = (not in_block_comment) and stripped.startswith("}")
        if starts_with_close:
            depth = max(0, depth - 1)
        depths.append(depth)

        i = 0
        n = len(line)
        in_str = False
        in_char = False
        first_close_skipped = False

        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""

            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue

            if in_str:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
                i += 1
                continue

            if in_char:
                if ch == "\\":
                    i += 2
                    continue
                if ch == "'":
                    in_char = False
                i += 1
                continue

            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch == '"':
                in_str = True
                i += 1
                continue
            if ch == "'":
                in_char = True
                i += 1
                continue

            if ch == "{":
                depth += 1
            elif ch == "}":
                if starts_with_close and not first_close_skipped:
                    first_close_skipped = True
                else:
                    depth = max(0, depth - 1)
            i += 1

    return depths


def load_sidecar() -> dict:
    if SIDECAR_FILE.exists():
        try:
            data = json.loads(SIDECAR_FILE.read_text(encoding="utf-8"))
            data.setdefault("boxes", [])
            data.setdefault("arrows", [])
            return data
        except Exception:
            pass
    return {"version": 1, "sourceFile": str(TARGET_FILE), "boxes": [], "arrows": []}


def save_sidecar(data: dict) -> None:
    SIDECAR_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def relocate_boxes(lines: list[str], data: dict) -> bool:
    """Simple line-drift fallback using first-line anchor snippet."""
    changed = False
    for box in data.get("boxes", []):
        s = box["startLine"] - 1
        e = box["endLine"] - 1
        anchor = box.get("anchor", "")
        if not anchor:
            continue
        if 0 <= s < len(lines) and lines[s].strip().startswith(anchor):
            continue
        span = e - s
        for i, line in enumerate(lines):
            if line.strip().startswith(anchor):
                box["startLine"] = i + 1
                box["endLine"] = min(len(lines), i + 1 + span)
                changed = True
                break
    return changed


def build_state() -> dict:
    text = TARGET_FILE.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    depths = compute_depths(lines)
    data = load_sidecar()
    if relocate_boxes(lines, data):
        save_sidecar(data)
    return {
        "fileName": TARGET_FILE.name,
        "lines": lines,
        "depths": depths,
        "boxes": data.get("boxes", []),
        "arrows": data.get("arrows", []),
    }


def notify_subscribers() -> None:
    payload = f"data: {json.dumps(build_state())}\n\n".encode("utf-8")
    with sub_lock:
        dead = []
        for wfile in subscribers:
            try:
                wfile.write(payload)
                wfile.flush()
            except Exception:
                dead.append(wfile)
        for d in dead:
            subscribers.remove(d)


def watcher_loop() -> None:
    global last_mtime
    last_mtime = TARGET_FILE.stat().st_mtime
    while True:
        time.sleep(0.35)
        try:
            mtime = TARGET_FILE.stat().st_mtime
            if mtime != last_mtime:
                last_mtime = mtime
                notify_subscribers()
        except FileNotFoundError:
            pass


class ArchMapHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Keep terminal clean

    def send_json(self, obj, status=200):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/" or self.path == "/map.html":
            html = (HERE / "map.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
        elif self.path == "/api/state":
            self.send_json(build_state())
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            with sub_lock:
                subscribers.append(self.wfile)
            try:
                while True:
                    time.sleep(10)
            except Exception:
                pass
            finally:
                with sub_lock:
                    if self.wfile in subscribers:
                        subscribers.remove(self.wfile)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        data = load_sidecar()

        if self.path == "/api/box":
            lines = TARGET_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, int(body["startLine"]))
            end = min(len(lines), int(body["endLine"]))
            first = lines[start - 1].strip()[:48]
            box_id = "b_" + hashlib.md5(f"{start}:{end}:{time.time()}".encode()).hexdigest()[:6]
            data["boxes"].append({
                "id": box_id,
                "startLine": start,
                "endLine": end,
                "anchor": first,
                "comment": body.get("comment", "").strip() or "No comment",
                "color": body.get("color", "").strip(),
            })
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True, "id": box_id})

        elif self.path == "/api/box/update":
            for b in data["boxes"]:
                if b["id"] == body.get("id"):
                    if "comment" in body:
                        b["comment"] = body.get("comment", "").strip()
                    if "color" in body:
                        b["color"] = body.get("color", "").strip()
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True})

        elif self.path == "/api/box/delete":
            bid = body.get("id")
            data["boxes"] = [b for b in data["boxes"] if b["id"] != bid]
            data["arrows"] = [a for a in data.get("arrows", []) if a["from"] != bid and a["to"] != bid]
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True})

        elif self.path == "/api/arrow":
            arrows = data.setdefault("arrows", [])
            arr_id = "a_" + hashlib.md5(f"{body['from']}:{body['to']}:{time.time()}".encode()).hexdigest()[:6]
            arrows.append({
                "id": arr_id,
                "from": body["from"],
                "to": body["to"],
                "label": body.get("label", "").strip(),
                "points": body.get("points", []),
            })
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True, "id": arr_id})

        elif self.path == "/api/arrow/update":
            for a in data.get("arrows", []):
                if a["id"] == body.get("id"):
                    if "label" in body:
                        a["label"] = body.get("label", "").strip()
                    if "points" in body:
                        a["points"] = body.get("points", [])
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True})

        elif self.path == "/api/arrow/delete":
            data["arrows"] = [a for a in data.get("arrows", []) if a["id"] != body.get("id")]
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True})

        else:
            self.send_response(404)
            self.end_headers()


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    t = threading.Thread(target=watcher_loop, daemon=True)
    t.start()
    print(f"ArchMap watching : {TARGET_FILE}")
    print(f"Sidecar JSON     : {SIDECAR_FILE}")
    print(f"Open in Firefox  : http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), ArchMapHandler).serve_forever()