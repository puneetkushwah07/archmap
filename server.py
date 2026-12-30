import hashlib
import http.server
import json
import re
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

# Optional tree-sitter-cpp support (#4: graceful fallback to hardened brace/scope scanner)
HAS_TREE_SITTER = False
TS_PARSER = None
try:
    import tree_sitter_cpp as tscpp
    from tree_sitter import Language, Parser

    TS_LANGUAGE = Language(tscpp.language())
    try:
        TS_PARSER = Parser(TS_LANGUAGE)
    except TypeError:
        TS_PARSER = Parser()
        TS_PARSER.set_language(TS_LANGUAGE)
    HAS_TREE_SITTER = True
except Exception:
    HAS_TREE_SITTER = False

# Comment-first tag regexes (#3)
RE_BLOCK_START = re.compile(r"^(\s*)//\s*@block\s*:\s*(.+?)\s*$")
RE_BLOCK_END = re.compile(r"^(\s*)//\s*@endblock\s*$")
RE_BLOCK_ID = re.compile(r"\s*\[id:([A-Za-z0-9_\-]+)\]\s*$")

# Live SSE subscribers
subscribers = []
sub_lock = threading.Lock()
last_mtime = 0.0
suppress_watch_until = 0.0


def parse_block_tag(comment_text: str):
    """Extract (clean_comment, optional_id) from '// @block: Summary [id:b_xxx]'."""
    m = RE_BLOCK_ID.search(comment_text)
    if m:
        return comment_text[: m.start()].strip(), m.group(1)
    return comment_text.strip(), None


def parse_comment_blocks(lines: list[str]) -> list[dict]:
    """Scan source lines for // @block: ... and // @endblock tags (supports nesting)."""
    stack = []
    blocks = []
    for idx, line in enumerate(lines, start=1):
        m_start = RE_BLOCK_START.match(line)
        if m_start:
            raw_comment = m_start.group(2)
            comment, explicit_id = parse_block_tag(raw_comment)
            stack.append({
                "startLine": idx,
                "comment": comment or "No comment",
                "explicitId": explicit_id,
                "indent": m_start.group(1),
            })
            continue
        if RE_BLOCK_END.match(line) and stack:
            item = stack.pop()
            if item["explicitId"]:
                bid = item["explicitId"]
            else:
                key = f"{item['startLine']}:{item['comment']}"
                bid = "b_" + hashlib.md5(key.encode("utf-8")).hexdigest()[:6]
            blocks.append({
                "id": bid,
                "startLine": item["startLine"],
                "endLine": idx,
                "comment": item["comment"],
                "color": "",
                "source": "tag",
                "anchor": lines[item["startLine"] - 1].strip()[:48],
            })
    blocks.sort(key=lambda b: (b["startLine"], -(b["endLine"] - b["startLine"])))
    return blocks


def compute_depths_brace_scanner(lines: list[str]) -> list[int]:
    """Hardened brace-depth scanner ignoring strings, raw strings, chars, // and /* */ comments."""
    depth = 0
    depths = []
    in_block_comment = False
    in_raw_str = False
    raw_delim = ""

    for line in lines:
        stripped = line.strip()
        starts_with_close = (not in_block_comment) and (not in_raw_str) and stripped.startswith("}")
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

            if in_raw_str:
                end_tok = f"){raw_delim}\""
                if line.startswith(end_tok, i):
                    in_raw_str = False
                    i += len(end_tok)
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
            if ch == "R" and nxt == '"':
                paren = line.find("(", i + 2)
                if paren != -1:
                    raw_delim = line[i + 2 : paren]
                    in_raw_str = True
                    i = paren + 1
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


def compute_depths_and_scopes(text: str, lines: list[str]) -> tuple[list[int], list[dict]]:
    """Use tree-sitter-cpp when installed; otherwise fall back to hardened brace scanner."""
    if not HAS_TREE_SITTER or TS_PARSER is None:
        return compute_depths_brace_scanner(lines), []

    try:
        tree = TS_PARSER.parse(text.encode("utf-8", errors="replace"))
        root = tree.root_node
        scopes = []
        scope_types = {
            "compound_statement",
            "field_declaration_list",
            "enumerator_list",
            "namespace_definition",
            "function_definition",
            "class_specifier",
            "struct_specifier",
        }
        line_delta = [0] * (len(lines) + 2)

        def walk(node, depth):
            is_block = node.type in {
                "compound_statement",
                "field_declaration_list",
                "enumerator_list",
            }
            if node.type in scope_types:
                s_line = node.start_point[0] + 1
                e_line = node.end_point[0] + 1
                if e_line > s_line:
                    scopes.append({
                        "type": node.type,
                        "startLine": s_line,
                        "endLine": e_line,
                        "depth": depth,
                    })
            if is_block:
                s_line = node.start_point[0] + 1
                e_line = node.end_point[0] + 1
                if s_line + 1 <= e_line - 1:
                    line_delta[s_line + 1] += 1
                    line_delta[e_line] -= 1
                for child in node.children:
                    walk(child, depth + 1)
            else:
                for child in node.children:
                    walk(child, depth)

        walk(root, 0)
        depths = []
        running = 0
        for i in range(1, len(lines) + 1):
            running += line_delta[i]
            depths.append(max(0, running))
        return depths, scopes
    except Exception:
        return compute_depths_brace_scanner(lines), []


def load_sidecar() -> dict:
    if SIDECAR_FILE.exists():
        try:
            data = json.loads(SIDECAR_FILE.read_text(encoding="utf-8"))
            data.setdefault("boxes", [])
            data.setdefault("arrows", [])
            return data
        except Exception:
            pass
    return {"version": 2, "sourceFile": str(TARGET_FILE), "boxes": [], "arrows": []}


def save_sidecar(data: dict) -> None:
    SIDECAR_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def write_target_lines(lines: list[str]) -> None:
    global suppress_watch_until, last_mtime
    suppress_watch_until = time.time() + 1.0
    TARGET_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    last_mtime = TARGET_FILE.stat().st_mtime


def insert_block_tags(start_line: int, end_line: int, comment: str, box_id: str) -> None:
    """Wrap source lines with // @block: <comment> [id:<box_id>] and // @endblock."""
    text = TARGET_FILE.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    s_idx = max(0, start_line - 1)
    e_idx = min(len(lines), end_line)
    if s_idx >= len(lines):
        return
    leading = re.match(r"^(\s*)", lines[s_idx]).group(1)
    clean = comment.strip() or "No comment"
    start_tag = f"{leading}// @block: {clean} [id:{box_id}]"
    end_tag = f"{leading}// @endblock"
    lines.insert(e_idx, end_tag)
    lines.insert(s_idx, start_tag)
    write_target_lines(lines)


def update_block_tag_comment(box_id: str, new_comment: str, fallback_start: int | None = None) -> bool:
    """Update the comment inside // @block: ... matching box_id."""
    text = TARGET_FILE.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    updated = False
    clean = new_comment.strip() or "No comment"

    for i, line in enumerate(lines):
        m = RE_BLOCK_START.match(line)
        if not m:
            continue
        _, explicit_id = parse_block_tag(m.group(2))
        if explicit_id == box_id or (explicit_id is None and fallback_start == i + 1):
            indent = m.group(1)
            lines[i] = f"{indent}// @block: {clean} [id:{box_id}]"
            updated = True
            break

    if updated:
        write_target_lines(lines)
    return updated


def remove_block_tags(box_id: str, fallback_start: int | None = None, fallback_end: int | None = None) -> bool:
    """Remove matching // @block and // @endblock lines from the source file."""
    text = TARGET_FILE.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    tagged = parse_comment_blocks(lines)
    target = next((b for b in tagged if b["id"] == box_id), None)
    if not target and fallback_start and fallback_end:
        target = next((b for b in tagged if b["startLine"] == fallback_start and b["endLine"] == fallback_end), None)
    if not target:
        return False

    e_idx = target["endLine"] - 1
    s_idx = target["startLine"] - 1
    if 0 <= e_idx < len(lines) and RE_BLOCK_END.match(lines[e_idx]):
        lines.pop(e_idx)
    if 0 <= s_idx < len(lines) and RE_BLOCK_START.match(lines[s_idx]):
        lines.pop(s_idx)
    write_target_lines(lines)
    return True


def relocate_boxes(lines: list[str], data: dict) -> bool:
    """Fallback drift relocation for any legacy sidecar-only boxes without @block tags."""
    changed = False
    for box in data.get("boxes", []):
        if box.get("source") == "tag":
            continue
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
    depths, scopes = compute_depths_and_scopes(text, lines)
    data = load_sidecar()

    # Merge sidecar metadata (colors) with live @block/@endblock tags in source (#3)
    meta_by_id = {b["id"]: b for b in data.get("boxes", [])}
    tagged_boxes = parse_comment_blocks(lines)
    tagged_ids = set()

    for tb in tagged_boxes:
        tagged_ids.add(tb["id"])
        meta = meta_by_id.get(tb["id"])
        if meta and meta.get("color"):
            tb["color"] = meta["color"]

    # Keep any legacy untagged sidecar boxes so existing maps do not break
    legacy_boxes = [b for b in data.get("boxes", []) if b["id"] not in tagged_ids and b.get("source") != "tag"]
    if legacy_boxes:
        tmp = {"boxes": legacy_boxes}
        if relocate_boxes(lines, tmp):
            save_sidecar(data)

    merged_boxes = tagged_boxes + legacy_boxes
    merged_boxes.sort(key=lambda b: (b["startLine"], -(b["endLine"] - b["startLine"])))

    return {
        "fileName": TARGET_FILE.name,
        "parserMode": "tree-sitter-cpp" if HAS_TREE_SITTER else "brace-scanner",
        "lines": lines,
        "depths": depths,
        "scopes": scopes,
        "boxes": merged_boxes,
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
            if time.time() < suppress_watch_until:
                continue
            mtime = TARGET_FILE.stat().st_mtime
            if mtime != last_mtime:
                last_mtime = mtime
                notify_subscribers()
        except FileNotFoundError:
            pass


class ArchMapHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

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
            comment = body.get("comment", "").strip() or "No comment"
            box_id = "b_" + hashlib.md5(f"{start}:{end}:{time.time()}".encode()).hexdigest()[:6]

            # Write // @block and // @endblock directly into source file (#3)
            insert_block_tags(start, end, comment, box_id)

            # Store lightweight metadata (color/source) in sidecar JSON
            data["boxes"].append({
                "id": box_id,
                "startLine": start,
                "endLine": end + 2,
                "anchor": f"// @block: {comment}"[:48],
                "comment": comment,
                "color": body.get("color", "").strip(),
                "source": "tag",
            })
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True, "id": box_id})

        elif self.path == "/api/box/update":
            bid = body.get("id")
            existing = next((b for b in data["boxes"] if b["id"] == bid), None)
            new_comment = body.get("comment")
            new_color = body.get("color")

            if new_comment is not None:
                update_block_tag_comment(
                    bid,
                    new_comment,
                    existing["startLine"] if existing else None,
                )

            if existing:
                if new_comment is not None:
                    existing["comment"] = new_comment.strip()
                if new_color is not None:
                    existing["color"] = new_color.strip()
            else:
                data["boxes"].append({
                    "id": bid,
                    "comment": (new_comment or "").strip(),
                    "color": (new_color or "").strip(),
                    "source": "tag",
                })
            save_sidecar(data)
            notify_subscribers()
            self.send_json({"ok": True})

        elif self.path == "/api/box/delete":
            bid = body.get("id")
            existing = next((b for b in data["boxes"] if b["id"] == bid), None)
            remove_block_tags(
                bid,
                existing["startLine"] if existing else None,
                existing["endLine"] if existing else None,
            )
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
    mode = "tree-sitter-cpp" if HAS_TREE_SITTER else "brace-scanner (install tree-sitter + tree-sitter-cpp to upgrade)"
    print(f"ArchMap watching : {TARGET_FILE}")
    print(f"Sidecar JSON     : {SIDECAR_FILE}")
    print(f"Parser mode      : {mode}")
    print(f"Open in Firefox  : http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), ArchMapHandler).serve_forever()
