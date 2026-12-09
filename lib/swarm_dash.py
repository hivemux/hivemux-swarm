"""The live status screen: a panel per computer (CPU, memory, disk, jobs), what is waiting and the ports, in hivemux's
colours (honey for work, green for ready, blue for running), with a bee flying over the top. Refreshes every second;
q or Esc leaves. `status --once` prints the same panels once, without the bee.
실시간 상태 화면: 컴퓨터마다 칸 하나 (CPU, 메모리, 디스크, 작업), 기다리는 것과 포트를 hivemux 색으로 (일은 꿀색, 준비는
초록, 실행 중은 파랑), 위로는 벌이 날아다닌다. 1초마다 새로 그리고 q 나 Esc 로 나간다. `status --once` 는 벌 없이 한 번만."""
import math, os, select, signal, socket, subprocess, sys, termios, time, tty

import swarm_tui as T
from swarm_i18n import _

PAL = {"honey": "f2b632", "amber": "f5a524", "green": "3ecf8e", "blue": "5aa9ff", "red": "ff6b5b",
       "text": "e6e9ef", "muted": "9aa3b2", "faint": "4a505c", "dark": "2b2f36", "kept": "353a44", "brown": "5a3d0c", "white": "ffffff", "wing": "bcd7ff", "beehead": "3a2a10", "orange": "ff9f43"}


class Paint:
    def __init__(self, color=True):
        self.color = color
        self.true = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit") or \
            os.environ.get("TERM_PROGRAM") in ("ghostty", "iTerm.app", "WezTerm", "vscode")

    def fg(self, name, s, bold=False):
        if not self.color or not s:
            return s
        h = PAL[name]
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        code = "38;2;%d;%d;%d" % (r, g, b) if self.true else "38;5;%d" % (
            16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5))
        return "\033[%s%sm%s\033[0m" % ("1;" if bold else "", code, s)


    def rgb(self, name, bg=False):
        h = PAL[name]
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        if self.true:
            return "%d;2;%d;%d;%d" % (48 if bg else 38, r, g, b)
        return "%d;5;%d" % (48 if bg else 38, 16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5))

    def half(self, top, bottom):
        """One cell holding two pixels / 픽셀 두 개를 담은 한 칸"""
        if not top and not bottom:
            return " "
        if not self.color:
            return "█" if top and bottom else "▀" if top else "▄"
        if top and bottom:
            return "\033[%s;%sm▀\033[0m" % (self.rgb(top), self.rgb(bottom, True))
        return "\033[%sm%s\033[0m" % (self.rgb(top or bottom), "▀" if top else "▄")


STATE = {"ok": ("green", "ready"), "busy": ("blue", "running"), "setup": ("honey", "setting up"),
         "warn": ("amber", "needs a look"), "bad": ("red", "unreachable")}


def state_label(k):
    """STATE's word for k as people read it; STATE itself stays English. / STATE 낱말을 사람이 읽는 말로"""
    return {"ok": _("ready"), "busy": _("running"), "setup": _("setting up"), "warn": _("needs a look"),
            "bad": _("unreachable")}[k]


def said(n):
    """{English state: as people read it} for a computer's failed copies and installs (status's *_text).
    컴퓨터의 실패한 사본과 설치의 {영어 상태: 사람이 읽는 말} (status 의 *_text)."""
    out = {}
    for key in ("ready", "installing"):
        for k, v in (n.get(key + "_text") or {}).items():
            out[(n.get(key) or {}).get(k)] = v
    return out


def copy_name(root):
    """A copy's project as people know it: the folder's name; a worktree in hivemux's or Claude's folder of a project
    (.hivemux/worktrees/dev2) with that project's (shop/dev2). / 사본의 프로젝트를 사람이 아는 이름으로: 폴더 이름.
    프로젝트의 hivemux 나 Claude 폴더 안의 워크트리는 그 프로젝트 이름과 함께 (shop/dev2)."""
    for mid in ("/.hivemux/worktrees/", "/.claude/worktrees/"):
        if mid in root:
            return os.path.basename(root[:root.rindex(mid)]) + "/" + os.path.basename(root)
    return os.path.basename(root)


def state_word(s, texts=None):
    """A copy's or an install's state ("ready", "failed: why", ...) as people read it.
    사본이나 설치 상태 ("ready", "failed: 이유" ...) 를 사람이 읽는 말로."""
    if texts and s in texts:
        return texts[s]
    if s.startswith("failed: "):
        return _("failed: %s", s[8:])
    return {"ready": _("ready"), "preparing": _("preparing"), "occupied": _("occupied"),
            "deps changed": _("deps changed"), "starting": _("starting"), "queued": _("queued"),
            "installing": _("installing"), "done": _("done"), "setting up": _("setting up"),
            "running": _("running")}.get(s, s)


def this_mac():
    try:
        n = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=2).stdout
        return n.strip() or socket.gethostname().split(".")[0]
    except Exception:
        return socket.gethostname().split(".")[0]


def bar(p, used, held, limit, total, cells):
    """█ in use, ▓ held for jobs just starting, ╱ free under the limit, │ the limit, dim █ kept for that Mac's owner.
    █ 사용 중, ▓ 막 시작한 작업 몫, ╱ 한도 안의 빈 곳, │ 한도, 어두운 █ 그 Mac 주인 몫."""
    total = max(total, limit, 0.1)
    cut = cells if limit >= total else max(1, int(round(cells * limit / total)))
    u = min(cut, int(round(cells * max(used, 0) / total)))
    h = min(cut - u, int(round(cells * max(held, 0) / total)))
    share = (used + held) / max(limit, 0.1)
    col = "red" if share >= .9 else "orange" if share >= .7 else "honey"
    s = p.fg(col, "█" * u) + p.fg(col, "▓" * h) + p.fg("faint", "╱" * (cut - u - h))
    if cut < cells:
        s += p.fg("muted", "│") + p.fg("kept", ("█" if p.color else "·") * (cells - cut - 1))
    return s


def ago(secs):
    secs = int(secs)
    return "%ds" % secs if secs < 60 else "%dm" % (secs // 60) if secs < 3600 else "%dh" % (secs // 3600)


def panel(p, n, state, w, me):
    """One computer, w columns wide / 컴퓨터 하나, w 칸 너비"""
    k, word = state
    col = STATE[k][0]
    if k in ("bad", "ok", "busy", "setup"):
        word = state_label(k)  # for "bad" the reason goes on the line below / "bad" 는 이유를 아래 줄에
    else:
        word = state_word(word, said(n))
    m = n.get("m") or {}
    name = me if n.get("master") else n["name"]
    tag = _("this Mac") if n.get("master") else (n.get("host") or "")
    head = p.fg(col, "⬢") + " " + p.fg("text", T.cut_middle(name, max(8, w // 2 - 4)), bold=True)
    if tag:
        head += "  " + p.fg("muted", T.cut_middle(tag, max(4, w - T.width(T.ANSI.sub("", head)) - T.width(word) - 8)))
    fill = w - T.width(T.ANSI.sub("", head)) - T.width(word) - 2
    L = [head + " " + p.fg("faint", "╌" * max(fill, 1)) + " " + p.fg(col, word, bold=True)]
    if k == "bad":
        L.append(p.fg("muted", "  " + (n.get("problem_text") or n.get("problem") or _("not connected"))))
        return L
    names = {"cpu": _("CPU"), "mem": _("Memory"), "disk": _("Disk"), "jobs": _("Jobs")}
    lw = max([8] + [T.width(v) + 2 for v in names.values()])  # wider when the language's labels are / 낱말이 길면 넓게
    cells = max(8, min(28, w - 24 - lw))
    g = lambda key, alt: alt if m.get(key) is None else m[key]  # noqa: E731  (a Mac still connecting sends nulls / 연결 중인 Mac 은 빈 값을 보낸다)
    cores, mem_t = g("cores", n["cpu_cap"]), g("mem_total", n["mem_cap"])
    busy = g("cpu_busy", n["cpu_used"])
    seen = mem_t - g("mem_free", 0)
    of = lambda cap, tot, unit: p.fg("muted", _(" of %s%s", T.num(round(tot, 1)), unit)) if cap < tot else ""
    lab = lambda key: p.fg("muted", T.pad(names[key], lw))
    L.append(lab("cpu") + bar(p, busy, n["cpu_used"] - busy, n["cpu_cap"], cores, cells) + "  " +
             p.fg("text", "%.1f/%s" % (n["cpu_used"], T.num(n["cpu_cap"]))) + of(n["cpu_cap"], cores, "") +
             p.fg("muted", _(" cores")))
    L.append(lab("mem") + bar(p, seen, n["mem_used"] - seen, n["mem_cap"], mem_t, cells) + "  " +
             p.fg("text", "%.1f/%s" % (n["mem_used"], T.num(round(n["mem_cap"], 1)))) +
             of(n["mem_cap"], mem_t, "") + p.fg("muted", _(" GB")))
    extra = []
    if m.get("load1") is not None:
        extra.append(_("load %.1f", m["load1"]))
    if not n.get("master"):
        alive = [c for c in (n.get("conns") or []) if c["alive"]]
        extra.append("ssh %d" % len(alive))
        extra.append("docker " + n["docker"] if n.get("docker") else _("no docker"))
    L.append(lab("disk") + p.fg("text", _("%.0f GB free", g("disk_free", 0))) +
             p.fg("faint", "  ·  ") + p.fg("muted", "  ·  ".join(extra)))
    jobs = n.get("jobs") or []
    if jobs:
        longest = max(j["since"] for j in jobs)
        L.append(lab("jobs") + p.fg("blue", _("▸ %d running", len(jobs)), bold=True) +
                 p.fg("muted", _("  longest %s", ago(longest))))
    else:
        L.append(lab("jobs") + p.fg("faint", _("none")))
    for root, s in sorted((n.get("ready") or {}).items()):
        s = s or "starting"
        if s != "ready":
            bad = s.startswith("failed") or s == "occupied"
            L.append("  " + p.fg("amber" if bad else "honey", ("!" if bad else "↻") + " " +
                                 _("copy %s: %s", copy_name(root), state_word(s, said(n)))))
    for spec, s in sorted((n.get("installing") or {}).items()):
        if s != "done":
            bad = s.startswith("failed")
            L.append("  " + p.fg("amber" if bad else "honey", ("!" if bad else "↻") + " " +
                                 _("install %s: %s", spec, state_word(s, said(n)))))
    if n.get("missing"):
        # tools it lacks or has in another version: why jobs that need them go elsewhere
        # 없거나 버전이 다른 도구: 그것이 필요한 작업이 다른 곳으로 가는 이유
        L.append("  " + p.fg("amber", "! " + _("%s cannot run yet: %s", name, ", ".join(n["missing"]))))
    return L


def cut(line, w):
    return line if T.width(T.ANSI.sub("", line)) <= w else _cut(line, w)


def _cut(line, w):
    out, n, i = "", 0, 0
    while i < len(line):
        mm = T.ANSI.match(line, i)
        if mm:
            out += mm.group(0)
            i = mm.end()
            continue
        cw = T.width(line[i])
        if n + cw > w - 1:
            return out + "…\033[0m"
        out += line[i]
        n += cw
        i += 1
    return out


def body(st, p, width, me, node_state):
    """Everything under the sky: summary, panels (two side by side when wide), waiting, ports, legend.
    하늘 아래 전부: 요약, 컴퓨터 칸 (넓으면 두 줄로), 대기열, 포트, 범례."""
    nodes = st["nodes"]
    states = {n["name"]: node_state(n) for n in nodes}
    order = {"bad": 1, "warn": 2, "setup": 3, "busy": 4, "ok": 4}
    nodes = sorted(nodes, key=lambda n: (not n.get("master"), order[states[n["name"]][0]], n["name"]))
    counts = {}
    for k, _x in states.values():
        counts[k] = counts.get(k, 0) + 1
    running = sum(len(n.get("jobs") or []) for n in nodes)
    # a count with its word, so each language can make the word agree with the number / 숫자에 맞는 꼴로 옮길 수 있게 통째로
    many = {"ok": _("%d ready", counts.get("ok", 0)), "busy": _("%d running", counts.get("busy", 0)),
            "setup": _("%d setting up", counts.get("setup", 0)), "warn": _("%d need a look", counts.get("warn", 0)),
            "bad": _("%d unreachable", counts.get("bad", 0))}
    bits = [p.fg(STATE[k][0], "● " + many[k]) for k in ("ok", "busy", "setup", "warn", "bad")
            if counts.get(k)]
    nports = len(st["ports"])
    top = (p.fg("honey", "hivemux swarm", bold=True) + "   " + "  ".join(bits) +
           p.fg("muted", "   " + " · ".join([
               _("%d Mac", len(nodes)) if len(nodes) == 1 else _("%d Macs", len(nodes)),
               _("%d job", running) if running == 1 else _("%d jobs", running),
               _("%d waiting", len(st["queue"])),
               _("%d port", nports) if nports == 1 else _("%d ports", nports)])))
    L = [top, ""]
    cols = 2 if width >= 120 and len(nodes) > 1 else 1
    gap = 4
    cw = (width - gap * (cols - 1)) // cols
    panels = [panel(p, n, states[n["name"]], cw, me) for n in nodes]
    for i in range(0, len(panels), cols):
        row = panels[i:i + cols]
        h = max(len(x) for x in row)
        for j in range(h):
            parts = []
            for x in row:
                s = cut(x[j], cw) if j < len(x) else ""
                parts.append(s + " " * (cw - T.width(T.ANSI.sub("", s))))
            L.append((" " * gap).join(parts).rstrip())
        L.append("")
    # waiting and ports side by side / 대기열과 포트를 나란히
    wl = [p.fg("honey", "⧗", bold=True) + " " + p.fg("text", _("Waiting"), bold=True) + " " +
          (p.fg("muted", "(%d)" % len(st["queue"])) if st["queue"] else p.fg("faint", _("none")))]
    for i, q in enumerate(st["queue"][:6], 1):
        why = "; ".join("%s: %s" % (k, (q.get("why_text") or {}).get(k, v)) for k, v in (q.get("why") or {}).items()
                        if v != "excluded")
        wl.append(p.fg("muted", "%d " % i) + p.fg("text", os.path.basename(q.get("project") or "") or "-") + " " +
                  p.fg("honey", ago(q["wait"])) + " " + T.cut_middle(q["cmd"], 30) + "  " + p.fg("faint", why))
    pl = [p.fg("blue", "⇄", bold=True) + " " + p.fg("text", _("Ports"), bold=True) + " " +
          (p.fg("muted", "(%d)" % len(st["ports"])) if st["ports"] else p.fg("faint", _("none")))]
    for k, v in sorted(st["ports"].items(), key=lambda kv: int(kv[0]))[:6]:
        pl.append(p.fg("text", "localhost:%s" % k) + p.fg("faint", " → ") + p.fg("muted", v["node"]))
    if cols == 2:
        for j in range(max(len(wl), len(pl))):
            a = cut(wl[j], cw) if j < len(wl) else ""
            b = cut(pl[j], cw) if j < len(pl) else ""
            L.append((a + " " * (cw - T.width(T.ANSI.sub("", a))) + " " * gap + b).rstrip())
    else:
        L += wl + [""] + pl
    L += ["", p.fg("honey", "█") + p.fg("muted", " %s  " % _("in use")) + p.fg("honey", "▓") +
          p.fg("muted", " %s  " % _("just starting")) + p.fg("faint", "╱") + p.fg("muted", " %s  " % _("free")) +
          p.fg("muted", "│ %s  " % _("limit")) + p.fg("kept", "█" if p.color else "·") + p.fg("muted", " %s  " % _("kept for that Mac")) +
          p.fg("orange", "█") + p.fg("muted", " 70%+  ") + p.fg("red", "█") + p.fg("muted", " 90%+")]
    return [cut(x, width) for x in L]


# ---------------------------------------------------------------------------- the bee / 벌
# The bee is pixel art drawn with half blocks (two pixels a cell, top in the foreground, bottom in the background), facing
# the way it flies; the wings beat up and down eight times a second.
# 벌은 반칸 블록으로 그린 픽셀 그림 (한 칸에 위아래 두 픽셀), 나는 쪽을 보고, 날개는 1초에 여덟 번 위아래로.
BEE_UP = ["......WW.WW...",
          ".....WWWWWWW..",
          "......WWWWW...",
          "...YBBYYBBKK..",
          ".SYYBBYYBBKEK.",
          "..YYBBYYBBKKK.",
          "...YBBYYBBK...",
          ".............."]
BEE_DOWN = ["..............",
            "..............",
            "..WWWWW.WWWW..",
            "...YBBYYBBKK..",
            ".SYYBBYYBBKEK.",
            "..YYBBYYBBKKK.",
            "...YBBYYBBK...",
            ".............."]
PIX = {"W": "wing", "Y": "honey", "B": "brown", "K": "beehead", "E": "white", "S": "muted"}
BEE_W = len(BEE_UP[0])


def bee(p, frame, right):
    """Four rows of BEE_W painted cells / 칠한 칸 BEE_W 개짜리 네 줄"""
    art = BEE_UP if frame % 2 == 0 else BEE_DOWN
    if not right:
        art = [r[::-1] for r in art]
    rows = []
    for y in range(0, len(art), 2):
        row = []
        for x in range(BEE_W):
            row.append(p.half(PIX.get(art[y][x]), PIX.get(art[y + 1][x])))
        rows.append(row)
    return rows


def path_y(t, amp):
    return amp / 2 + amp / 2 * math.sin(t * 2.0)


def sky(p, width, t, h=5):
    """The band over the panels: the bee crosses it, bobbing, with a dotted trail; it turns at the edges.
    칸 위의 띠: 벌이 위아래로 흔들리며 건너가고, 점선 자국을 남기고, 끝에서 돌아선다."""
    amp = h - 4
    span = max(width - BEE_W - 2, 10)
    speed = 10.0  # columns a second / 초당 칸
    d = (t * speed) % (2 * span)
    right = d < span
    x = int(d if right else 2 * span - d)
    y = int(round(path_y(t, amp)))
    grid = [[" "] * width for _x in range(h)]
    for back in range(4, 40, 4):
        tt = t - back / speed
        dd = (tt * speed) % (2 * span)
        if (dd < span) != right:
            break
        tx = int(dd if right else 2 * span - dd) + (1 if right else BEE_W - 2)
        ty = int(round(path_y(tt, amp))) + 2
        if 0 <= tx < width and 0 <= ty < h:
            grid[ty][tx] = p.fg("muted" if back < 16 else "faint", "·")
    for r, row in enumerate(bee(p, int(t * 8), right)):
        for i, cell in enumerate(row):
            if cell != " " and 0 <= x + i < width:
                grid[y + r][x + i] = cell
    return ["".join(r) for r in grid]


# ---------------------------------------------------------------------------- live loop / 실시간
def hidden_in_tmux():
    """True when this pane runs in tmux and its window is on no screen (another window of its session is shown,
    or no terminal is attached to the session). Nothing then sees the frames, and tmux still has to read each one.
    tmux 안에서 이 칸의 창이 어느 화면에도 없을 때 (같은 세션의 다른 창이 보이거나, 세션에 붙은 터미널이 없다).
    그때는 아무도 프레임을 보지 않는데 tmux 는 프레임마다 읽어야 한다."""
    pane = os.environ.get("TMUX_PANE")
    if not pane or not os.environ.get("TMUX"):
        return False
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{window_active} #{session_attached}"],
                           capture_output=True, text=True, timeout=2, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    v = r.stdout.split()
    return r.returncode == 0 and len(v) == 2 and (v[0] != "1" or v[1] == "0")


def live(ask, node_state):
    """Drawn over itself in one write per frame (synchronized output where the terminal has it, no line wrap), so it
    does not flicker; the terminal is put back on q, Esc, Ctrl-C, SIGTERM and SIGHUP, and the last frame (without the
    bee) stays in the scrollback. / 프레임마다 한 번에 덮어 그려 깜박이지 않는다 (지원하면 동기 출력, 줄바꿈 없이).
    q, Esc, Ctrl-C, SIGTERM, SIGHUP 에 터미널을 되돌리고, 마지막 화면 (벌 없이) 은 스크롤에 남긴다."""
    p = Paint(not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb")
    me = this_mac()
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    out = sys.stdout
    last = [[]]

    def restore(*_x):
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\033[?2026l\033[0m\033[?7h\033[?25h\033[?1049l" + "\n".join(last[0]) + "\n")
        out.flush()

    def on_signal(*_x):
        restore()
        os._exit(0)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGHUP, on_signal)
    tty.setcbreak(fd)
    out.write("\033[?1049h\033[?25l\033[?7l\033[2J")
    st, got, t0, size = None, 0.0, time.time(), None
    hidden, looked = False, 0.0
    try:
        while True:
            now = time.time()
            if now - looked >= 1.0:
                looked = now
                if hidden_in_tmux() != hidden:
                    hidden = not hidden
                    if not hidden:
                        got, size = 0.0, None      # on a screen again: read the status and draw it whole / 다시 화면에: 상태를 읽고 통째로 그린다
            if hidden:                             # no drawing, no asking, while no screen shows it / 화면에 없는 동안은 그리지도 묻지도 않는다
                r, _x, _x = select.select([fd], [], [], 1.0)
                if r and os.read(fd, 16)[:1] in (b"q", b"Q", b"\x1b", b"\x03"):
                    break
                continue
            if now - got >= 1.0:
                st = ask("status") or st
                got = now
            cols, rows = os.get_terminal_size()
            band = sky(p, cols - 1, now - t0) if p.color and rows >= 24 else [""]
            if st:
                # one column short: with wrapping off, the \033[K after a full line erases its last cell
                # 한 칸 덜: 줄바꿈을 끈 채 꽉 찬 줄 뒤의 \033[K 는 마지막 칸을 지운다
                b = body(st, p, cols - 1, me, node_state)
                lines = b[:1] + band + b[2:]
                last[0] = b
            else:
                lines = band + [p.fg("amber", _("the scheduler is not running; it starts with the next swarm command"))]
            lines = (lines + [p.fg("faint", _("q to leave"))])[:rows - 1]
            clear = "\033[2J" if size != (cols, rows) else ""
            size = (cols, rows)
            out.write("\033[?2026h" + clear + "\033[H" + "".join(l + "\033[0m\033[K\r\n" for l in lines) +
                      "\033[J\033[?2026l")
            out.flush()
            r, _x, _x = select.select([fd], [], [], 0.08 if len(band) > 1 else 1.0)
            if r and os.read(fd, 16)[:1] in (b"q", b"Q", b"\x1b", b"\x03"):
                break
    except KeyboardInterrupt:
        pass
    finally:
        restore()
    return 0


def once(st, node_state):
    p = Paint(not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb")
    width = os.get_terminal_size().columns if sys.stdout.isatty() else 120
    return body(st, p, width, this_mac(), node_state)
