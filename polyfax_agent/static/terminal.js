"use strict";
/* A small ANSI terminal over a localhost WebSocket. It draws with classes and the CSSOM only, so it runs under
   style-src 'self'. It covers what a shell, git and pytest use: cursor movement, erasing, scroll regions,
   colours, and the alternate screen. */
(function (root) {
  const $ = (id) => document.getElementById(id);
  const SCROLLBACK = 2000;
  const BLANK = { ch: " ", a: "" };

  class Screen {
    constructor(cols, rows, onScroll, reply) {
      this.cols = cols;
      this.rows = rows;
      this.onScroll = onScroll;
      this.reply = reply;
      this.reset();
    }
    reset() {
      this.lines = Array.from({ length: this.rows }, () => this.blankLine());
      this.x = 0;
      this.y = 0;
      this.top = 0;
      this.bottom = this.rows - 1;
      this.attr = { fg: null, bg: null, bold: false, dim: false, italic: false, under: false, inverse: false };
      this.key = "";
      this.saved = [0, 0];
      this.alternate = null;
      this.state = "ground";
      this.params = "";
      this.cursorVisible = true;
      this.appCursor = false;
      this.bracketed = false;
      this.dirty = new Set(this.lines.keys());
    }
    blankLine() {
      return Array.from({ length: this.cols }, () => BLANK);
    }
    resize(cols, rows) {
      const fit = (line) => (line.length >= cols ? line.slice(0, cols) : line.concat(Array(cols - line.length).fill(BLANK)));
      this.cols = cols;
      this.lines = this.lines.map(fit);
      while (this.lines.length > rows) {
        if (this.y > 0) { this.onScroll(this.lines.shift()); this.y -= 1; } else this.lines.pop();
      }
      while (this.lines.length < rows) this.lines.push(this.blankLine());
      this.rows = rows;
      this.top = 0;
      this.bottom = rows - 1;
      this.x = Math.min(this.x, cols - 1);
      this.y = Math.min(this.y, rows - 1);
      this.dirty = new Set(this.lines.keys());
    }
    touch(row) { this.dirty.add(row); }
    scrollUp(count = 1) {
      for (let i = 0; i < count; i += 1) {
        const [gone] = this.lines.splice(this.top, 1);
        if (this.top === 0 && !this.alternate) this.onScroll(gone);
        this.lines.splice(this.bottom, 0, this.blankLine());
      }
      for (let r = this.top; r <= this.bottom; r += 1) this.touch(r);
    }
    scrollDown(count = 1) {
      for (let i = 0; i < count; i += 1) {
        this.lines.splice(this.bottom, 1);
        this.lines.splice(this.top, 0, this.blankLine());
      }
      for (let r = this.top; r <= this.bottom; r += 1) this.touch(r);
    }
    lineFeed() {
      if (this.y === this.bottom) this.scrollUp();
      else this.y = Math.min(this.rows - 1, this.y + 1);
    }
    put(ch) {
      if (this.x >= this.cols) { this.x = 0; this.lineFeed(); }
      this.lines[this.y][this.x] = { ch, a: this.key };
      this.touch(this.y);
      this.x += 1;
    }
    move(x, y) {
      this.touch(this.y);
      this.x = Math.max(0, Math.min(this.cols - 1, x));
      this.y = Math.max(0, Math.min(this.rows - 1, y));
      this.touch(this.y);
    }
    erase(row, from, to) {
      for (let c = from; c < to && c < this.cols; c += 1) this.lines[row][c] = BLANK;
      this.touch(row);
    }
    write(text) {
      for (const ch of text) this.feed(ch);
    }
    feed(ch) {
      const code = ch.codePointAt(0);
      if (this.state === "osc") {
        if (code === 7) this.state = "ground";
        else if (code === 27) this.state = "oscEnd";
        return;
      }
      if (this.state === "oscEnd") { this.state = "ground"; return; }
      if (this.state === "charset") { this.state = "ground"; return; }
      if (this.state === "esc") { this.escape(ch); return; }
      if (this.state === "csi") {
        if (code >= 0x40 && code <= 0x7e) { this.state = "ground"; this.csi(ch, this.params); }
        else this.params += ch;
        return;
      }
      if (code === 27) this.state = "esc";
      else if (code === 13) this.move(0, this.y);
      else if (code === 10 || code === 11 || code === 12) { this.touch(this.y); this.lineFeed(); this.touch(this.y); }
      else if (code === 8) this.move(this.x - 1, this.y);
      else if (code === 9) this.move((Math.floor(this.x / 8) + 1) * 8, this.y);
      else if (code >= 32 && code !== 127) this.put(ch);
    }
    escape(ch) {
      this.state = "ground";
      if (ch === "[") { this.state = "csi"; this.params = ""; }
      else if (ch === "]") this.state = "osc";
      else if (ch === "(" || ch === ")") this.state = "charset";
      else if (ch === "7") this.saved = [this.x, this.y];
      else if (ch === "8") this.move(this.saved[0], this.saved[1]);
      else if (ch === "D") this.lineFeed();
      else if (ch === "E") { this.x = 0; this.lineFeed(); }
      else if (ch === "M") { if (this.y === this.top) this.scrollDown(); else this.move(this.x, this.y - 1); }
      else if (ch === "c") this.reset();
    }
    csi(final, raw) {
      const priv = raw.startsWith("?");
      const args = raw.replace(/^[?>!]/, "").split(";").map((v) => (v === "" ? 0 : parseInt(v, 10) || 0));
      const n = Math.max(1, args[0]);
      if (priv) {
        if (final !== "h" && final !== "l") return;
        const on = final === "h";
        for (const mode of args) {
          if (mode === 25) this.cursorVisible = on;
          else if (mode === 1) this.appCursor = on;
          else if (mode === 2004) this.bracketed = on;
          else if (mode === 1049 || mode === 47 || mode === 1047) this.useAlternate(on);
        }
        return;
      }
      if (raw.startsWith(">") || raw.startsWith("!")) return;
      switch (final) {
        case "A": this.move(this.x, this.y - n); break;
        case "B": case "e": this.move(this.x, this.y + n); break;
        case "C": case "a": this.move(this.x + n, this.y); break;
        case "D": this.move(this.x - n, this.y); break;
        case "E": this.move(0, this.y + n); break;
        case "F": this.move(0, this.y - n); break;
        case "G": case "`": this.move(n - 1, this.y); break;
        case "d": this.move(this.x, n - 1); break;
        case "H": case "f": this.move(Math.max(1, args[1] || 1) - 1, n - 1); break;
        case "J":
          if (args[0] === 0) { this.erase(this.y, this.x, this.cols); for (let r = this.y + 1; r < this.rows; r += 1) this.erase(r, 0, this.cols); }
          else if (args[0] === 1) { for (let r = 0; r < this.y; r += 1) this.erase(r, 0, this.cols); this.erase(this.y, 0, this.x + 1); }
          else for (let r = 0; r < this.rows; r += 1) this.erase(r, 0, this.cols);
          break;
        case "K":
          if (args[0] === 0) this.erase(this.y, this.x, this.cols);
          else if (args[0] === 1) this.erase(this.y, 0, this.x + 1);
          else this.erase(this.y, 0, this.cols);
          break;
        case "X": this.erase(this.y, this.x, this.x + n); break;
        case "P": {
          const line = this.lines[this.y];
          line.splice(this.x, n);
          while (line.length < this.cols) line.push(BLANK);
          this.touch(this.y);
          break;
        }
        case "@": {
          const line = this.lines[this.y];
          line.splice(this.x, 0, ...Array(Math.min(n, this.cols)).fill(BLANK));
          line.length = this.cols;
          this.touch(this.y);
          break;
        }
        case "L": case "M": {
          if (this.y < this.top || this.y > this.bottom) break;
          const top = this.top;
          this.top = this.y;
          const keep = this.alternate;
          this.alternate = keep || true;
          if (final === "L") this.scrollDown(n); else this.scrollUp(n);
          this.alternate = keep;
          this.top = top;
          break;
        }
        case "S": this.scrollUp(n); break;
        case "T": this.scrollDown(n); break;
        case "r":
          this.top = Math.max(0, n - 1);
          this.bottom = Math.min(this.rows - 1, (args[1] || this.rows) - 1);
          this.move(0, 0);
          break;
        case "s": this.saved = [this.x, this.y]; break;
        case "u": this.move(this.saved[0], this.saved[1]); break;
        case "n": if (args[0] === 6) this.reply(`\x1b[${this.y + 1};${this.x + 1}R`); break;
        case "m": this.sgr(args); break;
        default: break;
      }
    }
    useAlternate(on) {
      if (on && !this.alternate) {
        this.alternate = { lines: this.lines, x: this.x, y: this.y };
        this.lines = Array.from({ length: this.rows }, () => this.blankLine());
        this.x = 0;
        this.y = 0;
      } else if (!on && this.alternate) {
        const main = this.alternate;
        this.alternate = null;
        this.lines = main.lines;
        this.resize(this.cols, this.rows);
        this.x = Math.min(main.x, this.cols - 1);
        this.y = Math.min(main.y, this.rows - 1);
      }
      this.dirty = new Set(this.lines.keys());
    }
    sgr(args) {
      const a = this.attr;
      for (let i = 0; i < args.length; i += 1) {
        const v = args[i];
        if (v === 0) Object.assign(a, { fg: null, bg: null, bold: false, dim: false, italic: false, under: false, inverse: false });
        else if (v === 1) a.bold = true;
        else if (v === 2) a.dim = true;
        else if (v === 3) a.italic = true;
        else if (v === 4) a.under = true;
        else if (v === 7) a.inverse = true;
        else if (v === 22) { a.bold = false; a.dim = false; }
        else if (v === 23) a.italic = false;
        else if (v === 24) a.under = false;
        else if (v === 27) a.inverse = false;
        else if (v >= 30 && v <= 37) a.fg = v - 30;
        else if (v === 39) a.fg = null;
        else if (v >= 40 && v <= 47) a.bg = v - 40;
        else if (v === 49) a.bg = null;
        else if (v >= 90 && v <= 97) a.fg = v - 82;
        else if (v >= 100 && v <= 107) a.bg = v - 100;
        else if (v === 38 || v === 48) {
          let colour = null;
          if (args[i + 1] === 5) { colour = indexed(args[i + 2] || 0); i += 2; }
          else if (args[i + 1] === 2) { colour = `rgb(${args[i + 2] || 0},${args[i + 3] || 0},${args[i + 4] || 0})`; i += 4; }
          if (v === 38) a.fg = colour; else a.bg = colour;
        }
      }
      this.key = [a.fg ?? "", a.bg ?? "", a.bold ? 1 : "", a.dim ? 1 : "", a.italic ? 1 : "", a.under ? 1 : "", a.inverse ? 1 : ""].join("|");
      if (this.key === "||||||") this.key = "";
    }
  }

  function indexed(n) {
    if (n < 16) return n;
    if (n >= 232) { const v = 8 + (n - 232) * 10; return `rgb(${v},${v},${v})`; }
    const c = n - 16;
    const level = (x) => (x ? 55 + x * 40 : 0);
    return `rgb(${level(Math.floor(c / 36))},${level(Math.floor(c / 6) % 6)},${level(c % 6)})`;
  }

  function span(text, key, cursor) {
    const node = document.createElement("span");
    node.textContent = text;
    if (key) {
      const [fg, bg, bold, dim, italic, under, inverse] = key.split("|");
      if (inverse) node.classList.add("t-inverse");
      if (bold) node.classList.add("t-bold");
      if (dim) node.classList.add("t-dim");
      if (italic) node.classList.add("t-italic");
      if (under) node.classList.add("t-under");
      if (fg) { if (fg.startsWith("rgb")) node.style.color = fg; else node.classList.add(`fg${fg}`); }
      if (bg) { if (bg.startsWith("rgb")) node.style.backgroundColor = bg; else node.classList.add(`bg${Number(bg) % 8}`); }
    }
    if (cursor) node.classList.add("t-cursor");
    return node;
  }

  function draw(row, line, cursorAt) {
    row.textContent = "";
    let last = line.length;
    while (last > 0 && line[last - 1].ch === " " && !line[last - 1].a) last -= 1;
    if (cursorAt >= 0) last = Math.max(last, cursorAt + 1);
    let text = "";
    let key = null;
    const flush = () => { if (text) row.append(span(text, key, false)); text = ""; };
    for (let c = 0; c < last; c += 1) {
      const cell = line[c];
      if (c === cursorAt) { flush(); row.append(span(cell.ch, cell.a, true)); key = null; continue; }
      if (cell.a !== key) { flush(); key = cell.a; }
      text += cell.ch;
    }
    flush();
  }

  const view = { screen: null, socket: null, projectId: "", workspace: "", history: null, port: null, rows: [], queued: false, ticket: "" };

  function measure() {
    const probe = $("term-measure").getBoundingClientRect();
    const box = $("term-screen");
    const width = probe.width / 10 || 7.2;
    const cols = Math.max(20, Math.floor((box.clientWidth - 16) / width));
    const rows = Math.max(3, Math.floor(box.clientHeight / 16));
    return [cols, rows];
  }

  function build() {
    const host = $("term-rows");
    host.textContent = "";
    view.history = document.createElement("div");
    view.port = document.createElement("div");
    host.append(view.history, view.port);
    view.rows = [];
  }

  function scrolled(line) {
    const row = document.createElement("div");
    row.className = "term-row";
    draw(row, line, -1);
    view.history.append(row);
    while (view.history.childElementCount > SCROLLBACK) view.history.firstChild.remove();
  }

  function paint() {
    view.queued = false;
    const screen = view.screen;
    while (view.rows.length < screen.rows) {
      const row = document.createElement("div");
      row.className = "term-row";
      view.port.append(row);
      view.rows.push(row);
      screen.dirty.add(view.rows.length - 1);
    }
    while (view.rows.length > screen.rows) view.rows.pop().remove();
    const focused = document.activeElement === $("term-screen");
    screen.dirty.add(screen.y);
    for (const r of screen.dirty) {
      if (r < screen.rows) draw(view.rows[r], screen.lines[r], r === screen.y && screen.cursorVisible && focused ? Math.min(screen.x, screen.cols - 1) : -1);
    }
    screen.dirty = new Set();
    $("term-screen").scrollTop = $("term-screen").scrollHeight;
  }

  function schedule() {
    if (!view.queued) { view.queued = true; requestAnimationFrame(paint); }
  }

  function send(message) {
    if (view.socket && view.socket.readyState === WebSocket.OPEN) view.socket.send(JSON.stringify(message));
  }
  const input = (data) => send({ type: "input", data });

  function connect() {
    if (view.socket && view.socket.readyState <= WebSocket.OPEN) return;
    build();
    const [cols, rows] = measure();
    view.screen = new Screen(cols, rows, scrolled, input);
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const query = new URLSearchParams({ project_id: view.projectId, cols: String(cols), rows: String(rows) });
    if (view.ticket) query.set("ticket", view.ticket);
    const socket = new WebSocket(`${scheme}://${location.host}/api/v1/terminal/ws?${query}`);
    view.socket = socket;
    view.connectedTo = view.workspace;
    socket.addEventListener("message", (event) => { view.screen.write(event.data); schedule(); });
    socket.addEventListener("close", () => {
      if (view.socket !== socket) return;
      view.screen.write("\r\n[terminal closed - reopen the drawer to start a new shell]\r\n");
      schedule();
    });
    socket.addEventListener("open", () => { markDirectory(); schedule(); });
  }

  function resize() {
    if (!view.screen || !$("terminal").classList.contains("open")) return;
    const [cols, rows] = measure();
    if (cols === view.screen.cols && rows === view.screen.rows) return;
    view.screen.resize(cols, rows);
    send({ type: "resize", cols, rows });
    schedule();
  }

  function toggle(force) {
    const panel = $("terminal");
    const open = force === undefined ? !panel.classList.contains("open") : force;
    panel.classList.toggle("open", open);
    if (!open) {
      panel.style.height = "";
      if (panel.contains(document.activeElement)) document.activeElement.blur();
    }
    $("term-expand").setAttribute("aria-expanded", String(open));
    if (open) {
      connect();
      requestAnimationFrame(() => { resize(); $("term-screen").focus(); });
    }
  }

  const quote = (path) => `'${path.replace(/'/g, "'\\''")}'`;

  function markDirectory() {
    const elsewhere = view.socket && view.connectedTo !== view.workspace;
    $("term-cd").classList.toggle("primary-btn", Boolean(elsewhere));
    $("term-cwd").textContent = view.workspace ? view.workspace.split("/").slice(-2).join("/") : "no workspace";
  }

  function run(command) {
    toggle(true);
    const go = () => input(`\x15${command}\r`);
    if (view.socket.readyState === WebSocket.OPEN) go();
    else view.socket.addEventListener("open", () => setTimeout(go, 150), { once: true });
  }

  const KEYS = { Enter: "\r", Backspace: "\x7f", Tab: "\t", Escape: "\x1b", Delete: "\x1b[3~", Insert: "\x1b[2~", PageUp: "\x1b[5~", PageDown: "\x1b[6~" };
  const ARROWS = { ArrowUp: "A", ArrowDown: "B", ArrowRight: "C", ArrowLeft: "D", Home: "H", End: "F" };

  function keydown(event) {
    if (event.ctrlKey && event.key === "`") return;
    if (event.metaKey) return;
    const selection = String(window.getSelection());
    if (event.ctrlKey && event.key.toLowerCase() === "c" && (event.shiftKey || selection)) return;
    if (event.ctrlKey && event.key.toLowerCase() === "v") return;
    let data = null;
    if (ARROWS[event.key]) data = `\x1b${view.screen && view.screen.appCursor ? "O" : "["}${ARROWS[event.key]}`;
    else if (KEYS[event.key]) data = event.shiftKey && event.key === "Tab" ? "\x1b[Z" : KEYS[event.key];
    else if (event.ctrlKey && event.key.length === 1) {
      const code = event.key.toUpperCase().charCodeAt(0);
      if (code >= 64 && code <= 95) data = String.fromCharCode(code - 64);
      else if (event.key === " ") data = "\x00";
    } else if (event.key.length === 1) data = event.altKey ? `\x1b${event.key}` : event.key;
    if (data === null) return;
    event.preventDefault();
    event.stopPropagation();
    input(data);
  }

  function init() {
    const box = $("term-screen");
    box.addEventListener("keydown", keydown);
    box.addEventListener("paste", (event) => {
      event.preventDefault();
      const text = event.clipboardData.getData("text").replace(/\r?\n/g, "\r");
      input(view.screen && view.screen.bracketed ? `\x1b[200~${text}\x1b[201~` : text);
    });
    box.addEventListener("focus", () => view.screen && schedule());
    box.addEventListener("blur", () => { if (view.screen) { view.screen.dirty.add(view.screen.y); schedule(); } });
    $("term-expand").addEventListener("click", () => toggle());
    $("term-clear").addEventListener("click", () => {
      if (!view.screen) return;
      build();
      view.screen.reset();
      input("\x0c");
      schedule();
    });
    $("term-tall").addEventListener("click", () => {
      $("terminal").style.height = "";
      $("terminal").classList.toggle("tall");
      toggle(true);
    });
    $("term-cd").addEventListener("click", () => {
      if (!view.workspace) return;
      run(`cd ${quote(view.workspace)}`);
      view.connectedTo = view.workspace;
      markDirectory();
    });
    $("term-git").addEventListener("click", () => run("git status"));
    $("term-resize").addEventListener("pointerdown", (event) => {
      event.preventDefault();
      const startY = event.clientY;
      const startHeight = $("terminal").getBoundingClientRect().height;
      const drag = (move) => {
        const height = Math.max(120, Math.min(window.innerHeight * 0.7, startHeight + startY - move.clientY));
        $("terminal").style.height = `${height}px`;
      };
      const stop = () => { window.removeEventListener("pointermove", drag); window.removeEventListener("pointerup", stop); resize(); };
      window.addEventListener("pointermove", drag);
      window.addEventListener("pointerup", stop);
    });
    new ResizeObserver(() => requestAnimationFrame(resize)).observe($("term-screen"));
  }

  root.PolyfaxTerminal = Object.freeze({
    init,
    toggle,
    run,
    // A server behind a preview or proxy address asks for this on the socket.
    setTicket(ticket) { view.ticket = ticket || ""; },
    setWorkspace(projectId, path) {
      view.projectId = projectId || "";
      view.workspace = path || "";
      markDirectory();
    },
    // The visible text, for tests and for copying.
    text: () => $("term-rows").innerText,
  });
})(window);
