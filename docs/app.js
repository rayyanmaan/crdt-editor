// Interactive parts of the crdt-editor write-up.
// These are small browser simulations of the ideas. The real system is the
// Python code in the repo.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const NS = "http://www.w3.org/2000/svg";
function svgEl(tag, attrs = {}, parent) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
function store(key, val) {
  try { if (val === undefined) return localStorage.getItem(key); localStorage.setItem(key, val); } catch (e) { return null; }
}

// ---------------------------------------------------------------------------
// A tiny RGA, with the same insert rule as rga.py
// IDs are [lamport, replica]. Bigger lamport wins; ties go to the bigger name.
// ---------------------------------------------------------------------------
const ROOT = [0, ""];
const idKey = (id) => id[0] + ":" + id[1];
function cmpId(a, b) { return a[0] !== b[0] ? a[0] - b[0] : (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0); }

class MiniRGA {
  constructor(name) { this.name = name; this.nodes = [{ id: ROOT, char: "" }]; this.clock = 0; }
  has(id) { return this.nodes.some((n) => idKey(n.id) === idKey(id)); }
  // Apply an insert. Returns false if its anchor isn't here yet.
  apply(op) {
    if (this.has(op.id)) return true; // a duplicate changes nothing
    const at = this.nodes.findIndex((n) => idKey(n.id) === idKey(op.after));
    if (at < 0) return false;
    this.clock = Math.max(this.clock, op.id[0]);
    let i = at + 1;
    while (i < this.nodes.length && cmpId(this.nodes[i].id, op.id) > 0) i++; // skip bigger IDs
    this.nodes.splice(i, 0, { id: op.id, char: op.char, by: op.id[1] });
    return true;
  }
  // What rga.py does with the causal buffer off: missing anchor, guess the start.
  guess(op) { if (!this.apply(op)) this.apply({ ...op, after: ROOT }); }
  insertEnd(char) {
    const last = this.nodes[this.nodes.length - 1];
    const op = { id: [this.clock + 1, this.name], after: last.id, char };
    this.apply(op);
    return op;
  }
  text() { return this.nodes.slice(1).map((n) => n.char).join(""); }
}

// ---------------------------------------------------------------------------
// Page chrome: theme, progress bar, contents, draft marks, lightbox
// ---------------------------------------------------------------------------
(function chrome() {
  const saved = store("theme");
  if (saved) document.documentElement.dataset.theme = saved;
  $("#themeBtn").addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme
      ? document.documentElement.dataset.theme === "dark"
      : matchMedia("(prefers-color-scheme: dark)").matches;
    const next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    store("theme", next);
  });

  const hide = $("#hideDraft");
  if (hide) hide.addEventListener("click", () => document.body.classList.add("hide-draft"));

  const bar = $("#progress");
  const links = $$(".toc a");
  const sections = links.map((a) => $(a.getAttribute("href")));
  function onScroll() {
    const h = document.documentElement;
    bar.style.width = (100 * h.scrollTop / Math.max(1, h.scrollHeight - h.clientHeight)) + "%";
    let current = 0;
    sections.forEach((s, i) => { if (s && s.getBoundingClientRect().top < 140) current = i; });
    // The last section is too short to reach the top, so mark it once we hit the bottom.
    if (h.scrollTop + h.clientHeight >= h.scrollHeight - 4) current = sections.length - 1;
    links.forEach((a, i) => a.classList.toggle("active", i === current));
  }
  addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  // Click a screenshot to see it full size.
  document.addEventListener("click", (e) => {
    const img = e.target.closest("figure img");
    if (!img) return;
    const box = document.createElement("div");
    box.className = "lightbox";
    box.innerHTML = `<img src="${img.src}" alt="">`;
    box.addEventListener("click", () => box.remove());
    document.body.appendChild(box);
  });
  addEventListener("keydown", (e) => { if (e.key === "Escape") $$(".lightbox").forEach((b) => b.remove()); });

  // Screenshot tabs
  $$("[data-tabs]").forEach((group) => {
    const fig = group.nextElementSibling;
    const img = $("img", fig), cap = $("figcaption", fig);
    $$(".tab", group).forEach((t) => t.addEventListener("click", () => {
      $$(".tab", group).forEach((x) => x.classList.toggle("on", x === t));
      img.src = t.dataset.src; cap.textContent = t.dataset.cap;
    }));
  });

  // Before/after slider: drag the handle (or anywhere on the image), or use the arrow keys.
  $$(".compare").forEach((box) => {
    const knob = $(".knob", box);
    let pos = 50, frame = 0;
    const apply = () => { frame = 0; box.style.setProperty("--pos", pos + "%"); knob.setAttribute("aria-valuenow", Math.round(pos)); };
    const setPos = (p) => { pos = Math.min(100, Math.max(0, p)); if (!frame) frame = requestAnimationFrame(apply); };
    const fromX = (clientX) => { const r = box.getBoundingClientRect(); return 100 * (clientX - r.left) / r.width; };
    box.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      box.setPointerCapture(e.pointerId);
      // A click on the image glides there; grabbing the handle follows the pointer exactly.
      box.classList.toggle("animate", !e.target.closest(".knob"));
      box.classList.add("dragging");
      setPos(fromX(e.clientX));
    });
    box.addEventListener("pointermove", (e) => {
      if (!box.classList.contains("dragging")) return;
      box.classList.remove("animate");
      setPos(fromX(e.clientX));
    });
    const stop = () => box.classList.remove("dragging");
    box.addEventListener("pointerup", stop);
    box.addEventListener("pointercancel", stop);
    knob.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        box.classList.add("animate");
        setPos(pos + (e.key === "ArrowLeft" ? -5 : 5));
      }
    });
  });

  // Hero video: pause button, and respect reduced motion.
  const hv = $("#heroVideo"), hb = $("#heroPause");
  if (hv && hb) {
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) { hv.removeAttribute("autoplay"); hv.pause(); hb.textContent = "Play"; }
    hb.addEventListener("click", () => {
      if (hv.paused) { hv.play(); hb.textContent = "Pause"; } else { hv.pause(); hb.textContent = "Play"; }
    });
  }

  // Meme slots: put a Giphy (or any image) link in data-gif and it shows up.
  $$(".meme").forEach((m) => {
    if (!m.dataset.gif) return;
    const cap = (m.dataset.caption || "").replace(/"/g, "&quot;");
    m.innerHTML = `<img src="${m.dataset.gif}" alt="${cap}" width="${m.dataset.w}" height="${m.dataset.h}" style="aspect-ratio:${m.dataset.w}/${m.dataset.h};height:auto" loading="lazy"><div class="cap">${cap}<span class="via"> · <a href="${m.dataset.page}">via GIPHY</a></span></div>`;
  });
})();

// ---------------------------------------------------------------------------
// Code blocks: line numbers, highlighted lines, simple Python colouring
// ---------------------------------------------------------------------------
(function codeBlocks() {
  const KW = /\b(def|class|if|else|elif|return|raise|for|in|not|is|None|True|False|import|from|while|break|and|or|async|await|with|self)\b/g;
  function colour(line) {
    const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    // split off a trailing comment first
    let code = line, comment = "";
    const m = line.match(/^((?:[^"'#]|"[^"]*"|'[^']*')*)(#.*)$/);
    if (m) { code = m[1]; comment = m[2]; }
    let out = "";
    let last = 0;
    const strRe = /(f?"""[^]*?"""|f?"[^"]*"|'[^']*')/g;
    let s;
    while ((s = strRe.exec(code))) {
      out += esc(code.slice(last, s.index)).replace(KW, '<span class="tk-k">$1</span>');
      out += `<span class="tk-s">${esc(s[0])}</span>`;
      last = s.index + s[0].length;
    }
    out += esc(code.slice(last)).replace(KW, '<span class="tk-k">$1</span>');
    if (comment) out += `<span class="tk-c">${esc(comment)}</span>`;
    return out;
  }
  $$(".code").forEach((block) => {
    const pre = $("pre", block);
    const start = +block.dataset.start || 1;
    const hl = new Set((block.dataset.hl || "").split(",").filter(Boolean).map(Number));
    const isShell = block.dataset.file === "terminal";
    const lines = pre.textContent.replace(/\n$/, "").split("\n");
    let inDoc = false; // inside a docstring that spans lines
    pre.innerHTML = lines.map((l, i) => {
      const n = start + i;
      const esc = l.replace(/&/g, "&amp;").replace(/</g, "&lt;");
      const quotes = (l.match(/"""/g) || []).length;
      let body;
      if (isShell) body = esc.replace(/(#.*)$/, '<span class="tk-c">$1</span>');
      else if (inDoc || quotes % 2 === 1) body = `<span class="tk-s">${esc}</span>`;
      else body = colour(l);
      if (quotes % 2 === 1) inDoc = !inDoc;
      return `<span class="row${hl.has(n) ? " hl" : ""}"><span class="ln">${isShell ? "$" : n}</span>${body}</span>`;
    }).join("");
    const bar = document.createElement("div");
    bar.className = "code-bar";
    bar.innerHTML = `<span class="dots"><i></i><i></i><i></i></span><span class="file">${block.dataset.file}</span>` +
      (block.dataset.link ? `<a href="${block.dataset.link}">view on GitHub</a>` : "");
    block.prepend(bar);
  });
})();

// ---------------------------------------------------------------------------
// Background: server vs no server
// ---------------------------------------------------------------------------
(function topo() {
  const svg = $("#topoSvg");
  const pos = { A: [90, 60], B: [430, 60], C: [260, 210], S: [260, 105] };
  const R = { A: 24, B: 24, C: 24, S: 32 };
  const text = {
    server: "A's edit goes to the server first. The server decides its place in the one order everyone shares, then sends it to B and C.",
    p2p: "A sends its edit straight to B and C. Nobody decides the order, and the data structure is designed so the order of arrival doesn't matter.",
    down: "The server is down, so A's edit has nowhere to go and nobody can safely edit until it's back. In the no-server design there is no single machine to lose, and replicas that can reach each other keep going.",
  };
  let mode = "server", run = 0, layer, nodeEls;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const ease = (t) => (t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);

  // Move a dot from the edge of node a to the edge of node b. Dots sit under
  // the nodes, so they never draw on top of a circle.
  function travel(a, b, id, ms = 750) {
    const [ax, ay] = pos[a], [bx, by] = pos[b];
    const len = Math.hypot(bx - ax, by - ay), dx = (bx - ax) / len, dy = (by - ay) / len;
    const x0 = ax + dx * (R[a] + 10), y0 = ay + dy * (R[a] + 10);
    const x1 = bx - dx * (R[b] + 10), y1 = by - dy * (R[b] + 10);
    const dot = svgEl("circle", { r: 6, class: "pk", cx: x0, cy: y0 }, layer);
    return new Promise((done) => {
      const t0 = performance.now();
      (function frame(now) {
        if (id !== run) { dot.remove(); return done(null); }
        const k = ease(Math.min(1, (now - t0) / ms));
        dot.setAttribute("cx", x0 + (x1 - x0) * k);
        dot.setAttribute("cy", y0 + (y1 - y0) * k);
        if (k < 1) requestAnimationFrame(frame); else done(dot);
      })(t0);
    });
  }
  function arrive(dot, n) {
    if (!dot) return;
    dot.classList.add("gone");
    setTimeout(() => dot.remove(), 300);
    nodeEls[n].classList.add("hit");
    setTimeout(() => nodeEls[n].classList.remove("hit"), 450);
  }

  async function loop(id) {
    while (id === run) {
      if (mode === "server") {
        arrive(await travel("A", "S", id), "S");
        await sleep(250);
        const [b, c] = await Promise.all([travel("S", "B", id), travel("S", "C", id)]);
        arrive(b, "B"); arrive(c, "C");
      } else if (mode === "p2p") {
        const [b, c] = await Promise.all([travel("A", "B", id), travel("A", "C", id)]);
        arrive(b, "B"); arrive(c, "C");
      } else {
        const dot = await travel("A", "S", id);
        if (dot) { dot.classList.add("refused"); setTimeout(() => dot.remove(), 600); }
      }
      await sleep(1100);
    }
  }

  function draw() {
    const id = ++run;
    svg.innerHTML = "";
    svg.classList.toggle("is-down", mode === "down");
    const useServer = mode !== "p2p";
    const lines = svgEl("g", {}, svg);
    layer = svgEl("g", {}, svg);
    const nodes = svgEl("g", {}, svg);
    const edges = useServer ? [["A", "S"], ["B", "S"], ["C", "S"]] : [["A", "B"], ["A", "C"], ["B", "C"]];
    edges.forEach(([a, b]) => svgEl("line", { x1: pos[a][0], y1: pos[a][1], x2: pos[b][0], y2: pos[b][1] }, lines));
    nodeEls = {};
    (useServer ? ["A", "B", "C", "S"] : ["A", "B", "C"]).forEach((n) => {
      const g = svgEl("g", { class: "n" + (n === "S" ? " server" : "") }, nodes);
      svgEl("circle", { cx: pos[n][0], cy: pos[n][1], r: R[n] }, g);
      svgEl("text", { x: pos[n][0], y: pos[n][1] }, g).textContent = n === "S" ? "Server" : n;
      nodeEls[n] = g;
    });
    if (mode === "down") svgEl("text", { x: pos.S[0] + 46, y: pos.S[1], class: "offline" }, nodes).textContent = "offline";
    $("#topoOut").textContent = text[mode];
    loop(id);
  }
  $$("[data-topo]").forEach((b) => b.addEventListener("click", () => {
    mode = b.dataset.topo;
    $$("[data-topo]").forEach((x) => x.classList.toggle("on", x === b));
    draw();
  }));
  draw();
})();

// ---------------------------------------------------------------------------
// Architecture diagram
// ---------------------------------------------------------------------------
(function arch() {
  const svg = $("#archSvg");
  const defs = svgEl("defs", {}, svg);
  const m = svgEl("marker", { id: "arrow", viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse" }, defs);
  svgEl("path", { d: "M0,0 L10,5 L0,10 z", fill: "var(--muted)" }, m);

  const info = {
    A: "Replica A runs replica.py as its own process, with its own memory and its own folder on disk. It applies its own edits at once, saves them, then sends them to every peer. Every second it sends each peer a heartbeat and its version vector.",
    B: "Replica B runs the same code as A with a different name and port. No replica is special. Any of them can go down and the rest keep working.",
    C: "Replica C is the same again. The system runs anywhere from 2 to 10 of these.",
    proxy: "The proxy (proxy.py) is the dashed box. Every one-way link (A→B, B→A, ...) is its own little server here. A sends to B by connecting to the A→B port, and the proxy passes each message on, unless it has been told to cut, drop, duplicate, delay or reorder.",
    sup: "The supervisor (run.py) starts each replica as a separate OS process, can kill one with SIGKILL and restart it, and serves the dashboard. It never touches the document itself.",
    link: "Each arrow is a one-way link, a websocket connection used only for sending. Two replicas have two links, one each way, so one direction can fail while the other keeps working.",
  };

  // The network box and its label (the label is clickable too)
  svgEl("rect", { x: 16, y: 14, width: 608, height: 214, rx: 14, class: "net" }, svg);
  const pg = svgEl("g", { class: "node", "data-k": "proxy" }, svg);
  svgEl("rect", { x: 32, y: 3, width: 168, height: 22, rx: 11, class: "tagbox" }, pg);
  svgEl("text", { x: 116, y: 18, "text-anchor": "middle", class: "nettext" }, pg).textContent = "proxy.py · fake network";

  const W = 160, H = 54;
  const box = { A: [60, 52], B: [420, 52], C: [240, 156] };
  const center = (k) => [box[k][0] + W / 2, box[k][1] + H / 2];
  // How far along a line (from point p, direction d) it leaves box k, with a gap around the box.
  function exitT(k, px, py, dx, dy, gap) {
    const [x, y] = box[k];
    const tx = dx > 0 ? (x + W + gap - px) / dx : dx < 0 ? (x - gap - px) / dx : Infinity;
    const ty = dy > 0 ? (y + H + gap - py) / dy : dy < 0 ? (y - gap - py) / dy : Infinity;
    return Math.min(tx, ty);
  }
  const links = svgEl("g", {}, svg);
  [["A", "B"], ["B", "A"], ["A", "C"], ["C", "A"], ["B", "C"], ["C", "B"]].forEach(([a, b]) => {
    const [ax, ay] = center(a), [bx, by] = center(b);
    const len = Math.hypot(bx - ax, by - ay), dx = (bx - ax) / len, dy = (by - ay) / len;
    const ox = -dy * 6, oy = dx * 6; // each direction gets its own lane
    const px = ax + ox, py = ay + oy;
    const t0 = exitT(a, px, py, dx, dy, 6);                 // where it leaves a
    const t1 = len - exitT(b, bx + ox, by + oy, -dx, -dy, 8); // where it would enter b
    const g = svgEl("g", { class: "node", "data-k": "link" }, links);
    const pts = { x1: px + dx * t0, y1: py + dy * t0, x2: px + dx * t1, y2: py + dy * t1 };
    svgEl("line", { ...pts, class: "link" }, g);
    svgEl("line", { ...pts, stroke: "transparent", "stroke-width": 12 }, g);
  });
  Object.entries(box).forEach(([k, [x, y]]) => {
    const g = svgEl("g", { class: "node", "data-k": k }, svg);
    svgEl("rect", { x, y, width: W, height: H, rx: 10 }, g);
    svgEl("text", { x: x + W / 2, y: y + 23, "text-anchor": "middle" }, g).textContent = "Replica " + k;
    svgEl("text", { x: x + W / 2, y: y + 40, "text-anchor": "middle", class: "s" }, g).textContent = "own process, own disk log";
  });
  const sg = svgEl("g", { class: "node", "data-k": "sup" }, svg);
  svgEl("rect", { x: 190, y: 248, width: 260, height: 46, rx: 10 }, sg);
  svgEl("text", { x: 320, y: 268, "text-anchor": "middle" }, sg).textContent = "Supervisor (run.py)";
  svgEl("text", { x: 320, y: 284, "text-anchor": "middle", class: "s" }, sg).textContent = "starts, kills, restarts · serves the dashboard";

  $$(".node", svg).forEach((g) => g.addEventListener("click", () => {
    $$(".node", svg).forEach((x) => x.classList.toggle("on", x === g));
    $("#archOut").innerHTML = info[g.dataset.k];
  }));
})();

// ---------------------------------------------------------------------------
// 3.1 Positions vs IDs
// ---------------------------------------------------------------------------
(function idDemo() {
  const reps = $("#idReps"), out = $("#idOut");
  function show(a, b, note, cls) {
    reps.innerHTML = [["A", a], ["B", b]].map(([n, t]) =>
      `<div class="rep"><h5>Replica ${n}</h5><div class="doc">${t}</div></div>`).join("");
    out.className = "out " + (cls || "");
    out.innerHTML = note;
  }
  const start = () => show("cat", "cts", "Before they swap edits, A has <b>cat</b> and B has <b>cts</b>.");
  $$("[data-mode]", $("#idDemo")).forEach((b) => b.addEventListener("click", () => {
    $$("[data-mode]", $("#idDemo")).forEach((x) => x.classList.toggle("on", x === b && b.dataset.mode !== "reset"));
    if (b.dataset.mode === "reset") return start();
    if (b.dataset.mode === "index") {
      show("ca<u>s</u>t", "cats",
        "A gets B's edit \"insert s at index 2\" and puts it after <b>ca</b>, giving <b>cast</b>. B gets \"insert a at index 1\" and gets <b>cats</b>. Same two edits, different text, and nothing will ever fix it.", "bad");
    } else {
      const a = new MiniRGA("A"), bb = new MiniRGA("B");
      const base = [{ id: [1, "X"], after: ROOT, char: "c" }, { id: [2, "X"], after: [1, "X"], char: "t" }];
      base.forEach((o) => { a.apply(o); bb.apply(o); });
      const opA = { id: [3, "A"], after: [1, "X"], char: "a" }, opB = { id: [3, "B"], after: [2, "X"], char: "s" };
      a.apply(opA); a.apply(opB); bb.apply(opB); bb.apply(opA);
      show(a.text(), bb.text(),
        "Now the edits say \"insert a right after the c\" and \"insert s right after the t\". Those characters are the same on both copies, whatever else has changed. Both get <b>cats</b>.", "good");
    }
  }));
  start();
})();

// ---------------------------------------------------------------------------
// 3.3 One annotated line of ops.log
// ---------------------------------------------------------------------------
(function walLine() {
  const parts = [
    ['{"op": {', null],
    ['"after": [2, "A#1794395222181"]', "<b>after</b> is the ID of the character this one goes right after. Here that is (2, A#...), A's second character. This anchor is what makes positions unnecessary."],
    [", ", null],
    ['"char": "t"', "<b>char</b> is the character that was typed."],
    [", ", null],
    ['"id": [3, "A#1794395222181"]', "<b>id</b> is this character's permanent ID. 3 is the Lamport timestamp. <b>A#1794395222181</b> is replica A plus its incarnation number, which changes on every restart, so a restarted A can never reuse an old ID."],
    [", ", null],
    ['"kind": "insert"', "<b>kind</b> is either insert or delete. A delete only has a <b>target</b>, which is the ID of the character to turn into a tombstone."],
    ["}, ", null],
    ['"origin": "A#1794395222181"', "<b>origin</b> is the replica (and the run of it) that made this edit. It can be any replica, because a replica logs everything it hears and can pass on other replicas' edits too."],
    [", ", null],
    ['"seq": 3', "<b>seq</b> says this is the 3rd edit from that origin. <b>(origin, seq)</b> is the edit's unique name, used to ignore duplicates, and it's what version vectors count."],
    ["}", null],
  ];
  const box = $("#walLine");
  box.innerHTML = parts.map(([t, info], i) => info ? `<span class="part" data-i="${i}">${t}</span>` : `<span>${t}</span>`).join("");
  $$(".part", box).forEach((p) => {
    const show = () => {
      $$(".part", box).forEach((x) => x.classList.toggle("on", x === p));
      $("#walOut").innerHTML = parts[p.dataset.i][1];
    };
    p.addEventListener("click", show);
    p.addEventListener("mouseenter", show);
  });
})();

// ---------------------------------------------------------------------------
// 3.4 File map
// ---------------------------------------------------------------------------
(function fileMap() {
  const files = [
    ["The text", [
      ["rga.py", 291, "RGA, with characters that have IDs, inserts after an ID, tombstones, and the tie-break on IDs. The docstring has the full argument for why it converges."],
      ["fugue.py", 317, "Fugue and FugueMax, which store the text as a tree, so each run of typing stays in one branch and two people's words don't interleave."],
      ["blocks.py", 144, "Keeps the characters in blocks, so finding \"the 5,000th visible character\" doesn't mean walking the whole document. Added for performance in December."],
      ["lww.py", 71, "The last-writer-wins baseline. The whole text is one value, and the newest replaces everything. Used to show what losing edits looks like."],
    ]],
    ["Delivery and disk", [
      ["causal.py", 300, "The layer between the network and the CRDT. It holds the log of every edit, the causal buffer, version vectors, and working out what a peer is missing."],
      ["storage.py", 253, "The write-ahead log (ops.log with fsync), meta.json, the incarnation counter, and the rules for half-written or damaged logs."],
      ["protocol.py", 70, "The format of every message on the wire, with checks so a malformed message is refused and can't crash a replica."],
    ]],
    ["Processes and network", [
      ["replica.py", 741, "One replica process, with the websocket server, one outgoing link per peer, heartbeats, the sync loop, and handling edits from the dashboard."],
      ["proxy.py", 313, "The fake network. Every one-way link is its own little server that can cut, drop, duplicate, delay or reorder messages."],
      ["run.py", 268, "The supervisor. It starts each replica as its own OS process, kills and restarts them, and serves the dashboard."],
      ["config.py", 107, "Ports, timings (heartbeat 1 s, suspect after 3 s), batch size (200) and size limits."],
      ["dashboard.html", 561, "The browser dashboard, with every replica's view side by side plus the network controls."],
    ]],
    ["Warm-up CRDTs", [
      ["gcounter.py", 69, "G-Counter, where each replica only increases its own slot. Merge takes the biggest value per slot."],
      ["orset.py", 102, "OR-Set, a set where an add and a remove at the same time resolve as add-wins."],
    ]],
    ["Measuring", [
      ["measure.py", 725, "The load test from the results section. It replays the trace into 5 replicas with a partition, a kill and a restart, then checks every accepted edit and records the numbers."],
      ["bench.py", 357, "Single-process speed benchmarks for each slow path, used before and after the performance work."],
      ["traces.py", 218, "Loads the Eg-walker editing trace and checks it against a plain-string replay after every edit."],
      ["scenarios.py", 224, "Runs the same scenarios on RGA, FugueMax and last-writer-wins and prints the comparison table in the section on converging vs correct."],
    ]],
    ["Tests", [
      ["tests/", 6876, "33 test files and about 2,200 tests, including unit tests of each CRDT, tests with separate processes that break the network on purpose, and Hypothesis random histories."],
    ]],
  ];
  const list = $("#fileList"), detail = $("#fileDetail");
  const max = 741;
  files.forEach(([group, items]) => {
    const g = document.createElement("li");
    g.innerHTML = `<div class="group">${group}</div>`;
    list.appendChild(g);
    items.forEach(([name, lines, what]) => {
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.innerHTML = `<span>${name}</span><span class="lines">${lines.toLocaleString()} lines</span>`;
      b.addEventListener("click", () => {
        $$("button", list).forEach((x) => x.classList.toggle("on", x === b));
        const link = name === "tests/" ? "tree/main/tests" : "blob/main/" + name;
        detail.innerHTML = `<h5>${name}</h5><div class="bar-lines" style="width:${Math.min(100, 100 * lines / max)}%"></div>
          <p style="margin:0 0 10px">${what}</p><a href="https://github.com/rayyanmaan/crdt-editor/${link}">Open on GitHub</a>`;
      });
      li.appendChild(b);
      list.appendChild(li);
    });
  });
  $("button", list).click();
})();

// ---------------------------------------------------------------------------
// 4.1 Version vectors
// ---------------------------------------------------------------------------
(function vvDemo() {
  const v = { A: { A: 5, B: 3, C: 4 }, B: { A: 2, B: 6, C: 4 } };
  const grid = $("#vvGrid"), out = $("#vvOut");
  function render() {
    grid.innerHTML = ["A", "B"].map((who) => `<div class="vv"><h5>Replica ${who}'s version vector</h5>${["A", "B", "C"].map((o) =>
      `<div class="vv-row"><span>${o}'s edits: 1 to</span><span class="stepper"><button data-w="${who}" data-o="${o}" data-d="-1" aria-label="less">−</button><span>${v[who][o]}</span><button data-w="${who}" data-o="${o}" data-d="1" aria-label="more">+</button></span></div>`).join("")}</div>`).join("");
    $$("button", grid).forEach((b) => b.addEventListener("click", () => {
      const { w, o, d } = b.dataset;
      v[w][o] = Math.max(0, Math.min(12, v[w][o] + +d));
      render();
    }));
    const lines = [];
    for (const [from, to] of [["A", "B"], ["B", "A"]]) {
      const send = ["A", "B", "C"].filter((o) => v[from][o] > v[to][o])
        .map((o) => v[from][o] - v[to][o] === 1 ? `${o}'s edit ${v[from][o]}` : `${o}'s edits ${v[to][o] + 1} to ${v[from][o]}`);
      lines.push(send.length ? `${to} is missing ${send.join(" and ")}, so ${from} sends ${send.length > 1 || send[0].includes("edits") ? "them" : "it"}.` : `${from} has nothing new for ${to}.`);
    }
    const same = ["A", "B", "C"].every((o) => v.A[o] === v.B[o]);
    out.className = "out" + (same ? " good" : "");
    out.innerHTML = same ? "Both vectors match, so the two replicas hold exactly the same edits. Nothing to send." : lines.join("<br>") +
      `<br><span style="font-size:13px;color:var(--muted)">Notice A can send C's edits to B. A replica passes on everything it has, including other replicas' edits.</span>`;
  }
  $("#vvSync").addEventListener("click", () => {
    ["A", "B", "C"].forEach((o) => { const m = Math.max(v.A[o], v.B[o]); v.A[o] = m; v.B[o] = m; });
    render();
  });
  render();
})();

// ---------------------------------------------------------------------------
// 4.2 Crash at any step
// ---------------------------------------------------------------------------
(function walDemo() {
  const orders = {
    safe: ["Make the edit in memory", "Write it to ops.log and fsync", "Send it to the peers", "Reply \"accepted\""],
    unsafe: ["Make the edit in memory", "Reply \"accepted\"", "Send it to the peers", "Write it to ops.log"],
  };
  const results = {
    safe: [
      ["good", "The edit is gone, but nobody was ever told it was accepted. Both guarantees still hold. The user sees an error and types it again."],
      ["good", "The edit is on disk. On restart the replica reads it back from ops.log and sends it out. Nothing lost."],
      ["good", "On disk and probably with the peers too. On restart it's reloaded, and peers ignore the copy they already have."],
      ["good", "Everything's done. Safe."],
    ],
    unsafe: [
      ["good", "The edit is gone, but nobody was told it was accepted. Fine so far."],
      ["bad", "The user was told \"accepted\", but the edit only existed in memory and nobody else has it. It's gone for good, so guarantee 2 is broken."],
      ["bad", "If the link was down (say, a partition), the send went nowhere and the edit is gone even though the user was told it was accepted. And if a peer did get it, the author restarts without its own edit."],
      ["good", "It got all the way to disk, so this one is safe. But you can't choose when a crash happens."],
    ],
  };
  let order = "safe";
  const steps = $("#walSteps"), out = $("#walResult");
  function render(crashAt = -1) {
    steps.innerHTML = orders[order].map((t, i) => `<div class="step ${crashAt < 0 ? "" : i <= crashAt ? "done" : "dead"}">
      <span class="k">step ${i + 1}</span><span class="t">${t}</span><button class="crash" data-i="${i}">Crash after this</button></div>`).join("");
    $$(".crash", steps).forEach((b) => b.addEventListener("click", () => {
      const i = +b.dataset.i;
      render(i);
      const [cls, msg] = results[order][i];
      out.className = "out " + cls;
      out.innerHTML = msg;
    }));
  }
  $$("[data-order]").forEach((b) => b.addEventListener("click", () => {
    order = b.dataset.order;
    $$("[data-order]").forEach((x) => x.classList.toggle("on", x === b));
    out.className = "out"; out.textContent = "Press \"Crash after this\" under any step.";
    render();
  }));
  render();
})();

// ---------------------------------------------------------------------------
// 4.3 Causal buffer on and off
// ---------------------------------------------------------------------------
(function orderDemo() {
  const ops = [
    { id: [1, "A"], after: ROOT, char: "c", seq: 1 },
    { id: [2, "A"], after: [1, "A"], char: "a", seq: 2 },
    { id: [3, "A"], after: [2, "A"], char: "t", seq: 3 },
  ];
  let buffered = true, order, next, B, C, waiting;
  function shuffle() {
    const perms = [[2, 0, 1], [1, 2, 0], [2, 1, 0], [1, 0, 2], [0, 2, 1]];
    order = perms[Math.floor(Math.random() * perms.length)];
    reset();
  }
  function reset() {
    next = 0; waiting = [];
    B = new MiniRGA("B"); C = new MiniRGA("C");
    ops.forEach((o) => B.apply(o));
    render("Press \"Deliver next message\".", "");
  }
  function render(msg, cls) {
    $("#orderReps").innerHTML =
      `<div class="rep"><h5>Replica B <span class="small">got them in order</span></h5><div class="doc">${B.text()}</div></div>
       <div class="rep"><h5>Replica C <span class="small">${buffered ? waiting.length + " waiting in buffer" : "no buffer"}</span></h5><div class="doc">${C.text() || "&nbsp;"}</div></div>`;
    $("#orderMsgs").innerHTML = order.map((k, i) => {
      const o = ops[k];
      const state = i < next ? (waiting.includes(o) ? "wait" : "ok") : "";
      const label = `${o.char} after ${o.after[0] ? ops[o.after[0] - 1].char : "start"}`;
      return `<span class="msg ${state}">${label}${state === "wait" ? " · waiting" : state === "ok" ? " · applied" : ""}</span>`;
    }).join("");
    const out = $("#orderOut");
    out.className = "out " + cls;
    out.innerHTML = msg;
    $("#orderStep").disabled = next >= 3;
  }
  function drain() {
    let progress = true;
    while (progress) {
      progress = false;
      for (const o of [...waiting]) {
        const ready = o.seq === C.nodes.length && C.has(o.after); // next from A, and its anchor is here
        if (ready) { C.apply(o); waiting.splice(waiting.indexOf(o), 1); progress = true; }
      }
    }
  }
  $("#orderStep").addEventListener("click", () => {
    const o = ops[order[next++]];
    let msg;
    if (buffered) {
      waiting.push(o);
      const before = waiting.length;
      drain();
      msg = waiting.includes(o)
        ? `"${o.char}" arrived, but what it goes after isn't here yet. It waits in the buffer.`
        : `"${o.char}" arrived and was applied${before - waiting.length > 1 ? ", and it unblocked " + (before - waiting.length - 1) + " waiting edit(s)" : ""}.`;
    } else {
      const had = C.has(o.after);
      C.guess(o);
      msg = had ? `"${o.char}" arrived and was applied.` : `"${o.char}" arrived before what it goes after. With no buffer, it gets guessed into the start.`;
    }
    if (next >= 3) {
      const same = C.text() === B.text();
      render(same ? `All three arrived. C shows <b>${C.text()}</b>, same as B. `
        : `All three arrived. C shows <b>${C.text()}</b> but B shows <b>cat</b>. Every edit got there and they still disagree, forever.`, same ? "good" : "bad");
    } else render(msg, "");
  });
  $("#orderShuffle").addEventListener("click", shuffle);
  $$("[data-buf]").forEach((b) => b.addEventListener("click", () => {
    buffered = b.dataset.buf === "on";
    $$("[data-buf]").forEach((x) => x.classList.toggle("on", x === b));
    reset();
  }));
  shuffle();
})();

// ---------------------------------------------------------------------------
// 4.4 Lossy, duplicating link
// ---------------------------------------------------------------------------
(function lossDemo() {
  const drop = $("#lossDrop"), dup = $("#lossDup");
  let have, rounds;
  const sync = () => { $("#lossDropV").textContent = drop.value + "%"; $("#lossDupV").textContent = dup.value + "%"; };
  drop.addEventListener("input", sync); dup.addEventListener("input", sync);
  const vv = () => { let n = 0; while (have.has(n + 1)) n++; return n; };
  function deliver(seqs) {
    const chips = [];
    let ignored = 0;
    seqs.forEach((s) => {
      if (Math.random() * 100 < +drop.value) { chips.push(`<span class="msg lost">#${s}</span>`); return; }
      const copies = Math.random() * 100 < +dup.value ? 2 : 1;
      for (let c = 0; c < copies; c++) {
        if (have.has(s)) { ignored++; chips.push(`<span class="msg dup">#${s} dup, ignored</span>`); }
        else { have.add(s); chips.push(`<span class="msg ok">#${s}</span>`); }
      }
    });
    return { chips, ignored };
  }
  function report(chips, ignored, label) {
    $("#lossMsgs").innerHTML = chips.join("");
    const missing = [...Array(12)].map((_, i) => i + 1).filter((s) => !have.has(s));
    const out = $("#lossOut");
    if (!missing.length) {
      out.className = "out good";
      out.innerHTML = `${label} B has all 12 edits, each applied once. ${ignored ? ignored + " duplicate(s) were ignored. " : ""}Took ${rounds} repair round(s).`;
      $("#lossRepair").disabled = true;
    } else {
      out.className = "out meh";
      out.innerHTML = `${label} B is missing ${missing.map((s) => "#" + s).join(", ")}. Its version vector says "A: 1 to ${vv()}", so in the next sync A will resend everything after ${vv()}.${ignored ? " " + ignored + " duplicate(s) were ignored." : ""}`;
      $("#lossRepair").disabled = false;
    }
  }
  $("#lossSend").addEventListener("click", () => {
    have = new Set(); rounds = 0;
    const { chips, ignored } = deliver([...Array(12)].map((_, i) => i + 1));
    report(chips, ignored, "First send done.");
  });
  $("#lossRepair").addEventListener("click", () => {
    rounds++;
    const from = vv();
    const { chips, ignored } = deliver([...Array(12 - from)].map((_, i) => from + 1 + i));
    report(chips, ignored, `In repair round ${rounds}, A resent #${from + 1} to #12 and some of those were lost or sent twice too.`);
  });
})();

// ---------------------------------------------------------------------------
// 4.5 RGA step-through and the FugueMax tree
// ---------------------------------------------------------------------------
(function rgaDemo() {
  const ops = {
    b: { id: [1, "A"], after: ROOT, char: "b" }, a: { id: [2, "A"], after: ROOT, char: "a" },
    y: { id: [1, "B"], after: ROOT, char: "y" }, x: { id: [2, "B"], after: ROOT, char: "x" },
  };
  const orders = { AB: ["b", "a", "y", "x"], BA: ["y", "x", "b", "a"], mix: ["y", "b", "x", "a"] };
  let key = "AB", i, doc;
  function reset() { i = 0; doc = new MiniRGA("viewer"); render("Press \"Apply next insert\". All four inserts say \"after the start of the document\"."); }
  function render(msg) {
    $("#rgaQueue").innerHTML = orders[key].map((c, k) =>
      `<span class="msg ${k < i ? "ok" : ""}">${c} = (${ops[c].id[0]}, ${ops[c].id[1]})</span>`).join("");
    $("#rgaChars").innerHTML = doc.nodes.slice(1).map((n) =>
      `<div class="ch"><div class="c ${n.by}">${n.char}</div><div class="id">(${n.id[0]},${n.id[1]})</div></div>`).join("");
    $("#rgaOut").innerHTML = msg;
    $("#rgaStep").disabled = i >= 4;
  }
  $("#rgaStep").addEventListener("click", () => {
    const c = orders[key][i++];
    doc.apply(ops[c]);
    const pos = doc.nodes.findIndex((n) => n.char === c) - 1;
    const skipped = doc.nodes.slice(1, pos + 1).map((n) => n.char);
    let msg = `Insert <b>${c}</b> (${ops[c].id}) after the start. ` +
      (skipped.length ? `It skips ${skipped.join(", ")} (bigger ID${skipped.length > 1 ? "s" : ""}) and stops.` : "Nothing bigger in front of it, so it goes first.");
    if (i >= 4) msg = `The result is <b class="mono">${doc.text()}</b>. Every delivery order gives <b>xayb</b>, so the replicas converge, but the two words are mixed together.`;
    render(msg);
  });
  $("#rgaReset").addEventListener("click", reset);
  $$("[data-rorder]").forEach((b) => b.addEventListener("click", () => {
    key = b.dataset.rorder;
    $$("[data-rorder]").forEach((x) => x.classList.toggle("on", x === b));
    reset();
  }));
  reset();

  // FugueMax's tree for the same letters (drawn, not computed)
  const svg = $("#treeSvg");
  const P = { root: [230, 30], b: [130, 100], y: [330, 100], a: [70, 172], x: [270, 172] };
  [["root", "b"], ["root", "y"], ["b", "a"], ["y", "x"]].forEach(([p, c]) =>
    svgEl("line", { x1: P[p][0], y1: P[p][1], x2: P[c][0], y2: P[c][1] }, svg));
  Object.entries(P).forEach(([k, [x, y]]) => {
    const col = k === "root" ? "var(--muted)" : "ab".includes(k) ? "var(--rga)" : "var(--fugue)";
    svgEl("circle", { cx: x, cy: y, r: k === "root" ? 24 : 20, stroke: col }, svg);
    svgEl("text", { x, y, fill: col, style: k === "root" ? "font:600 11px var(--sans)" : "" }, svg).textContent = k === "root" ? "start" : k;
  });
})();

// ---------------------------------------------------------------------------
// 5. Comparison table
// ---------------------------------------------------------------------------
(function cmpTable() {
  const K = ["up", "kept"], M = ["warn", "mixed"], L = ["down", "lost"];
  const rows = [
    ["Both edit \"The cat sat.\" while cut off", [K, "both edits"], [K, "both edits"], [L, "A's edit gone"],
      "A adds words at the end and B changes a word in the middle. Both CRDTs keep both edits. Last-writer-wins keeps whichever whole text had the later timestamp, so A's words vanish."],
    ["Both type a word backwards at one spot", [M, "\"xayb\""], [K, "\"abxy\""], [L, "\"xy\" only"],
      "A types \"ab\" and B types \"xy\", both backwards. This is the interleaving case from the last failure test. RGA keeps all four letters but mixes them. FugueMax keeps each word whole. Last-writer-wins drops A's word completely."],
    ["Both type a word forwards at one spot", [K, "both words"], [K, "both words"], [L, "A's word gone"],
      "A types \"dog\" and B types \"cat\" at the same spot. Typing forwards, each letter is anchored to the previous one, so even RGA keeps each word together. Last-writer-wins still drops one."],
    ["A types alone, is killed and restarts", [K, "A's edit"], [K, "A's edit"], [K, "A's edit"],
      "No conflict here, just a crash. All three reload from disk, so all three keep it. The write-ahead log is the same for every algorithm."],
  ];
  const body = $("#cmpTable tbody");
  rows.forEach((r, i) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${r[0]}</td>` + [1, 2, 3].map((k) => `<td><span class="pill ${r[k][0][0]}">${r[k][0][1]}</span><span class="res">${r[k][1]}</span></td>`).join("");
    tr.addEventListener("click", () => {
      $$("tr", body).forEach((x) => x.classList.toggle("on", x === tr));
      $("#cmpOut").innerHTML = r[4] + " <b>In every case, all replicas ended with identical text.</b>";
    });
    body.appendChild(tr);
  });
  $("tr", body).click();
})();

// ---------------------------------------------------------------------------
// 6. Random histories
// ---------------------------------------------------------------------------
(function hypo() {
  const R = ["A", "B", "C"];
  const pick = (a) => a[Math.floor(Math.random() * a.length)];
  const letters = "abcdefghijklmnopqrstuvwxyz";
  let hist = [], down = new Set();
  function step() {
    const up = R.filter((x) => !down.has(x));
    if (down.size && Math.random() < .3) { const r = pick([...down]); down.delete(r); return `restart ${r} and check it reloaded everything from its own disk`; }
    if (up.length > 1 && Math.random() < .12) { const r = pick(up); down.add(r); return `crash ${r}`; }
    const live = up.length ? up : R;
    const r = pick(live), s = pick(R.filter((x) => x !== r));
    const n = 1 + Math.floor(Math.random() * 6);
    return pick([
      `${r} types "${pick(letters)}" at position ${Math.floor(Math.random() * 5)}`,
      `${r} deletes position ${Math.floor(Math.random() * 4)}`,
      `deliver ${r}→${s} message ${n}`,
      `deliver ${r}→${s} message ${n}`,
      `drop ${r}→${s} message ${n}`,
      `deliver ${r}→${s} message ${n} twice`,
      `sync round (swap version vectors)`,
    ]);
  }
  const item = (h) => `<li${h.startsWith("check fails") ? ' class="fail"' : h.startsWith("check") ? ' class="check"' : ""}>${h}</li>`;
  $("#hypoGen").addEventListener("click", () => {
    down = new Set();
    hist = [...Array(14)].map(step);
    [...down].forEach((r) => hist.push(`restart ${r} and check it reloaded everything from its own disk`));
    hist.push("heal, deliver everything");
    hist.push("check that every replica has identical text (passes)");
    hist.push("check that every accepted edit is on every replica (passes)");
    $("#hypoList").innerHTML = hist.map(item).join("");
    $("#hypoOut").className = "out";
    $("#hypoOut").textContent = "This one passes. Hypothesis runs 200 to 300 histories like it per test, each different.";
    $("#hypoShrink").disabled = false;
  });
  $("#hypoShrink").addEventListener("click", () => {
    const short = ["A types \"h\" at position 0", "crash A", "restart A and check it reloaded everything from its own disk", "check fails"];
    $("#hypoList").innerHTML = short.map(item).join("");
    $("#hypoOut").className = "out meh";
    $("#hypoOut").innerHTML = "Pretend a long history had failed. Shrinking deletes steps while the test still fails, and ends with something this short. (This example is made up to show the idea.)";
    $("#hypoShrink").disabled = true;
  });
})();

// ---------------------------------------------------------------------------
// 7. Timeline of one measured run
// ---------------------------------------------------------------------------
(function runline() {
  const marks = [
    [0, "load starts", "Load starts. The trace goes into one replica at 2,000 edits per second, and bots type into the other four."],
    [33, "partition", "A third of the way in, the network splits, {A, B} on one side and {C, D, E} on the other. Both sides keep editing."],
    [50, "kill D", "Halfway through, D is killed with SIGKILL mid-load, on the far side of the partition."],
    [67, "restart D", "Two thirds in, D restarts, replays its own ops.log, and starts catching up from C and E."],
    [100, "heal", "Load ends, writers stop and the network heals. The clock starts here and stops when every replica has every accepted edit."],
  ];
  const line = $("#runline"), fill = $("#runFill");
  marks.forEach(([p, t], i) => {
    const m = document.createElement("div");
    m.className = "mark"; m.style.left = p + "%"; m.dataset.i = i;
    if (p === 0) m.style.transform = "none";
    if (p === 100) m.style.transform = "translateX(-100%)";
    m.textContent = t;
    line.appendChild(m);
  });
  let playing = false;
  $("#runPlay").addEventListener("click", () => {
    if (playing) return;
    playing = true;
    let p = 0;
    const marksEl = $$(".mark", line);
    marksEl.forEach((m) => m.classList.remove("lit"));
    const iv = setInterval(() => {
      p += .5;
      fill.style.width = p + "%";
      marks.forEach(([mp, , text], i) => {
        if (Math.abs(p - mp) < .3 || (mp === 0 && p === .5)) { marksEl[i].classList.add("lit"); $("#runOut").textContent = text; }
      });
      if (p >= 100) {
        clearInterval(iv); playing = false;
        setTimeout(() => {
          const out = $("#runOut");
          out.className = "out good";
          out.innerHTML = "Converged. RGA took 2.3 to 2.6 seconds after healing at 106,000 edits, and the full check passed, so every replica holds exactly the accepted edits.";
        }, 900);
      } else $("#runOut").className = "out";
    }, 30);
  });
})();

// ---------------------------------------------------------------------------
// 7. Charts (data from results/measure-final-*.csv and results/bench-*.csv)
// ---------------------------------------------------------------------------
const RUNS = {
  "26k": {
    rga: { conv: [1.329, 1.339, 1.333, 1.346, 1.314], mem: [59.9, 61.0, 61.0, 60.5, 60.5], ops: [26555, 26558, 26558, 26560, 26560], bytes: [14025634, 13959095, 13923649, 13927363, 13947215] },
    fuguemax: { conv: [1.458, 1.494, 1.533, 1.604, 1.532], mem: [75.0, 74.8, 75.9, 75.8, 75.4], ops: [26559, 26559, 26558, 26559, 26559], bytes: [18787453, 18861296, 18863253, 18861390, 18891037] },
  },
  "106k": {
    rga: { conv: [2.566, 2.319, 2.386], mem: [176.0, 172.5, 157.7], ops: [106223, 106222, 106210], bytes: [55111878, 55439544, 55593943] },
    fuguemax: { conv: [2.575, 2.716, 3.258], mem: [233.2, 236.2, 234.4], ops: [106218, 106219, 106221], bytes: [74674951, 75156119, 75316347] },
  },
};
const LPM = { rga: [3.406, 6.281, 9.777], fuguemax: [9.503, 18.812, 14.944] };
const PERF = { n: [1000, 2000, 4000, 8000, 16000, 32000], before: [.0261, .0885, .3269, 1.2496, 5.0058, 20.1122], after: [.0302, .0595, .1252, .2642, .5569, 1.2014] };
const median = (a) => { const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
const ALG = { rga: ["RGA", "var(--rga)"], fuguemax: ["FugueMax", "var(--fugue)"] };

const tip = $("#tip");
function showTip(e, html) {
  tip.innerHTML = html; tip.style.opacity = 1;
  const x = Math.min(e.clientX + 14, innerWidth - 270);
  tip.style.left = x + "px"; tip.style.top = (e.clientY + 14) + "px";
}
function hideTip() { tip.style.opacity = 0; }
function hover(el, html) {
  el.addEventListener("pointermove", (e) => showTip(e, html));
  el.addEventListener("pointerleave", hideTip);
}

function frame(card, { w = 680, h = 280, m = { t: 12, r: 16, b: 38, l: 52 }, yMax, yTicks, yFmt = (v) => v, yLabel }) {
  const host = $(".chart", card);
  host.innerHTML = "";
  const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, role: "img" }, host);
  const iw = w - m.l - m.r, ih = h - m.t - m.b;
  const y = (v) => m.t + ih - (v / yMax) * ih;
  const grid = svgEl("g", { class: "grid" }, svg), ax = svgEl("g", { class: "axis" }, svg);
  yTicks.forEach((t) => {
    svgEl("line", { x1: m.l, x2: w - m.r, y1: y(t), y2: y(t) }, grid);
    const tx = svgEl("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end" }, ax); tx.textContent = yFmt(t);
  });
  if (yLabel) { const t = svgEl("text", { x: 12, y: m.t + ih / 2, transform: `rotate(-90 12 ${m.t + ih / 2})`, "text-anchor": "middle" }, ax); t.textContent = yLabel; }
  return { svg, ax, iw, ih, m, y, w, h };
}
function table(card, head, rows) {
  const wrap = $(".table-wrap", card), btn = $(".table-toggle", card);
  wrap.innerHTML = `<table class="data-table"><thead><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  btn.addEventListener("click", () => { wrap.hidden = !wrap.hidden; btn.textContent = wrap.hidden ? "Show as a table" : "Hide the table"; });
}
// Rounded-top bar anchored to the baseline.
function bar(svg, x, yTop, width, yBase, fill) {
  const r = Math.min(4, width / 2, yBase - yTop);
  const d = `M${x},${yBase} V${yTop + r} Q${x},${yTop} ${x + r},${yTop} H${x + width - r} Q${x + width},${yTop} ${x + width},${yTop + r} V${yBase} Z`;
  return svgEl("path", { d, fill }, svg);
}
// Two groups (26k, 106k), two bars each.
function groupedBars(card, value, { yMax, yTicks, fmt, unit, yLabel }) {
  const f = frame(card, { yMax, yTicks, yLabel });
  const groups = ["26k", "106k"], gw = f.iw / 2;
  groups.forEach((g, gi) => {
    const cx = f.m.l + gw * gi + gw / 2;
    const t = svgEl("text", { x: cx, y: f.h - 12, "text-anchor": "middle" }, f.ax);
    t.textContent = g === "26k" ? "about 26,500 edits" : "about 106,000 edits";
    ["rga", "fuguemax"].forEach((a, ai) => {
      const v = value(RUNS[g][a]);
      const bw = Math.min(70, gw * .28), x = cx - bw - 1 + ai * (bw + 2);
      const el = bar(f.svg, x, f.y(v), bw, f.y(0), ALG[a][1]);
      const lab = svgEl("text", { x: x + bw / 2, y: f.y(v) - 6, "text-anchor": "middle", style: "font:600 12px var(--sans);fill:var(--ink-2)" }, f.svg);
      lab.textContent = fmt(v);
      const hit = svgEl("rect", { x, y: f.m.t, width: bw, height: f.ih, fill: "transparent" }, f.svg);
      hover(hit, `<b>${ALG[a][0]}</b>, ${g === "26k" ? "26,500" : "106,000"} edits<br>${fmt(v)} ${unit} (median)`);
      void el;
    });
  });
  table(card, ["Workload", "RGA", "FugueMax"], groups.map((g) => [g === "26k" ? "~26,500 edits" : "~106,000 edits", fmt(value(RUNS[g].rga)) + " " + unit, fmt(value(RUNS[g].fuguemax)) + " " + unit]));
}

(function charts() {
  // Convergence: every run as a dot, median as a line
  (function conv() {
    const card = $("#chartConv");
    const f = frame(card, { yMax: 3.5, yTicks: [0, 1, 2, 3], yFmt: (v) => v + " s", yLabel: "seconds" });
    const cols = [["26k", "rga"], ["26k", "fuguemax"], ["106k", "rga"], ["106k", "fuguemax"]];
    const cw = f.iw / 4;
    cols.forEach(([g, a], i) => {
      const cx = f.m.l + cw * i + cw / 2;
      const vals = RUNS[g][a].conv, med = median(vals);
      const half = vals.length * 4.5 + 12;
      svgEl("line", { x1: cx - half, x2: cx + half, y1: f.y(med), y2: f.y(med), stroke: ALG[a][1], "stroke-width": 2 }, f.svg);
      const ml = svgEl("text", { x: cx + 14 + vals.length * 4.5 + 14, y: f.y(med) + 4, style: "font:600 12px var(--sans);fill:var(--ink-2)" }, f.svg);
      ml.textContent = med.toFixed(2) + " s";
      vals.forEach((v, k) => {
        const dx = (k - (vals.length - 1) / 2) * 9;
        const c = svgEl("circle", { cx: cx + dx, cy: f.y(v), r: 5, fill: ALG[a][1], stroke: "var(--surface)", "stroke-width": 2 }, f.svg);
        const hit = svgEl("circle", { cx: cx + dx, cy: f.y(v), r: 11, fill: "transparent" }, f.svg);
        hover(hit, `<b>${ALG[a][0]}</b>, run ${k + 1} of ${vals.length}<br>${v.toFixed(3)} s to converge<br>${RUNS[g][a].ops[k].toLocaleString()} accepted edits`);
        void c;
      });
      const t = svgEl("text", { x: cx, y: f.h - 22, "text-anchor": "middle" }, f.ax); t.textContent = ALG[a][0];
      if (a === "rga") { const t2 = svgEl("text", { x: cx + cw / 2, y: f.h - 6, "text-anchor": "middle", style: "font-weight:600" }, f.ax); t2.textContent = g === "26k" ? "~26,500 edits · 5 runs each" : "~106,000 edits · 3 runs each"; }
    });
    table(card, ["Workload", "Algorithm", "Runs (s)", "Median"], cols.map(([g, a]) =>
      [g === "26k" ? "~26,500" : "~106,000", ALG[a][0], RUNS[g][a].conv.map((v) => v.toFixed(2)).join(", "), median(RUNS[g][a].conv).toFixed(2) + " s"]));
  })();

  groupedBars($("#chartMem"), (r) => median(r.mem), { yMax: 260, yTicks: [0, 50, 100, 150, 200, 250], fmt: (v) => Math.round(v), unit: "MiB", yLabel: "MiB" });
  groupedBars($("#chartBytes"), (r) => median(r.bytes.map((b, i) => b / r.ops[i] / 4)), { yMax: 200, yTicks: [0, 50, 100, 150, 200], fmt: (v) => Math.round(v), unit: "bytes", yLabel: "bytes per edit per peer" });

  // Performance before/after: two lines
  (function perf() {
    const card = $("#chartPerf");
    const f = frame(card, { yMax: 21, yTicks: [0, 5, 10, 15, 20], yFmt: (v) => v + " s", yLabel: "seconds" });
    const x = (n) => f.m.l + (n / 32000) * f.iw;
    [0, 8000, 16000, 24000, 32000].forEach((n) => { const t = svgEl("text", { x: x(n), y: f.h - 14, "text-anchor": "middle" }, f.ax); t.textContent = n.toLocaleString(); });
    const t = svgEl("text", { x: f.m.l + f.iw / 2, y: f.h, "text-anchor": "middle" }, f.ax); t.textContent = "characters typed";
    [["before", "var(--muted)", "Walking every character"], ["after", "var(--rga)", "Split into blocks"]].forEach(([k, col, name]) => {
      const pts = PERF.n.map((n, i) => [x(n), f.y(PERF[k][i])]);
      svgEl("polyline", { points: pts.map((p) => p.join(",")).join(" "), fill: "none", stroke: col, "stroke-width": 2, "stroke-linejoin": "round" }, f.svg);
      pts.forEach(([px, py], i) => {
        svgEl("circle", { cx: px, cy: py, r: 4, fill: col, stroke: "var(--surface)", "stroke-width": 2 }, f.svg);
        const hit = svgEl("circle", { cx: px, cy: py, r: 12, fill: "transparent" }, f.svg);
        hover(hit, `<b>${name}</b><br>${PERF.n[i].toLocaleString()} characters: ${PERF[k][i] < 1 ? PERF[k][i].toFixed(3) : PERF[k][i].toFixed(1)} s<br>${Math.round(PERF.n[i] / PERF[k][i]).toLocaleString()} characters per second`);
      });
      const [lx, ly] = pts[pts.length - 1];
      const lab = svgEl("text", { x: lx - 6, y: ly - 10, "text-anchor": "end", style: "font:600 12px var(--sans);fill:var(--ink-2)" }, f.svg);
      lab.textContent = name + ": " + PERF[k][PERF[k].length - 1].toFixed(1) + " s";
    });
    table(card, ["Characters", "Walking every character (s)", "Split into blocks (s)"], PERF.n.map((n, i) => [n.toLocaleString(), PERF.before[i].toFixed(3), PERF.after[i].toFixed(3)]));
  })();

  // Low Power Mode on vs off
  (function lpm() {
    const card = $("#chartLPM");
    const f = frame(card, { yMax: 20, yTicks: [0, 5, 10, 15, 20], yFmt: (v) => v + " s", yLabel: "seconds", m: { t: 12, r: 130, b: 38, l: 52 } });
    const x = (i) => f.m.l + f.iw * (.1 + .4 * i);
    ["1st run", "2nd run", "3rd run"].forEach((r, i) => { const t = svgEl("text", { x: x(i), y: f.h - 14, "text-anchor": "middle" }, f.ax); t.textContent = r; });
    const series = [
      ["rga", LPM.rga, true], ["fuguemax", LPM.fuguemax, true],
      ["rga", RUNS["106k"].rga.conv, false], ["fuguemax", RUNS["106k"].fuguemax.conv, false],
    ];
    series.forEach(([a, vals, on]) => {
      const pts = vals.map((v, i) => [x(i), f.y(v)]);
      svgEl("polyline", { points: pts.map((p) => p.join(",")).join(" "), fill: "none", stroke: ALG[a][1], "stroke-width": 2, "stroke-dasharray": on ? "6 5" : "" }, f.svg);
      pts.forEach(([px, py], i) => {
        svgEl("circle", { cx: px, cy: py, r: 4.5, fill: on ? "var(--surface)" : ALG[a][1], stroke: ALG[a][1], "stroke-width": 2 }, f.svg);
        const hit = svgEl("circle", { cx: px, cy: py, r: 12, fill: "transparent" }, f.svg);
        hover(hit, `<b>${ALG[a][0]}</b>, Low Power Mode ${on ? "on" : "off"}<br>run ${i + 1}: ${vals[i].toFixed(2)} s to converge`);
      });
      if (!on && a === "rga") return; // the two "off" lines sit together: one label for both
      const [lx, ly] = pts[2];
      const lab = svgEl("text", { x: lx + 10, y: ly + 4, style: "font:600 12px var(--sans);fill:var(--ink-2)" }, f.svg);
      lab.textContent = on ? `${ALG[a][0]}, LPM on` : "both, LPM off";
    });
    table(card, ["Algorithm", "Low Power Mode", "Run 1", "Run 2", "Run 3"], series.map(([a, v, on]) => [ALG[a][0], on ? "on" : "off", ...v.map((n) => n.toFixed(2) + " s")]));
  })();
})();
