"""Terminal output for `status`: colour only for state (with a glyph and a word beside it), columns sized from the
data by display width, middle truncation on a terminal, plain tab-separated rows when piped, NO_COLOR honoured.
The worker agent has its own copy of the few helpers it needs (it is one file sent alone).
`status` 의 터미널 출력: 색은 상태에만 (옆에 기호와 낱말을 함께), 열 너비는 데이터의 표시 너비로, 터미널에서는 가운데를
줄이고, 파이프로 보내면 탭으로 나눈 줄, NO_COLOR 를 따른다. 일꾼 에이전트는 혼자 보내는 파일이라 필요한 것만 따로 갖는다."""
import os, re, shutil, sys, time, unicodedata

ANSI = re.compile(r"\033\[[0-9;?]*[A-Za-z]")


class Style:
    def __init__(self, stream=None):
        stream = stream or sys.stdout
        self.tty = stream.isatty()
        self.color = (self.tty and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb")
        enc = (getattr(stream, "encoding", "") or "").lower()
        self.uni = "utf" in enc
        self.width = shutil.get_terminal_size((100, 24)).columns if self.tty else 10 ** 6

    def _c(self, code, s):
        return "\033[%sm%s\033[0m" % (code, s) if self.color and s else s

    def green(self, s):
        return self._c("32", s)

    def yellow(self, s):
        return self._c("33", s)

    def red(self, s):
        return self._c("31", s)

    def dim(self, s):
        return self._c("2", s)

    def bold(self, s):
        return self._c("1", s)

    def glyph(self, state):
        """ok / busy / setup / warn / bad / idle -> coloured glyph (ASCII when the terminal is not UTF-8)"""
        g = {"ok": ("✓", "+"), "busy": ("▸", ">"), "setup": ("↻", "~"), "warn": ("!", "!"), "bad": ("✗", "x"),
             "idle": ("-", "-"), "lost": ("?", "?")}[state][0 if self.uni else 1]
        return {"ok": self.green, "busy": self.green, "setup": self.yellow, "warn": self.yellow, "bad": self.red,
                "lost": self.yellow}.get(state, self.dim)(g)

    def bar(self, used, reserved, limit, total, cells=12):
        """█ measured use, ▒ held for jobs that have not shown up in the measurements yet, · free under the limit,
        │ the limit (beyond it is kept for the owner, dim). / █ 측정한 사용량, ▒ 아직 측정에 안 잡힌 작업 몫,
        · 한도 안의 빈 곳, │ 한도 (그 너머는 주인 몫, 흐리게)."""
        full, part, free, mark = ("█", "▒", "·", "│") if self.uni else ("#", "=", ".", "|")
        total = max(total, limit, 0.1)
        cut = int(round(cells * limit / total)) if limit < total else cells
        u = min(cells, int(round(cells * used / total)))
        r = min(cells - u, int(round(cells * max(reserved, 0) / total)))
        s = full * u + part * r
        inside = max(0, cut - len(s))
        s += free * inside
        hot = used + reserved >= limit * 0.9
        body = (self.yellow(s) if hot else s)
        if cut < cells:
            rest = cells - max(cut, len(s))
            body += self.dim(mark + free * max(rest - 1, 0))
        return body


def width(s):
    s = ANSI.sub("", s)
    n = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


def cut_middle(s, w):
    if width(s) <= w or w < 5:
        return s
    keep = w - 1
    head, tail = s[:(keep + 1) // 2], s[len(s) - keep // 2:]
    while width(head) + width(tail) + 1 > w and head:
        head = head[:-1]
    return head + "…" + tail


def cut_left(s, w):
    if width(s) <= w or w < 3:
        return s
    t = s
    while width(t) + 1 > w and t:
        t = t[1:]
    return "…" + t


def pad(s, w, right=False):
    gap = " " * max(0, w - width(s))
    return gap + s if right else s + gap


def table(rows, right=(), gap="  "):
    """rows of cells -> lines, each column as wide as its widest cell / 칸 목록 -> 줄, 열은 가장 넓은 칸만큼"""
    if not rows:
        return []
    n = max(len(r) for r in rows)
    ws = [max(width(r[i]) if i < len(r) else 0 for r in rows) for i in range(n)]
    out = []
    for r in rows:
        cells = [pad(r[i] if i < len(r) else "", ws[i], i in right) for i in range(n)]
        out.append(gap.join(cells).rstrip())
    return out


def ago(t, now=None):
    if not t:
        return "-"
    d = max(0, (now or time.time()) - t)
    if d < 60:
        return "%d s ago" % d
    if d < 3600:
        return "%d min ago" % (d // 60)
    if d < 86400:
        return "%d h ago" % (d // 3600)
    return "%d d ago" % (d // 86400)


def dur(secs):
    secs = int(secs or 0)
    return ("%d:%02d:%02d" % (secs // 3600, secs // 60 % 60, secs % 60) if secs >= 3600 else
            "%d:%02d" % (secs // 60, secs % 60))


def num(x):
    return ("%.1f" % x).rstrip("0").rstrip(".") if isinstance(x, float) else str(x)
