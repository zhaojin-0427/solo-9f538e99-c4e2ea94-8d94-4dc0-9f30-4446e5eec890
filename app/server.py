#!/usr/bin/env python3
"""巡天光谱 FITS 通道裁切 Web 服务（仅使用 Python 标准库）。

启动：
    python3 app/server.py                 # 默认数据目录 ./data，端口 8000
    DATA_DIR=/path/to/fits PORT=8080 python3 app/server.py

接口：
    GET /                      工作台页面（列出只读目录中的 FITS 文件）
    GET /api/files            文件清单 JSON
    GET /healthz              健康检查
    GET /raw?file=<name>      下载目录中的原始 FITS（样表原件等）
    GET /crop?file=<n>&ch1=<a>&ch2=<b>
                               校验并流式下载裁切后的可独立打开 FITS 子表；
                               源光谱越界/截断时返回 422 JSON，含原行号。
"""

from __future__ import annotations

import html as html_lib
import json
import os
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

import fitscrop  # noqa: E402

REPO_ROOT = APP_DIR.parent
FITS_EXTS = {".fits", ".fit", ".fts"}
SAMPLE_NAME = "overlap_heap_sample.fits"


def resolve_data_dir() -> Path:
    env_dir = os.environ.get("DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if Path("/data").is_dir():
        return Path("/data")
    return REPO_ROOT / "data"


DATA_DIR = resolve_data_dir()
HOST = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT = int(os.environ.get("PORT", "8000") or "8000")


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            if unit == "B":
                return f"{n} B"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} GiB"


def list_fits_files() -> list[Path]:
    try:
        paths = [p for p in DATA_DIR.iterdir()
                 if p.is_file() and p.suffix.lower() in FITS_EXTS]
    except FileNotFoundError:
        return []
    return sorted(paths, key=lambda p: p.name.lower())


def resolve_data_file(name: str) -> Path:
    if not name or "\x00" in name or "/" in name or "\\" in name:
        raise RequestError(400, "非法的文件名：只允许选择数据目录中的单个文件")
    if name in (".", "..") or name.startswith(".."):
        raise RequestError(400, "非法的文件名：不允许目录跳转")
    base = DATA_DIR.resolve()
    target = (base / name).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise RequestError(400, "文件路径超出只读数据目录")
    if not target.is_file():
        raise RequestError(404, f"数据目录中找不到文件：{name}")
    if target.suffix.lower() not in FITS_EXTS:
        raise RequestError(400, "仅支持 FITS 文件（.fits/.fit/.fts）")
    return target


def parse_channel(value: str | None, label: str) -> int:
    if value is None or not value.strip():
        raise RequestError(400, f"请填写{label}（从 1 开始的整数通道号）")
    try:
        ch = int(value.strip())
    except ValueError:
        raise RequestError(400, f"{label}必须是整数通道号，收到：{value!r}")
    if ch < 1:
        raise RequestError(400, f"{label}从 1 开始（含），收到：{ch}")
    return ch


INDEX_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>巡天光谱通道裁切工作台</title>
<style>
  :root { --bg:#0e1420; --panel:#172033; --panel2:#1d2942; --line:#2c3a58;
          --ink:#e8eefc; --muted:#9fb0d0; --accent:#5ec8ff; --accent2:#7cf0c8;
          --warn:#ffb454; --err:#ff6b6b; --ok:#54d18a; --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",system-ui,sans-serif;
         background:radial-gradient(1200px 600px at 80% -10%,#1b2c4d 0%,var(--bg) 55%); color:var(--ink); line-height:1.6; }
  .wrap { max-width:1040px; margin:0 auto; padding:28px 20px 64px; }
  header.hero { display:flex; gap:18px; align-items:flex-end; flex-wrap:wrap; margin-bottom:22px; }
  .badge { display:inline-block; font-size:12px; letter-spacing:.12em; color:#06121f;
           background:linear-gradient(90deg,var(--accent),var(--accent2)); border-radius:999px;
           padding:3px 12px; font-weight:700; }
  h1 { font-size:28px; margin:10px 0 6px; letter-spacing:.02em; }
  .sub { color:var(--muted); max-width:760px; margin:0; }
  .grid { display:grid; grid-template-columns:1.25fr .75fr; gap:18px; align-items:start; }
  @media (max-width:860px){ .grid { grid-template-columns:1fr; } }
  .card { background:linear-gradient(180deg,var(--panel) 0%,#141c2e 100%); border:1px solid var(--line);
          border-radius:14px; padding:20px 22px; box-shadow:0 10px 30px rgba(0,0,0,.28); margin-bottom:18px; }
  .card h2 { font-size:17px; margin:0 0 14px; display:flex; align-items:center; gap:8px; }
  .card h2 .dot { width:9px; height:9px; border-radius:50%; background:var(--accent); box-shadow:0 0 10px var(--accent); }
  label.field { display:block; font-size:13px; color:var(--muted); margin-bottom:7px; }
  select, input[type=number] { width:100%; background:var(--panel2); color:var(--ink); border:1px solid var(--line);
          border-radius:9px; padding:10px 12px; font-size:15px; font-family:inherit; outline:none; }
  select:focus, input:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(94,200,255,.15); }
  .row2 { display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-top:14px; }
  .hint { font-size:12.5px; color:var(--muted); margin:12px 0 0; }
  .hint code, .mono { font-family:var(--mono); font-size:12.5px; background:#0c1322; border:1px solid var(--line);
          padding:1px 6px; border-radius:6px; color:#cfe3ff; }
  button.primary { margin-top:18px; width:100%; cursor:pointer; border:0; border-radius:10px; padding:13px 18px;
          font-size:16px; font-weight:700; color:#06121f;
          background:linear-gradient(90deg,var(--accent),var(--accent2)); transition:transform .06s ease, filter .15s; }
  button.primary:hover { filter:brightness(1.08); }
  button.primary:active { transform:translateY(1px); }
  button.primary:disabled { opacity:.6; cursor:wait; }
  .btnlink { display:inline-block; cursor:pointer; text-decoration:none; text-align:center; border-radius:9px;
          padding:9px 14px; font-size:14px; font-weight:600; border:1px solid var(--accent); color:var(--accent);
          background:rgba(94,200,255,.08); transition:background .15s; }
  .btnlink:hover { background:rgba(94,200,255,.18); }
  .btnlink.ghost { border-color:var(--line); color:var(--muted); background:transparent; }
  .btnlink.ghost:hover { color:var(--ink); border-color:var(--muted); }
  .actions { display:flex; gap:10px; flex-wrap:wrap; margin-top:14px; }
  .alert { display:none; margin-top:14px; border-radius:10px; padding:12px 14px; font-size:14px; white-space:pre-wrap;
          border:1px solid; }
  .alert.err { display:block; background:rgba(255,107,107,.10); border-color:rgba(255,107,107,.45); color:#ffd2d2; }
  .alert.ok { display:block; background:rgba(84,209,138,.10); border-color:rgba(84,209,138,.4); color:#c9f5dd; }
  .rows { margin-top:8px; display:flex; flex-wrap:wrap; gap:6px; }
  .chip { font-family:var(--mono); font-size:12.5px; background:rgba(255,107,107,.18); border:1px solid rgba(255,107,107,.5);
          color:#ffd9d9; border-radius:999px; padding:1px 10px; }
  table.files { width:100%; border-collapse:collapse; font-size:13.5px; }
  table.files th { text-align:left; color:var(--muted); font-weight:600; padding:7px 8px; border-bottom:1px solid var(--line); }
  table.files td { padding:8px; border-bottom:1px solid rgba(44,58,88,.55); vertical-align:middle; }
  table.files tr:last-child td { border-bottom:0; }
  table.files a { color:var(--accent); text-decoration:none; }
  table.files a:hover { text-decoration:underline; }
  .star { color:var(--warn); }
  .note-list { margin:8px 0 0; padding-left:20px; color:var(--muted); font-size:13.5px; }
  .note-list li { margin:5px 0; }
  footer { margin-top:26px; color:#6f82a8; font-size:12.5px; text-align:center; }
  .curl { margin-top:10px; font-family:var(--mono); font-size:12px; color:#9fb0d0; word-break:break-all;
          background:#0c1322; border:1px solid var(--line); border-radius:9px; padding:10px 12px; }
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <span class="badge">FITS · BINTABLE · 流式裁切</span>
      <h1>巡天光谱通道裁切工作台</h1>
      <p class="sub">值班员从只读目录选择一整夜的 FITS 光谱表，填写首末通道号（从 1 起、含首尾），
        服务逐时点按各行自身通道数裁切，保留行序与时间戳，下载可独立打开的 FITS 子表。</p>
    </div>
  </header>

  <div class="grid">
    <div>
      <section class="card">
        <h2><span class="dot"></span>裁切区间</h2>
        <form id="cropForm" action="/crop" method="get">
          <label class="field" for="file">选择只读目录中的 FITS 文件</label>
          <select id="file" name="file" required>
            __FILE_OPTIONS__
          </select>
          <div class="row2">
            <div>
              <label class="field" for="ch1">首通道号（从 1 起，含）</label>
              <input id="ch1" name="ch1" type="number" min="1" step="1" value="1" inputmode="numeric" required>
            </div>
            <div>
              <label class="field" for="ch2">末通道号（含）</label>
              <input id="ch2" name="ch2" type="number" min="1" step="1" value="120" inputmode="numeric" required>
            </div>
          </div>
          <button class="primary" id="submitBtn" type="submit">下载 FITS 子表</button>
          <p class="hint">通道号按每一行光谱自己的通道数裁切；与区间无交集的行保留时间戳、光谱留空。
            若任一源光谱堆引用越界或文件截断，页面会报出<b style="color:var(--err)">原行号</b>且本次不发成品。</p>
          <div id="alertBox" class="alert" role="alert"></div>
        </form>
        <div class="curl">命令行示例：<br>curl -OJ "http://&lt;服务地址&gt;/crop?file=__SAMPLE_NAME__&amp;ch1=10&amp;ch2=120"</div>
      </section>

      <section class="card">
        <h2><span class="dot" style="background:var(--accent2);box-shadow:0 0 10px var(--accent2)"></span>
          光谱堆引用交叠样表（随页面附带）</h2>
        <p class="hint" style="margin-top:0">样表文件：<code>__SAMPLE_NAME__</code>（__SAMPLE_SIZE__）。
          表中 6 个时点的 <code>1PI</code> 光谱堆描述符包含<b>相互交叠</b>的堆区间，并有两行指向完全相同的源字节。
          裁切产物的堆只收裁下来的字节，并按源字节取并集、同一源字节只存一份（交叠引用通过共享输出堆偏移保留）。</p>
        <div class="actions">
          <a class="btnlink" href="/raw?file=__SAMPLE_NAME__" target="_blank" rel="noopener">下载样表原件</a>
          <button class="btnlink" type="button" id="useSampleBtn">用样表试裁（通道 10–120）</button>
        </div>
      </section>
    </div>

    <div>
      <section class="card">
        <h2><span class="dot" style="background:var(--warn);box-shadow:0 0 10px var(--warn)"></span>
          只读目录文件（__FILE_COUNT__）</h2>
        <table class="files">
          <thead><tr><th>文件</th><th style="text-align:right">大小</th><th></th></tr></thead>
          <tbody>
          __FILE_ROWS__
          </tbody>
        </table>
        <ul class="note-list">
          <li>输入限定：空主 HDU + 一个二进制表，仅 <code>1K</code> 时间戳与 <code>1PI</code> 光谱两列，无缩放。</li>
          <li>成品头注记 <code>ORIGCH1</code> / <code>ORIGCH2</code> 记录所选区间的原起始/结束通道号。</li>
          <li>裁切与下载全程分块流式处理，不把堆数据读入内存。</li>
        </ul>
      </section>
    </div>
  </div>

  <footer>
    巡天值班员工具 · Python 标准库实现 · 可通过 Docker Compose 启动（<code>docker compose up --build</code>）
  </footer>
</div>

<script>
(function () {
  var form = document.getElementById('cropForm');
  var box = document.getElementById('alertBox');
  var btn = document.getElementById('submitBtn');
  var fileSel = document.getElementById('file');
  var ch1Input = document.getElementById('ch1');
  var ch2Input = document.getElementById('ch2');
  var sampleName = "__SAMPLE_NAME__";

  function showError(message, rows) {
    box.className = 'alert err';
    var html = String(message).replace(/[&<>]/g, function (c) {
      return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c];
    });
    if (rows && rows.length) {
      html += '\\n问题原行号：';
      html += '<div class="rows">' + rows.map(function (r) {
        return '<span class="chip">第 ' + Number(r) + ' 行</span>';
      }).join('') + '</div>';
    }
    box.innerHTML = html;
  }
  function showOk(message) {
    box.className = 'alert ok';
    box.textContent = message;
  }
  function clearAlert() { box.className = 'alert'; box.textContent = ''; box.innerHTML = ''; }

  document.getElementById('useSampleBtn').addEventListener('click', function () {
    if (!Array.prototype.some.call(fileSel.options, function (o) { return o.value === sampleName; })) {
      showError('只读目录中未找到交叠样表 ' + sampleName);
      return;
    }
    fileSel.value = sampleName;
    ch1Input.value = '10';
    ch2Input.value = '120';
    form.requestSubmit();
  });

  form.addEventListener('submit', async function (ev) {
    ev.preventDefault();
    clearAlert();
    var params = new URLSearchParams(new FormData(form)).toString();
    btn.disabled = true;
    var oldText = btn.textContent;
    btn.textContent = '正在逐行校验并流式裁切…';
    try {
      var resp = await fetch('/crop?' + params, { headers: { 'Accept': 'application/fits, application/json' } });
      if (!resp.ok) {
        var msg = '裁切请求失败（HTTP ' + resp.status + '）';
        var rows = [];
        try {
          var j = await resp.json();
          if (j && j.error) { msg = j.error; rows = j.rows || []; }
        } catch (e) { /* non-JSON error body */ }
        showError(msg, rows);
        return;
      }
      var blob = await resp.blob();
      var name = 'cropped.fits';
      var disp = resp.headers.get('Content-Disposition') || '';
      var m = /filename\*=UTF-8''([^;]+)/i.exec(disp) || /filename="?([^";]+)"?/i.exec(disp);
      if (m) { try { name = decodeURIComponent(m[1]); } catch (e) { name = m[1]; } }
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(url); }, 30000);
      var mib = (blob.size / 1048576).toFixed(2);
      showOk('成品已下载：' + name + '（' + mib + ' MiB）。该 FITS 可独立打开。');
    } catch (err) {
      showError('网络或服务异常：' + (err && err.message ? err.message : err));
    } finally {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  });
})();
</script>
</body>
</html>
"""


def render_index(files: list[Path]) -> bytes:
    sample_path = DATA_DIR / SAMPLE_NAME
    sample_size = human_size(sample_path.stat().st_size) \
        if sample_path.is_file() else "未随目录提供"

    options: list[str] = []
    rows: list[str] = []
    for p in files:
        is_sample = p.name == SAMPLE_NAME
        quoted = urllib.parse.quote(p.name, safe="")
        safe_name = html_lib.escape(p.name, quote=True)
        label = p.name + ("　★ 交叠引用样表" if is_sample else "")
        selected = " selected" if is_sample else ""
        # Option value keeps the raw name; the browser/URLSearchParams
        # performs proper percent-encoding on submit.
        options.append(
            f'            <option value="{safe_name}"{selected}>'
            f'{html_lib.escape(label)}</option>')
        star = (' <span class="star">★ 样表</span>' if is_sample else "")
        rows.append(
            "          <tr>"
            f'<td class="mono">{safe_name}{star}</td>'
            f'<td style="text-align:right;white-space:nowrap">'
            f'{human_size(p.stat().st_size)}</td>'
            f'<td><a href="/raw?file={quoted}">原件</a></td>'
            "</tr>")
    if not options:
        options.append(
            '            <option value="">（数据目录中没有 FITS 文件）</option>')
        rows.append(
            '          <tr><td colspan="3" style="color:var(--muted)">'
            f"数据目录 {html_lib.escape(str(DATA_DIR))} 中未发现 "
            ".fits/.fit/.fts 文件</td></tr>")

    page = (INDEX_TEMPLATE
            .replace("__FILE_OPTIONS__", "\n".join(options))
            .replace("__FILE_ROWS__", "\n".join(rows))
            .replace("__FILE_COUNT__", str(len(files)))
            .replace("__SAMPLE_NAME__", SAMPLE_NAME)
            .replace("__SAMPLE_SIZE__", sample_size))
    return page.encode("utf-8")


class CropHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FitsCrop/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(
            f"[fits-crop] {self.address_string()} {fmt % args}\n")

    # -- response helpers --------------------------------------------------
    def _send(self, status: int, content_type: str, body: bytes,
              extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    # -- routing -----------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def _dispatch(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        try:
            if path == "/":
                files = list_fits_files()
                self._send(200, "text/html; charset=utf-8", render_index(files))
                return
            if path == "/healthz":
                self._send_json(200, {"ok": True, "data_dir": str(DATA_DIR),
                                     "files": len(list_fits_files())})
                return
            if path == "/api/files":
                files = [{"name": p.name, "size": p.stat().st_size}
                         for p in list_fits_files()]
                self._send_json(200, {"ok": True, "data_dir": str(DATA_DIR),
                                      "sample": SAMPLE_NAME, "files": files})
                return
            if path == "/favicon.ico":
                self._send(204, "image/x-icon", b"")
                return
            if path == "/raw":
                self._handle_raw(qs)
                return
            if path == "/crop":
                self._handle_crop(qs)
                return
            self._send_json(404, {"ok": False, "error": f"未找到路径：{path}"})
        except RequestError as e:
            self._send_json(e.status, {"ok": False, "error": str(e)})
        except fitscrop.CropError as e:
            self._send_json(e.status, {"ok": False, "error": str(e),
                                       "rows": e.rows})
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("client disconnected")
        except Exception:  # noqa: BLE001 - never crash the server on a request
            traceback.print_exc()
            try:
                self._send_json(500, {"ok": False, "error": "服务内部错误"})
            except Exception:
                pass

    # -- endpoints ---------------------------------------------------------
    def _params_from_request(self, qs: dict[str, list[str]]) -> dict[str, str]:
        params = {k: v[0] for k, v in qs.items() if v}
        if self.command == "POST":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if 0 < length <= 1 << 20:
                raw = self.rfile.read(length)
                ctype = self.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    try:
                        data = json.loads(raw.decode("utf-8"))
                        if isinstance(data, dict):
                            params.update({k: str(v) for k, v in data.items()})
                    except (ValueError, UnicodeDecodeError):
                        pass
                else:
                    form = urllib.parse.parse_qs(
                        raw.decode("utf-8", "replace"), keep_blank_values=True)
                    for k, v in form.items():
                        if v:
                            params[k] = v[0]
        return params

    def _handle_raw(self, qs: dict[str, list[str]]) -> None:
        params = self._params_from_request(qs)
        name = params.get("file", "")
        path = resolve_data_file(name)
        size = path.stat().st_size
        ascii_name = path.name.encode("ascii", "replace").decode("ascii")
        self.send_response(200)
        self.send_header("Content-Type", "application/fits")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{ascii_name}"')
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(fitscrop.COPY_CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("client closed during raw download")

    def _handle_crop(self, qs: dict[str, list[str]]) -> None:
        params = self._params_from_request(qs)
        name = params.get("file", "")
        ch1 = parse_channel(params.get("ch1"), "首通道号")
        ch2 = parse_channel(params.get("ch2"), "末通道号")
        if ch1 > ch2:
            raise RequestError(400,
                               f"首通道号 {ch1} 大于末通道号 {ch2}；区间应满足 "
                               "1 ≤ 首通道 ≤ 末通道")
        path = resolve_data_file(name)

        # All parsing/validation/planning happens before any response byte,
        # so an invalid source yields the JSON error and no product.
        plan = fitscrop.build_plan(path, ch1, ch2)

        download_name = fitscrop.safe_download_name(plan.source_name, ch1, ch2)
        self.send_response(200)
        self.send_header("Content-Type", "application/fits")
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{download_name}"')
        self.send_header("Content-Length", str(plan.total_bytes()))
        self.send_header("X-Original-Channel-Start", str(ch1))
        self.send_header("X-Original-Channel-End", str(ch2))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.log_message(
            "crop ok file=%s ch=%d-%d rows=%d heap=%d bytes components=%d "
            "out=%d bytes",
            plan.source_name, ch1, ch2, plan.nrows, plan.heap_total,
            len(plan.components), plan.total_bytes())
        try:
            fitscrop.stream_crop(plan, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("client closed during crop download")
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def main() -> None:
    if not DATA_DIR.is_dir():
        sys.stderr.write(
            f"[fits-crop] WARNING: data directory does not exist: {DATA_DIR}\n")
    files = list_fits_files()
    server = ThreadingHTTPServer((HOST, PORT), CropHandler)
    server.daemon_threads = True
    sys.stderr.write(
        f"[fits-crop] listening on http://{HOST}:{PORT} "
        f"data_dir={DATA_DIR} fits_files={len(files)}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n[fits-crop] shutting down\n")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
