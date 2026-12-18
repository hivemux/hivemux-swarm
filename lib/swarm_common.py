"""Shared by hivemux-swarm (the command) and hivemux-swarmd (the scheduler): paths, settings, which commands go out,
which tools they need, how many cores a tool may take.
hivemux-swarm (명령) 과 hivemux-swarmd (배정 담당) 가 함께 쓴다: 경로, 설정, 어떤 명령을 보낼지, 명령에 필요한 도구,
도구가 쓸 코어 수.

Python 3.9, standard library only (macOS ships 3.9 with the command line tools).
"""
import fcntl, glob, hashlib, json, os, re, shlex, socket, stat, subprocess, sys, time

from swarm_i18n import _

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AGENT = os.path.join(ROOT, "agent", "hivemux-swarm-agent")
SHARE = os.path.join(ROOT, "share")

# HIVEMUX_SWARM_HOME puts settings and state in one folder (tests, a second cluster)
# HIVEMUX_SWARM_HOME 은 설정과 상태를 한 폴더에 둔다 (시험, 두 번째 클러스터)
_home = os.environ.get("HIVEMUX_SWARM_HOME")
CONF_DIR = os.path.join(_home, "config") if _home else os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "hivemux-swarm")
DATA = os.path.join(_home, "data") if _home else os.path.join(
    os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), "hivemux-swarm")
CONF = os.path.join(CONF_DIR, "config.toml")
SOCK = os.path.join(DATA, "sock")
CM = os.path.join(DATA, "cm")
LOG = os.path.join(DATA, "swarmd.log")
HISTORY = os.path.join(DATA, "history.sqlite")
WORKERS = os.path.join(DATA, "workers")
PROJECTS = os.path.join(DATA, "projects.json")
LOCKS = os.path.join(DATA, "locks")
KEY = os.path.join(DATA, "id_ed25519")  # swarm's own ssh key / swarm 전용 ssh 키
# workers' host keys, filed under their names (not addresses), so a worker that moves is still known and a
# different machine at its old address is refused / 일꾼 호스트 키. 주소가 아니라 이름으로 적어 둔다: 주소가 바뀌어도
# 알아보고, 옛 주소에 있는 다른 기계는 거절한다
KNOWN = os.path.join(DATA, "known_hosts")
# where each project's Docker commands go: the engine that has its containers (the scheduler writes, the hook reads)
# 프로젝트마다 Docker 명령이 가는 곳: 컨테이너가 있는 엔진 (배정 담당이 쓰고 훅이 읽는다)
DOCKER_HOMES = os.path.join(DATA, "docker-homes.json")
DOCKER_HOME_S = 86400
# where each project's last build ran, so commands that use its outputs follow it there (the scheduler and the hook
# write, the hook and run read) / 프로젝트마다 마지막 빌드가 돈 곳. 산출물을 쓰는 명령이 그리로 간다
BUILD_HOMES = os.path.join(DATA, "build-homes.json")
PROJECT_FILE = ".hivemux-swarm.toml"
# swarm's own folder in a project: Xcode's outputs on a worker, an app brought back. Never sent; on the master it
# ignores itself (a .gitignore of *) / 프로젝트 안 swarm 의 폴더: 일꾼에서 Xcode 산출물, 가져온 앱. 보내지 않는다
SWARM_DIR = ".hivemux/swarm"
DERIVED = SWARM_DIR + "/DerivedData"


def ensure_dirs():
    for d in (CONF_DIR, DATA, CM, WORKERS, LOCKS):
        os.makedirs(d, exist_ok=True)
    os.chmod(CM, 0o700)


# ------------------------------------------------------------------ a small TOML reader / 작은 TOML 읽기
# Enough for these files: [table], [[array.of.tables]], key = string | number | bool | [array], # comments.
# 이 파일들에 필요한 만큼: [표], [[표 배열]], 키 = 문자열 | 숫자 | 참거짓 | [배열], # 주석.
def _value(s, where):
    s = s.strip()
    if s.startswith('"') or s.startswith("'"):
        q = s[0]
        if q == '"':
            return json.loads(s)
        return s[1:-1]
    if s in ("true", "false"):
        return s == "true"
    if s.startswith("["):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items, buf, depth, quote, esc = [], "", 0, None, False
        for ch in inner:
            if quote:
                buf += ch
                if esc:
                    esc = False
                elif ch == "\\" and quote == '"':
                    esc = True   # \" stays inside the string / \" 는 문자열 안
                elif ch == quote:
                    quote = None
                continue
            if ch in "\"'":
                quote = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
            elif ch == "," and depth == 0:
                if buf.strip():
                    items.append(_value(buf, where))
                buf = ""
                continue
            buf += ch
        if buf.strip():
            items.append(_value(buf, where))
        return items
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        raise ValueError(_("%s: cannot read value %r", where, s))


def _strip_comment(line):
    out, quote, esc = "", None, False
    for ch in line:
        if quote:
            if esc:
                esc = False
            elif ch == "\\" and quote == '"':
                esc = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        out += ch
    return out.strip()


def _open_brackets(line):
    """[ minus ] outside quoted strings: more than 0 means an array goes on to the next line.
    따옴표 밖의 [ 수에서 ] 수를 뺀 것: 0 보다 크면 배열이 다음 줄로 이어진다."""
    n, quote, esc = 0, None, False
    for ch in line:
        if quote:
            if esc:
                esc = False
            elif ch == "\\" and quote == '"':
                esc = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "[":
            n += 1
        elif ch == "]":
            n -= 1
    return n


def parse_toml(text, name="toml"):
    root, cur = {}, None
    cur = root
    pending = ""
    for n, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw)
        if pending:
            line = pending + " " + line
            pending = ""
        if not line:
            continue
        if _open_brackets(line) > 0 and "=" in line:
            pending = line
            continue
        where = "%s:%d" % (name, n)
        if line.startswith("[["):
            path = line.strip("[] ").split(".")
            t = root
            for p in path[:-1]:
                t = t.setdefault(p, {})
            arr = t.setdefault(path[-1], [])
            cur = {}
            arr.append(cur)
        elif line.startswith("["):
            t = root
            for p in line.strip("[] ").split("."):
                t = t.setdefault(p.strip(), {})
            cur = t
        else:
            k, sep, v = line.partition("=")
            if not sep:
                raise ValueError(_("%s: expected key = value", where))
            cur[k.strip().strip('"')] = _value(v, where)
    return root


def read_toml(path):
    try:
        with open(path) as f:
            return parse_toml(f.read(), path)
    except FileNotFoundError:
        return {}


# ------------------------------------------------------------------ settings / 설정
DEFAULTS = {
    "master": {"reserve_cores": 2, "reserve_mem_gb": 4, "use": True, "beacon_port": 47321,
               # what the hook sends: "checks" (tests, type checks, lints, when this Mac is busy) or "lines" (the
               # older way: every line of a folder given to a worker that can run there)
               # 훅이 보내는 것: "checks" (이 Mac 이 바쁠 때 테스트, 타입 검사, 린트) 또는 "lines" (예전 방식)
               "send": "checks",
               # shims = true: a check inside a script (npx, npm run check) is sent too, by shims first on PATH
               # shims = true: 스크립트 안의 검사 (npx, npm run check) 도 PATH 앞의 shim 으로 보낸다
               "shims": False},
    "limits": {"min_disk_gb": 10, "sessions_per_conn": 8, "max_conns": 6, "start_conns": 2, "queue_wait_s": 10, "check_wait_s": 240,
               "copy_keep_days": 14, "stale_s": 10, "answer_s": 1.0},
    "install": {"mode": "on-demand"},
    # a project folder is given to a worker by itself at its first program line / 첫 프로그램 줄에 폴더를 스스로 맡긴다
    "assign": {"auto": True, "retry_s": 120},
    "worker": [],
}


def load_config():
    c = read_toml(CONF)
    out = {}
    for k, v in DEFAULTS.items():
        if isinstance(v, dict):
            out[k] = dict(v)
            got = c.get(k, {}) or {}
            for kk, vv in (got.items() if isinstance(got, dict) else []):
                d = v.get(kk)
                if isinstance(d, (int, float)) and not isinstance(d, bool) and not isinstance(vv, (int, float)):
                    # a number written as text ("2"): read it, else keep the default / 글자로 쓴 숫자
                    try:
                        vv = type(d)(float(vv)) if isinstance(d, int) and float(vv).is_integer() else float(vv)
                    except (TypeError, ValueError):
                        vv = d
                out[k][kk] = vv
        else:
            out[k] = c.get(k, v)
    # one named before IP addresses were named whole (192 for 192.168.1.5) keeps that name and its state, when no
    # other worker would have had it / IP 주소를 통째로 이름 짓기 전에 이름이 붙은 것 (192.168.1.5 는 192) 은 그 이름과
    # 상태를 지닌다. 다른 일꾼이 같은 이름을 가졌을 리 없을 때
    oldname = lambda h: re.sub(r"[^A-Za-z0-9_-]", "-", h.split("@")[-1].split(".")[0]) or "worker"  # noqa: E731
    olds = [oldname(w["host"]) for w in out["worker"]] + [w["name"] for w in out["worker"] if w.get("name")]
    for w in out["worker"]:
        if not w.get("name"):
            w["name"] = worker_name(w["host"])
            old = oldname(w["host"])
            if old != w["name"] and olds.count(old) == 1 and os.path.exists(os.path.join(WORKERS, old + ".json")) \
                    and not os.path.exists(os.path.join(WORKERS, w["name"] + ".json")):
                w["name"] = old
        if w["name"] == MASTER_NAME:
            w["name"] = "worker-" + MASTER_NAME   # one from before the name was kept / 이름을 막기 전의 것
    return out


MASTER_NAME = "master"   # the master's own name in placement and status: no worker takes it / 일꾼은 못 쓴다


def worker_name(host):
    """A worker's name from its host: the first label of a host name, the whole of an IP address.
    호스트로 지은 일꾼 이름: 호스트 이름은 첫 마디, IP 주소는 전체."""
    h = addr_of(host).strip("[]")
    if not (re.match(r"^\d+(\.\d+){3}$", h) or ":" in h):
        h = h.split(".")[0]
    return re.sub(r"[^A-Za-z0-9_-]+", "-", h).strip("-") or "worker"


def toml_str(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_str(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)


def write_config(c):
    """Writes the whole file back (comments are not kept). / 파일 전체를 다시 쓴다 (주석은 남지 않는다)."""
    ensure_dirs()
    lines = ["# hivemux swarm settings. hivemux swarm add/remove edit the [[worker]] list.",
             "# hivemux swarm 설정. hivemux swarm add/remove 가 [[worker]] 목록을 고친다.", ""]
    for sect in ("master", "limits", "install", "assign"):
        lines.append("[%s]" % sect)
        for k, v in c.get(sect, {}).items():
            if DEFAULTS.get(sect, {}).get(k) != v:
                lines.append("%s = %s" % (k, toml_str(v)))
        lines.append("")
    for w in c.get("worker", []):
        lines.append("[[worker]]")
        for k, v in w.items():
            lines.append("%s = %s" % (k, toml_str(v)))
        lines.append("")
    tmp = CONF + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines))
    os.replace(tmp, CONF)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


# ------------------------------------------------------------------ projects / 프로젝트
def git_root(d):
    try:
        r = subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def repo_of(root):
    """(the repository's shared git folder, root's place in its checkout) for a project in a git checkout or a linked
    worktree, or None: two roots with the same are the same project on different branches, nearly the same files.
    git 체크아웃이나 연결된 워크트리 안 프로젝트의 (저장소가 함께 쓰는 git 폴더, 체크아웃 안에서 root 의 자리), 아니면
    None: 같은 값의 두 root 는 가지만 다른 같은 프로젝트로, 파일이 거의 같다."""
    d = os.path.realpath(root)
    while True:
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            common = g
            break
        if os.path.isfile(g):
            try:
                with open(g, encoding="utf-8", errors="surrogateescape") as f:
                    line = f.readline().strip()
                if not line.startswith("gitdir:"):
                    return None
                gd = os.path.join(d, line[7:].strip())
                cf = os.path.join(gd, "commondir")
                if not os.path.isfile(cf):
                    return None   # a submodule: its own repository / 서브모듈: 따로인 저장소
                with open(cf, encoding="utf-8", errors="surrogateescape") as f:
                    common = os.path.join(gd, f.read().strip())
            except OSError:
                return None
            break
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up
    return os.path.realpath(common), os.path.relpath(os.path.realpath(root), d)


def registered():
    return read_json(PROJECTS, {"on": [], "off": []})


def _off(path, reg):
    return any(path == off or path.startswith(off.rstrip("/") + "/") for off in reg.get("off", []))


def managed_worktrees():
    """Where `hivemux worktree add` puts worktrees (HIVEMUX_WORKTREES_DIR moves it, for tests).
    `hivemux worktree add` 가 워크트리를 두는 곳 (HIVEMUX_WORKTREES_DIR 로 옮긴다. 시험용)."""
    return os.path.realpath(os.environ.get("HIVEMUX_WORKTREES_DIR") or
                            os.path.expanduser("~/.local/share/hivemux/worktrees"))


def managed_roots():
    """managed_worktrees() and its .noindex twin: hivemux now puts new worktrees under worktrees.noindex (Spotlight skips it).
    managed_worktrees() 와 그 .noindex 짝: hivemux 는 새 워크트리를 worktrees.noindex 아래 둔다 (Spotlight 가 건너뛴다)."""
    top = managed_worktrees()
    return [top, top + ".noindex"]


def under(path, top):
    return path == top or path.startswith(top.rstrip("/") + "/")


def _project_up(d, reg):
    """The nearest folder from d up that is on (a .hivemux-swarm.toml, or listed by `on`), and its settings.
    d 에서 위로 가장 가까운 켜진 폴더 (.hivemux-swarm.toml, 또는 `on` 으로 등록) 와 그 설정."""
    while True:
        f = os.path.join(d, PROJECT_FILE)
        if os.path.isfile(f):
            return d, read_toml(f)
        if d in reg.get("on", []):
            return d, {}
        parent = os.path.dirname(d)
        if parent == d:
            return None, {}
        d = parent


def linked_worktree(d):
    """For the top of a linked git worktree (`git worktree add`): its main checkout's folder ("" for a bare
    repository's). None for anything else: a plain checkout, a submodule, a folder inside one.
    연결된 git 워크트리 (`git worktree add`) 의 맨 위면 본 체크아웃의 폴더 (bare 저장소면 ""). 다른 것 (보통 체크아웃,
    서브모듈, 그 안의 폴더) 이면 None."""
    g = os.path.join(d, ".git")
    if not os.path.isfile(g):
        return None
    try:
        with open(g, encoding="utf-8", errors="surrogateescape") as f:
            line = f.readline().strip()
        if not line.startswith("gitdir:"):
            return None
        gd = os.path.join(d, line[7:].strip())
        # only a worktree's git folder names the shared one; a submodule's does not
        # 워크트리의 git 폴더만 함께 쓰는 폴더를 적는다. 서브모듈의 것은 아니다
        with open(os.path.join(gd, "commondir"), encoding="utf-8", errors="surrogateescape") as f:
            common = os.path.realpath(os.path.join(gd, f.read().strip()))
    except OSError:
        return None
    return os.path.dirname(common) if os.path.basename(common) == ".git" else ""


def project_where(cwd):
    """(project root, its settings, the enclosing project) for cwd, or (None, {}, None). A linked git worktree is a
    project of its own (its own copy, build home and installs) with the settings of the project it lies in, or of
    its main checkout's when it lies elsewhere: the enclosing project's copy never holds it. Another checkout inside
    (a submodule, a repository inside) stays part of the project around it.
    cwd 의 (프로젝트 루트, 설정, 감싼 프로젝트). 없으면 (None, {}, None). 연결된 git 워크트리는 따로 프로젝트다 (자기
    사본, 빌드 집, 설치). 설정은 그것이 든 프로젝트의 것, 다른 곳에 있으면 본 체크아웃의 프로젝트의 것: 감싼 프로젝트의
    사본은 그것을 담지 않는다. 안에 든 다른 체크아웃 (서브모듈, 안의 저장소) 은 감싼 프로젝트의 일부로 남는다."""
    cwd = os.path.realpath(cwd)
    reg = registered()
    if _off(cwd, reg):
        return None, {}, None
    root, settings = _project_up(cwd, reg)
    outer = None
    if not root:
        # a linked worktree elsewhere of a checkout that is on: the nearest .git says
        # 켜진 체크아웃의 다른 곳에 있는 연결된 워크트리: 가장 가까운 .git 이 말한다
        d = cwd
        while not os.path.lexists(os.path.join(d, ".git")):
            if os.path.dirname(d) == d:
                return None, {}, None
            d = os.path.dirname(d)
        main = linked_worktree(d)
        if not main or _off(main, reg):
            return None, {}, None
        outer, settings = _project_up(main, reg)
        if not outer:
            # a worktree hivemux made itself (`hivemux worktree add`) is on without its checkout being listed
            # hivemux 가 만든 워크트리 (`hivemux worktree add`) 는 본 체크아웃을 등록하지 않아도 켜진다
            if not any(under(d, t) for t in managed_roots()):
                return None, {}, None
            outer, settings = main, read_toml(os.path.join(main, PROJECT_FILE))
        root = d
    # worktrees inside, each the root of what lies in it; in a folder outside git, any checkout inside
    # 안의 워크트리: 저마다 그 안의 루트. git 밖 폴더 안이면 어느 체크아웃이든
    top, d = root, root
    plain = None
    for name in os.path.relpath(cwd, root).split("/") if cwd != root else []:
        d = os.path.join(d, name)
        if os.path.lexists(os.path.join(d, ".git")):
            if plain is None:
                plain = not in_git(top)
            if plain or linked_worktree(d) is not None:
                outer, top = outer or root, d
                plain = False
    return top, settings, outer


def project_of(cwd):
    """(project root, its settings) when cwd is in a project hivemux swarm may send out, else (None, {}).
    A project is on when it has a .hivemux-swarm.toml, or `hivemux swarm on` listed it; `off` wins. A linked git
    worktree is a project of its own (project_where).
    cwd 가 내보내도 되는 프로젝트 안이면 (루트, 설정), 아니면 (None, {}).
    .hivemux-swarm.toml 이 있거나 `hivemux swarm on` 으로 등록하면 켜진다. `off` 가 이긴다. 연결된 git 워크트리는 따로
    프로젝트다 (project_where)."""
    return project_where(cwd)[:2]


def project_id(root):
    return os.path.basename(root) + "-" + hashlib.sha1(root.encode()).hexdigest()[:6]


# ------------------------------------------------------------------ commands / 명령
DEFAULT_COMMANDS = os.path.join(SHARE, "commands.toml")


def commands_conf():
    return read_toml(DEFAULT_COMMANDS).get("commands", {})


def command_patterns(project_settings=None):
    c = read_toml(DEFAULT_COMMANDS)
    pats = list(c.get("commands", {}).get("send", []))
    ps = (project_settings or {}).get("commands", {})
    pats += list(ps.get("add", []))
    remove = set(ps.get("remove", []))
    return [p for p in pats if p not in remove], list(ps.get("remove", []))


SHELL_SEP = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")


def _simple_parts(cmd):
    """The commands of a line, split at && || ; | and line ends (rough: enough to spot a test or a build).
    줄의 명령들을 && || ; | 와 줄 끝에서 나눈다 (대충: 테스트나 빌드를 알아볼 만큼)."""
    return [p for p in SHELL_SEP.split(cmd.strip().replace("\\\n", " ")) if p.strip()]


def _words(part):
    try:
        w = shlex.split(part)
    except ValueError:
        w = part.split()
    while w and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w[0]):
        w = w[1:]
    return w


def matches(pattern, part):
    """A pattern like "npm test" or "cargo build*" against one command: its words begin with the pattern's words;
    a trailing * on the last word matches any word that starts with it.
    "npm test" 나 "cargo build*" 같은 패턴을 명령 하나에: 명령의 단어가 패턴의 단어로 시작하면 맞다."""
    pw, w = pattern.split(), _words(part)
    if len(w) < len(pw):
        return False
    for i, p in enumerate(pw):
        if p.endswith("*") and i == len(pw) - 1:
            if not w[i].startswith(p[:-1]):
                return False
        elif w[i] != p:
            return False
    return True


def heavy(cmd, project_settings=None):
    """The pattern that makes this line worth sending out, or None. / 이 줄을 보낼 만하게 만드는 패턴, 없으면 None."""
    send, remove = command_patterns(project_settings)
    parts = _simple_parts(cmd)
    for part in parts:
        if any(matches(r, part) for r in remove):
            return None
    for part in parts:
        for p in send:
            if matches(p, part):
                return p
    return None


# the tool a command needs on the worker, by its first word / 첫 단어로 본 일꾼에 필요한 도구
TOOL_OF = {
    "npm": "node", "npx": "node", "node": "node", "jest": "node", "vitest": "node", "tsc": "node", "next": "node",
    "vite": "node", "pnpm": "pnpm", "yarn": "yarn", "bun": "bun", "deno": "deno",
    "pytest": "python3", "python": "python3", "python3": "python3", "uv": "uv", "poetry": "poetry", "tox": "tox",
    "cargo": "cargo", "rustc": "cargo", "go": "go", "make": "make", "cmake": "cmake", "ninja": "ninja",
    "gradle": "gradle", "./gradlew": "java", "mvn": "mvn", "swift": "swift", "xcodebuild": "xcodebuild",
    "bundle": "bundle", "rake": "rake", "rspec": "bundle", "mix": "mix", "dotnet": "dotnet", "ffmpeg": "ffmpeg", "mise": "mise",
}
# a tool that needs another tool too / 다른 도구도 필요한 도구
TOOL_NEEDS = {"pnpm": ["node"], "yarn": ["node"]}
SKIP_WORDS = {"cd", "env", "time", "nice", "sudo", "exec", "command", "echo", "export", "set", "true", "test", "["}


def _runs_args(w, cwd):
    """The command a wrapper runs: `mise exec -- node x` -> node x, and a project script that runs its arguments
    (`bin/run node x`, whose body has "$@"); else None. / 감싸는 것이 돌리는 명령: mise exec 뒤, 그리고 인자를 돌리는
    프로젝트 스크립트 (본문에 "$@")."""
    if w[:1] == ["mise"] and len(w) > 2 and w[1] in ("exec", "x"):
        return w[w.index("--") + 1:] if "--" in w else None
    if cwd and len(w) > 1 and "/" in w[0] and not w[0].startswith("/"):
        try:
            with open(os.path.join(cwd, w[0]), encoding="utf-8", errors="replace") as f:
                text = f.read(65536)
        except OSError:
            return None
        if '"$@"' in text and text.startswith("#!"):
            return w[1:]
    return None


def tools_named(text):
    """The tools a text names by their own place (/opt/homebrew/bin/mise -> mise), those swarm knows.
    글이 자기 자리로 부르는 도구 중 swarm 이 아는 것."""
    out = []
    for m in re.finditer(r"(?:/opt/homebrew|/usr/local)/s?bin/[\w.+-]+|~?/[^\s'\"`]*/\.local/share/mise/shims/[\w.+-]+",
                         text or ""):
        t = TOOL_OF.get(tool_path(m.group(0)) or "")
        if t and t not in out:
            out.append(t)
    return out


def tools_for(cmd, cwd=None):
    out = []
    for part in _simple_parts(cmd):
        w = _words(part)
        if not w or w[0] in SKIP_WORDS:
            continue
        for _i in range(3):
            # what a wrapper runs needs its own tools too (bin/run node x: node, at the master's version)
            # 감싸는 것이 돌리는 것도 제 도구가 필요하다 (bin/run node x: 마스터 버전의 node)
            inner = _runs_args(w, cwd)
            if not inner:
                break
            for x in ([TOOL_OF["mise"]] if w[0] == "mise" else []):
                if x not in out:
                    out.append(x)
            w = inner
        t = TOOL_OF.get(w[0])
        if t:
            for x in TOOL_NEEDS.get(t, []) + [t]:
                if x not in out:
                    out.append(x)
    return out


def parallel_env(cmd, cores):
    """Environment that keeps test and build tools to the cores they were given.
    테스트·빌드 도구가 받은 코어만 쓰게 하는 환경 변수."""
    n = str(max(1, int(round(cores))))
    env = {"CARGO_BUILD_JOBS": n, "MAKEFLAGS": "-j" + n, "CMAKE_BUILD_PARALLEL_LEVEL": n,
           "VITEST_MAX_THREADS": n, "VITEST_MIN_THREADS": "1", "PYTEST_XDIST_AUTO_NUM_WORKERS": n,
           "GOMAXPROCS": n, "GOFLAGS": "-p=" + n, "JEST_WORKERS": n}
    return env


NODE_CMD = re.compile(r"(^|[\s;&|(/])(npx|npm|pnpm|yarn|node|svelte-check|tsc|vitest|eslint|vite|prettier|jest)(\s|$)")


def node_heap_mb(cmd, free_gb, used_gb=0):
    """Heap (MB) a node line gets on a computer with free_gb of memory for it: 60% of that, 4096 to 8192, and at
    least 1.8 times what the line used last time (used_gb: a heap is a ceiling, not a reservation, and a line that
    needed 4.6 GB dies at 4 GB); 0 when the line is no node tool. / 그 컴퓨터에서 node 줄이 받을 힙 (MB): 여유의 60%,
    4096~8192, 지난번 쓴 양 (used_gb) 의 1.8배 이상 (힙은 상한이지 예약이 아니다. 4.6GB 쓴 줄은 4GB 에서 죽는다).
    node 도구가 아니면 0."""
    if not NODE_CMD.search(cmd or ""):
        return 0
    return int(min(8192, max(4096, free_gb * 1024 * 0.6, used_gb * 1024 * 1.8)))


def with_heap(env, base, heap):
    """env with NODE_OPTIONS carrying --max-old-space-size=heap, unless the caller set one (theirs stays).
    호출한 쪽이 정하지 않았을 때만 NODE_OPTIONS 에 힙 크기를 싣는다."""
    env = dict(env)
    own = env.get("NODE_OPTIONS") or base.get("NODE_OPTIONS") or ""
    if heap and "max-old-space-size" not in own:
        env["NODE_OPTIONS"] = (own + " --max-old-space-size=%d" % heap).strip()
    return env


def keep_own_flags(env, base):
    """parallel_env on top of the user's own GOFLAGS / MAKEFLAGS: theirs stay, and a -p / -j they set wins.
    사용자 자신의 GOFLAGS / MAKEFLAGS 위에 얹는다: 그들의 값은 남고, 그들이 정한 -p / -j 가 이긴다."""
    env = dict(env)
    for k, mine in (("GOFLAGS", r"(^|\s)-p[= ]"), ("MAKEFLAGS", r"(^|\s)-[A-Za-z]*j|--jobs|^[A-Za-z]*j[0-9]*(\s|$)")):
        own = (base.get(k) or "").strip()
        if own and k in env:
            env[k] = own if re.search(mine, own) else own + " " + env[k]
    return env


# what belongs to this Mac's session, not to the job: not sent with a job to a worker
# 작업이 아니라 이 Mac 의 세션에 속한 것: 일꾼에 보내는 작업에 싣지 않는다
HOST_ENV = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "PWD", "OLDPWD", "SHLVL", "_", "TERM", "DISPLAY",
            "MAIL", "PS1", "VIRTUAL_ENV", "COMMAND_MODE", "SECURITYSESSIONID", "LaunchInstanceID", "TMUX", "TMUX_PANE"}
HOST_ENV_PREFIX = ("SSH_", "XPC_", "__", "TERM_", "MISE_", "PYENV_", "NVM_", "CONDA_", "HOMEBREW_", "ITERM",
                   "HIVEMUX_", "Apple_")


# where this Mac keeps its toolchains (a JDK, Xcode, compilers and their flags, certificates, wrappers): a worker
# keeps its own elsewhere / 이 Mac 이 툴체인을 두는 곳 (JDK, Xcode, 컴파일러와 그 옵션, 인증서, 감싸는 도구): 일꾼은 제
# 것을 다른 곳에 둔다
TOOLCHAIN_ENV = {"JAVA_HOME", "JDK_HOME", "GRAALVM_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_NDK_HOME",
                 "ANDROID_NDK_ROOT", "NDK_HOME", "DEVELOPER_DIR", "SDKROOT", "TOOLCHAINS", "CC", "CXX", "CPP", "LD",
                 "AR", "NM", "RANLIB", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "OBJCFLAGS", "LIBRARY_PATH",
                 "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR",
                 "LD_LIBRARY_PATH", "CMAKE_PREFIX_PATH", "OPENSSL_DIR", "OPENSSL_ROOT_DIR", "SSL_CERT_FILE",
                 "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "RUSTC",
                 "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTDOC", "CARGO_HOME", "RUSTUP_HOME",
                 "RUSTUP_TOOLCHAIN", "CARGO_TARGET_DIR", "GOROOT", "GOPATH", "GOBIN", "GOTOOLCHAIN", "PYTHONHOME",
                 "PYTHONPATH", "GEM_HOME", "GEM_PATH", "BUNDLE_PATH", "RUBY_ROOT", "NODE_PATH", "VOLTA_HOME",
                 "BUN_INSTALL", "PNPM_HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH",
                 "COMPOSE_FILE", "CCACHE_DIR", "SCCACHE_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                 "XDG_STATE_HOME", "EDITOR", "VISUAL", "GIT_EDITOR", "PAGER", "BROWSER", "SSH_AUTH_SOCK"}
TOOLCHAIN_PREFIX = ("DYLD_", "RBENV_", "JENV_", "SDKMAN_", "ASDF_", "CCACHE_", "SCCACHE_")


def _mac_path(p):
    """True when p names something on this Mac outside SAME_PATHS: it is there, or the folder it would be in is.
    p 가 SAME_PATHS 밖의 이 Mac 의 것을 가리키면 True: 있거나, 들어갈 폴더가 있다."""
    p = p.rstrip("/") or "/"
    if p == "/" or (p + "/").startswith(SAME_PATHS):
        return False
    up = os.path.dirname(p)
    return os.path.exists(p) or (up != "/" and os.path.isdir(up))


def forward_env(base, root=None, remote_root=None):
    """The caller's environment for a job on a worker (settings.json env, DATABASE_URL, NODE_OPTIONS, ...): without
    what belongs to this Mac's session or its toolchains, or names a path of this Mac (its home or any folder outside
    the project); paths in the project become the copy's.
    일꾼 작업에 실을 호출한 쪽의 환경 (settings.json env, DATABASE_URL, NODE_OPTIONS ...): 이 Mac 의 세션이나 툴체인에
    속하거나, 이 Mac 의 경로 (홈이나 프로젝트 밖의 폴더) 를 가리키는 것은 뺀다. 프로젝트 안의 경로는 사본 경로로."""
    home = os.path.expanduser("~").rstrip("/")
    inside = re.compile(re.escape(root.rstrip("/")) + r"(?=/|$|[:;,\s\"'=])") if root else None
    out = {}
    for k, v in base.items():
        if k in HOST_ENV or k.startswith(HOST_ENV_PREFIX) or k in TOOLCHAIN_ENV or k.startswith(TOOLCHAIN_PREFIX):
            continue
        rest = inside.sub("\0", v) if inside else v
        if home and home + "/" in rest + "/":
            continue
        # another path that is there on this Mac (/opt/homebrew/..., /Applications/...): this Mac's. Not one only
        # like a path (PUBLIC_URL=/app, API_PREFIX=/api/v1) nor one the same everywhere (/dev/null)
        # 이 Mac 에 있는 다른 경로: 이 Mac 의 것. 경로처럼 보이기만 하는 것 (PUBLIC_URL=/app) 이나 어디서나 같은 것
        # (/dev/null) 은 아니다
        if any(_mac_path(m.group(1)) for m in re.finditer(r"(?:^|[:=;,\s])(/(?!/)[^:;,\s\"']*)", rest)):
            continue
        out[k] = inside.sub(lambda _m: remote_root, v) if inside and remote_root else v
    return out


# what a dependency install may need from Claude's environment: the variables the package managers' settings files in
# the project name (an .npmrc's //npm.pkg.github.com/:_authToken=${GITHUB_NPM_TOKEN}), and the ones they read by
# themselves (private registries and indexes)
# 의존성 설치가 Claude 의 환경에서 필요로 할 수 있는 것: 프로젝트 안 패키지 관리자 설정 파일이 이름으로 부르는 변수
# (.npmrc 의 ${GITHUB_NPM_TOKEN}), 그리고 그들이 스스로 읽는 변수 (사설 저장소와 인덱스)
DEPS_SETTINGS = (".npmrc", ".yarnrc.yml", ".yarnrc", "bunfig.toml", "pip.conf", "uv.toml", "poetry.toml", ".bundle/config")
DEPS_ENV = re.compile(r"^(?:NPM_TOKEN|NODE_AUTH_TOKEN|npm_config_\w+|NPM_CONFIG_\w+|YARN_NPM_\w+|UV_INDEX(?:_\w+)?|"
                      r"UV_DEFAULT_INDEX|UV_EXTRA_INDEX_URL|PIP_INDEX_URL|PIP_EXTRA_INDEX_URL|POETRY_HTTP_BASIC_\w+|"
                      r"POETRY_PYPI_TOKEN_\w+|BUNDLE_\w+__\w+|HEX_\w+)$")
DEPS_ENV_NAMED = re.compile(r"\$\{(?:env\.)?([A-Za-z_]\w*)(?::?-[^}]*)?\}|\$([A-Za-z_]\w*)")


def deps_env(root, base):
    """The part of the caller's environment a dependency install in root's copy gets: the variables named in the
    package managers' settings files at the root and up to two levels down, and those they read by themselves, as a
    job there gets them (forward_env). Never kept on disk: it may hold tokens.
    root 사본의 의존성 설치가 받는 호출한 쪽 환경: root 와 두 단계 아래까지 패키지 관리자 설정 파일이 부르는 변수와
    그들이 스스로 읽는 변수. 그곳 작업이 받는 그대로 (forward_env). 디스크에 남기지 않는다: 토큰일 수 있다."""
    if not root:
        return {}
    named = set()
    for pat in ("", "*/", "*/*/"):
        for f in DEPS_SETTINGS:
            for p in glob.glob(os.path.join(glob.escape(root), pat + f)):
                if "/node_modules/" in p:
                    continue
                try:
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        text = fh.read(65536)
                except OSError:
                    continue
                named.update(a or b for a, b in DEPS_ENV_NAMED.findall(text))
    fwd = forward_env(base, root)
    return {k: v for k, v in fwd.items() if k in named or DEPS_ENV.match(k)}


# dependency installs, by lock file: (lock file, folder it fills, command) / 잠금 파일로 본 의존성 설치
DEPS = [
    ("pnpm-lock.yaml", "node_modules", "pnpm install --frozen-lockfile"),
    ("yarn.lock", "node_modules", "yarn install --frozen-lockfile"),
    ("bun.lockb", "node_modules", "bun install --frozen-lockfile"),
    ("bun.lock", "node_modules", "bun install --frozen-lockfile"),
    ("package-lock.json", "node_modules", "npm ci --no-audit --no-fund"),
    ("uv.lock", ".venv", "uv sync --frozen"),
    ("poetry.lock", ".venv", "poetry install --no-interaction"),
    ("Gemfile.lock", ".bundle", "bundle install"),
    ("mix.lock", "deps", "mix deps.get"),
]
# folders not searched for lock files: what installs fill, and other people's code / 잠금 파일을 찾지 않는 폴더
DEPS_SKIP = {"deps", "_build", "vendor", ".bundle"}
# installs only the jobs that use these tools need (a Gemfile for CocoaPods in a React Native app): below the root
# made when such a job comes; a failure keeps only those jobs here / 이 도구를 쓰는 작업만 필요한 설치 (React Native
# 앱의 CocoaPods 용 Gemfile): 루트 아래의 것은 그런 작업이 올 때 한다. 실패해도 그 작업만 여기 남는다
DEPS_FOR = {"bundle install": {"bundle", "rake"}, "mix deps.get": {"mix"}}
# folders of examples and docs: their installs are made only for a job inside them
# 예제와 문서 폴더: 그 설치는 그 안의 작업을 위해서만 한다
EXAMPLE_DIRS = {"examples", "example", "samples", "sample", "demo", "demos", "docs", "doc", "website", "fixtures",
                "testdata"}
_deps_seen = {}


def deps_of(root):
    """[(lock file, folder, command, hash)] for the dependency installs a project needs on a worker, paths relative
    to root: at the root and in folders up to two levels down (client/, packages/api/), each folder once; only lock
    files a copy gets (not in a folder git ignores).
    프로젝트가 일꾼에서 필요한 의존성 설치들. root 와 그 아래 두 단계까지의 폴더에서, 폴더마다 한 번. 사본에 가는
    잠금 파일만 (git 이 무시하는 폴더의 것은 아니다)."""
    hit = _deps_seen.get(root)
    if hit and time.time() - hit[0] < 5:
        return hit[1]
    git = git_root(root) is not None
    skip = set(NEVER_SEND) | DEPS_SKIP | (set() if git else set(output_dirs()))
    subs = [""]
    for sub in subs:
        if sub.count("/") >= 2:
            continue
        try:
            names = sorted(os.listdir(os.path.join(root, sub)))
        except OSError:
            continue
        for n in names:
            rel = sub + n + "/"
            p = os.path.join(root, rel)
            if n.startswith(".") or n in skip or rel.startswith(NEVER_SEND_PATHS) or \
                    not os.path.isdir(p) or os.path.islink(p[:-1]) or os.path.exists(os.path.join(p, ".git")):
                continue
            subs.append(rel)
    found = []
    for sub in subs:
        seen_dirs = set()
        for lock, d, cmd in DEPS:
            if os.path.isfile(os.path.join(root, sub, lock)) and d not in seen_dirs:
                found.append((sub + lock, sub + d, cmd))
                seen_dirs.add(d)
    if git and found:
        # what git ignores is not in the copy / git 이 무시하는 것은 사본에 없다
        sent = _git_files(root, "--cached", "--others", "--exclude-standard", "--", *[f[0] for f in found])
        if sent is not None:   # git did not answer: every install, not none / git 이 답하지 않았다: 없음이 아니라 전부
            found = [f for f in found if f[0] in set(sent)]
    out = []
    for lock, d, cmd in found:
        try:
            with open(os.path.join(root, lock), "rb") as f:
                h = hashlib.sha256(f.read()).hexdigest()[:16]
        except OSError:
            continue
        out.append((lock, d, cmd, h))
    _deps_seen[root] = (time.time(), out)
    return out


def deps_upfront(lock, cmd):
    """True for an install a copy makes before its first job: not one of examples, nor one only some tools need in a
    folder below (a Gemfile for CocoaPods in ios/). The root's Gemfile.lock and mix.lock are: make test, bin/rails
    test and ruby -Itest use those gems too. / 사본이 첫 작업 전에 하는 설치면 True: 예제의 것도, 아래 폴더에서 일부
    도구만 필요한 것 (ios/ 의 CocoaPods 용 Gemfile) 도 아니다. 루트의 Gemfile.lock 과 mix.lock 은 한다: make test,
    bin/rails test, ruby -Itest 도 그 gem 을 쓴다."""
    return (cmd not in DEPS_FOR or "/" not in lock) and not set(lock.split("/")[:-1]) & EXAMPLE_DIRS


def deps_needed(deps, root, cwd, tools):
    """The installs (entries of deps_of) a job in cwd with these tools needs: those of its folder and the folders
    above, and those of the folders below (not examples); Bundler's and mix's only for jobs that use them.
    cwd 에서 이 도구들로 도는 작업에 필요한 설치: 그 폴더와 위 폴더의 것, 그리고 아래 폴더의 것 (예제는 아니다).
    Bundler 와 mix 의 것은 그것을 쓰는 작업에만."""
    rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(root)) if cwd else "."
    rel = "" if rel == "." else rel
    out = []
    for ent in deps:
        lock, _d, cmd, _h = ent
        folder = os.path.dirname(lock)
        above = folder == "" or rel == folder or rel.startswith(folder + "/")
        below = (rel == "" or folder.startswith(rel + "/")) and deps_upfront(lock, cmd)
        if not (above or below):
            continue
        if cmd in DEPS_FOR and not DEPS_FOR[cmd] & set(tools or []):
            continue
        out.append(ent)
    return out


# folders never sent: each computer makes its own / 보내지 않는 폴더: 컴퓨터마다 따로 만든다
NEVER_SEND = [".git", "node_modules", ".venv", "venv", "target", "dist", "build", ".next", ".nuxt", ".turbo",
              ".cache", "__pycache__", ".pytest_cache", ".mypy_cache", ".gradle", "DerivedData", "coverage"]
# never sent even when git would list them: hivemux's and Claude's own working folders (browser profiles, other
# branches' worktrees) / git 이 목록에 넣어도 보내지 않는다: hivemux 와 Claude 의 작업 폴더 (브라우저 프로필, 다른 브랜치 워크트리)
NEVER_SEND_PATHS = (".hivemux/", ".claude/worktrees/")


def in_git(d):
    """Whether d is in a git checkout (a .git in it or above). / d 가 git 체크아웃 안인지 (거기나 위에 .git)"""
    d = os.path.realpath(d)
    while True:
        if os.path.lexists(os.path.join(d, ".git")):
            return True
        up = os.path.dirname(d)
        if up == d:
            return False
        d = up


def inner_projects(root):
    """The folders inside root, a folder outside git, that are projects of their own (a checkout, a worktree, a
    folder with its own .hivemux-swarm.toml), relative, each ending in /: root's copy leaves them out (each has its
    own copy, at the same place there), and the walk does not go into them.
    git 밖 폴더 root 안에서 따로인 프로젝트 (체크아웃, 워크트리, 자기 .hivemux-swarm.toml 이 있는 폴더) 들. 상대 경로,
    저마다 / 로 끝난다. root 의 사본은 이것들을 빼고 (저마다 거기 같은 자리에 자기 사본이 있다), 훑지도 않는다."""
    out = []
    names = set(NEVER_SEND) | set(output_dirs())
    for dp, dn, _fn in os.walk(root):
        rel = os.path.relpath(dp, root)
        rel = "" if rel == "." else rel + "/"
        keep = []
        for d in dn:
            if d in names or (rel + d + "/").startswith(NEVER_SEND_PATHS) or os.path.islink(os.path.join(dp, d)):
                continue
            p = os.path.join(dp, d)
            if os.path.lexists(os.path.join(p, ".git")) or os.path.isfile(os.path.join(p, PROJECT_FILE)):
                out.append(rel + d + "/")
            else:
                keep.append(d)
        dn[:] = keep
    return sorted(out)


def _git_files(root, *args):
    """git ls-files -z ARGS in root as a list, or None. / root 에서 git ls-files -z ARGS 의 목록, 안 되면 None"""
    try:
        r = subprocess.run(["git", "-C", root, "ls-files", "-z"] + list(args), capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return [f for f in r.stdout.decode("utf-8", "surrogateescape").split("\0") if f]


_size_seen = {}


def copy_size(root, settings=None):
    """About how many bytes a first copy of root takes on a worker: the files swarm sends (git's list, or the folder
    walked past what rsync leaves out) and the installs they get, as big as here. Cached ten minutes.
    root 의 첫 사본이 일꾼에서 차지할 바이트의 어림: swarm 이 보내는 파일 (git 의 목록, 또는 rsync 가 빼는 것 말고
    훑은 폴더) 과 그것이 받을 설치, 여기 크기만큼. 10분 동안 기억한다."""
    hit = _size_seen.get(root)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    settings = settings or {}
    res = results_paths(root, settings)
    files = file_list(root, (settings.get("files", {}) or {}).get("env", True), res)
    total = 0
    if files is not None:
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    else:
        skip_names = set(NEVER_SEND) | set(output_dirs())
        skip_rel = tuple(NEVER_SEND_PATHS) + tuple(r.rstrip("/") + "/" for r in res) + tuple(inner_projects(root))
        for dp, dn, fn in os.walk(root):
            rel = os.path.relpath(dp, root)
            rel = "" if rel == "." else rel + "/"
            dn[:] = [d for d in dn if d not in skip_names and not (rel + d + "/").startswith(skip_rel)]
            for f in fn:
                try:
                    total += os.lstat(os.path.join(dp, f)).st_size
                except OSError:
                    pass
    for lock, d, _cmd, _h in deps_of(root):
        fill = os.path.join(root, os.path.dirname(lock), d)
        if os.path.isdir(fill):
            try:
                out = subprocess.run(["du", "-sk", fill], capture_output=True, text=True, timeout=60).stdout
                total += int(out.split()[0]) * 1024
            except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
                pass
    _size_seen[root] = (time.time(), total)
    return total


# what a framework writes for the tools to read (types, the tsconfig they extend), ignored by git: a test or a type
# check there fails without it (vitest: "Failed to load tsconfig '.svelte-kit/tsconfig.json'"), and made there it
# could differ from here. Sent as it is here; never a build's output (.svelte-kit/output)
# 프레임워크가 도구가 읽으라고 쓰는 것 (타입, 그것들이 잇는 tsconfig). git 은 무시한다: 없으면 거기서 테스트나 타입
# 검사가 실패하고, 거기서 만들면 여기와 다를 수 있다. 여기 있는 그대로 보낸다. 빌드 산출물 (.svelte-kit/output) 은 아니다
GENERATED = {
    ("svelte.config.js", "svelte.config.ts", "svelte.config.mjs"): (".svelte-kit", ("output",)),
    ("nuxt.config.ts", "nuxt.config.js", "nuxt.config.mjs"): (".nuxt", ("dist", "cache", "analyze")),
    ("astro.config.mjs", "astro.config.ts", "astro.config.js"): (".astro", ()),
    ("react-router.config.ts", "react-router.config.js"): (".react-router", ("build",)),
}
GENERATED_MAX = (5000, 32 << 20)   # files, bytes: past this it is not what the tools read / 이보다 크면 도구가 읽는 것이 아니다
# a folder git ignores inside the sources that tools write for the code to import (i18n messages, an API client,
# a schema's types): sent as here; not caches, logs, reports or a build's outputs
# 소스 안에서 git 이 무시하는, 도구가 코드더러 가져다 쓰라고 쓰는 폴더 (다국어 문구, API 클라이언트, 스키마 타입):
# 여기 있는 그대로 보낸다. 캐시, 로그, 보고서, 빌드 산출물은 아니다
NOT_GENERATED = re.compile(r"(^|[._-])(caches?|tmp|temp|logs?|coverage|reports?|test-results|snapshots?-?diffs?)"
                           r"($|[._-])|\.log$|^\.DS_Store$|^\.env", re.I)


def _walk_files(root, rel, skip=()):
    out = []
    full = os.path.join(root, rel)
    if os.path.isfile(full):
        return [rel]
    for dp, dn, fn in os.walk(full):
        dn[:] = [x for x in dn if not os.path.islink(os.path.join(dp, x)) and
                 not (dp == full and x in skip) and x not in NEVER_SEND]
        out += [os.path.relpath(os.path.join(dp, x), root) for x in fn]
        if len(out) > GENERATED_MAX[0]:
            return None
    return out


def _gen_dirs(files):
    """(folder, kept-out subfolders) of GENERATED for the frameworks whose config is among files.
    files 에 설정이 있는 프레임워크의 GENERATED 폴더 (폴더, 빼는 하위 폴더)."""
    out = []
    for f in files:
        base, d = os.path.basename(f), os.path.dirname(f)
        for confs, (g, skip) in GENERATED.items():
            if base in confs:
                out.append((os.path.join(d, g), skip))
    return out


def is_generated(rel):
    """Whether rel lies in a GENERATED folder (at the top or in a package inside), not a kept-out part of it.
    rel 이 GENERATED 폴더 안인지 (맨 위나 안쪽 패키지), 그 가운데 빼는 부분이 아니고."""
    parts = rel.split("/")
    for confs, (g, skip) in GENERATED.items():
        for i, p in enumerate(parts[:-1]):
            if p == g:
                return not (i + 1 < len(parts) - 1 and parts[i + 1] in skip)
    return False


def generated_files(root, files):
    """What tools wrote for the code that git ignores, relative: the GENERATED folders of the frameworks whose
    config is among files, and folders git ignores inside the sources (below a folder that holds tracked files, not
    at the top) that are no cache, log or output. Taken a part at a time (a file or a folder at the top of a GENERATED
    folder, or one such ignored folder), smallest first, while the whole stays within GENERATED_MAX: a part past it
    on its own (a build an adapter left there) is no source the tools read, and stays out without the rest.
    git 이 무시하는, 도구가 코드용으로 쓴 것 (상대 경로): files 에 설정이 있는 프레임워크의 GENERATED 폴더, 그리고
    소스 안 (추적하는 파일이 있는 폴더 아래, 맨 위는 아니고) 에서 git 이 무시하는, 캐시나 로그나 산출물이 아닌 폴더.
    한 부분씩 (GENERATED 폴더 바로 아래 파일이나 폴더, 또는 무시하는 폴더 하나), 작은 것부터, 전체가 GENERATED_MAX
    안에 있는 동안 넣는다: 혼자서 그것을 넘는 부분 (어댑터가 남긴 빌드) 은 도구가 읽는 소스가 아니므로 그것만 뺀다."""
    parts = []
    gens = _gen_dirs(files)
    for d, skip in gens:
        full = os.path.join(root, d)
        try:
            names = sorted(os.listdir(full))
        except OSError:
            continue
        parts += [os.path.join(d, x) for x in names if x not in skip and x not in NEVER_SEND and
                  not os.path.islink(os.path.join(full, x))]
    ign = _git_files(root, "--others", "--ignored", "--exclude-standard", "--directory") or []
    if ign:
        dirs = set()
        for f in files:
            d = os.path.dirname(f)
            while d and d not in dirs:
                dirs.add(d)
                d = os.path.dirname(d)
        outs = set(output_dirs()) | set(NEVER_SEND)
        for x in ign:
            x = x.rstrip("/")
            parent = os.path.dirname(x)
            names = x.split("/")
            if not parent or parent not in dirs or any(n in outs or NOT_GENERATED.search(n) for n in names) or \
                    x.startswith(NEVER_SEND_PATHS) or any(x == g or x.startswith(g + "/") for g, _s in gens):
                continue
            parts.append(x)
    have, sized = set(files), []
    for part in parts:
        got = _walk_files(root, part)
        if got is None:
            continue
        mine, size = [], 0
        for x in got:
            if x in have:
                continue
            try:
                size += os.lstat(os.path.join(root, x)).st_size
            except OSError:
                continue
            mine.append(x)
        if mine and size <= GENERATED_MAX[1]:
            sized.append((size, len(mine), part, mine))
    out, size = [], 0
    for n, count, _p, mine in sorted(sized):
        if len(out) + count > GENERATED_MAX[0] or size + n > GENERATED_MAX[1]:
            continue
        out += mine
        size += n
    return out


def file_list(root, send_env=True, skip=()):
    """Relative paths to send: what git tracks or would track (.gitignore respected), the files of submodules and
    what repositories inside track, and the .env* files; not skip (what jobs make, such as [results]). Then the
    folders the copy would lack (empty_dirs), each ending in /. None when root is not a git work tree (then rsync
    walks it with NEVER_SEND).
    보낼 상대 경로: git 이 추적하거나 추적할 파일 (.gitignore 를 따름), 서브모듈의 파일과 안에 든 저장소가 추적하는
    파일, 그리고 .env* 파일. skip (작업이 만드는 것, [results] 같은) 은 빼고. 그다음 사본에 없을 폴더 (empty_dirs),
    / 로 끝나게. git 이 아니면 None."""
    # --others cannot go with --recurse-submodules: two lists / 둘은 함께 쓸 수 없어 목록을 둘로
    tracked = _git_files(root, "--cached", "--recurse-submodules")
    loose = _git_files(root, "--others", "--exclude-standard")
    if tracked is None or loose is None:
        return None
    files = []
    for f in tracked + loose:
        if f.endswith("/"):
            # a repository inside that its parent does not track: what it tracks itself (its own untracked
            # files, .env among them, stay); a linked worktree has a copy of its own (project_where)
            # 부모가 추적하지 않는, 안에 든 저장소: 그 저장소가 추적하는 것만. 연결된 워크트리는 자기 사본이 있다
            if not f.startswith(NEVER_SEND_PATHS) and linked_worktree(os.path.join(root, f[:-1])) is None:
                files += [f + x for x in _git_files(os.path.join(root, f), "--cached", "--recurse-submodules") or []]
            continue
        files.append(f)
    # deleted but not yet committed files are still listed by --cached / 지웠지만 커밋 전인 파일도 나온다
    files = [f for f in files if not f.startswith(NEVER_SEND_PATHS) and os.path.lexists(os.path.join(root, f))]
    skip = [x.strip("/") for x in skip if x.strip("/")]
    files = [f for f in files if not any(f == x or f.startswith(x + "/") for x in skip)]
    files += generated_files(root, files)
    if not send_env:
        # untracked .env.local or .envrc that .gitignore misses stay here too (committed ones are the repository's)
        # .gitignore 가 놓친 추적 안 된 .env.local, .envrc 도 여기 남는다 (커밋된 것은 저장소의 것)
        loose = set(loose)
        files = [f for f in files if not (f in loose and os.path.basename(f).startswith(".env"))]
        return files + empty_dirs(root, files, skip)
    for dirpath, dirnames, filenames in os.walk(root):
        # not other checkouts' (worktrees, nested repositories): their secrets are theirs, and their folders would
        # appear in the copy / 다른 체크아웃 (워크트리, 안에 든 저장소) 의 것은 보내지 않는다
        dirnames[:] = [d for d in dirnames if d not in NEVER_SEND and not
                       (os.path.relpath(os.path.join(dirpath, d), root) + "/").startswith(NEVER_SEND_PATHS)
                       and not os.path.exists(os.path.join(dirpath, d, ".git"))]
        for fn in filenames:
            if fn.startswith(".env"):
                rel = os.path.relpath(os.path.join(dirpath, fn), root)
                if rel not in files:
                    files.append(rel)
        if dirpath.count(os.sep) - root.count(os.sep) >= 3:
            dirnames[:] = []
    return files + empty_dirs(root, files, skip)


def empty_dirs(root, files, skip=()):
    """The folders here that a copy of files would lack: empty ones, or holding nothing that is sent (rsync sends
    files only, and a build that writes into one would fail there). Each ends in /. Not what git ignores, nor
    never-sent or output folders, nor repositories inside, nor skip.
    사본이 files 만으로는 갖지 못할 여기의 폴더: 비었거나 보내는 것이 없는 폴더 (rsync 는 파일만 보내고, 그 안에 쓰는
    빌드는 거기서 실패한다). 저마다 / 로 끝난다. git 이 무시하는 것, 보내지 않는 폴더, 산출물 폴더, 안에 든 저장소,
    skip 은 빼고."""
    # git names a folder whole when nothing in it is tracked: the empty ones, and those of untracked files
    # git 은 추적하는 것이 없는 폴더를 통째로 적는다: 빈 폴더, 그리고 추적하지 않는 파일의 폴더
    whole = [d[:-1] for d in _git_files(root, "--others", "--directory", "--exclude-standard") or [] if d.endswith("/")]
    if not whole:
        return []
    held = set()
    for d in {os.path.dirname(f) for f in files}:
        while d and d not in held:
            held.add(d)
            d = os.path.dirname(d)
    names = set(walk_skip())

    def keep(rel):
        p = os.path.join(root, rel)
        return not (names & set(rel.split("/")) or (rel + "/").startswith(NEVER_SEND_PATHS) or
                    any(rel == x or rel.startswith(x + "/") for x in skip) or os.path.islink(p) or
                    not os.path.isdir(p) or os.path.exists(os.path.join(p, ".git")))
    found, inner = [], []
    for top in whole:
        if not keep(top):
            continue
        if top not in held:
            found.append(top)
        # folders inside, empty or not: git did not look in / 안의 폴더는 비었든 아니든 git 이 들여다보지 않았다
        for dirpath, dirnames, _x in os.walk(os.path.join(root, top)):
            rel = os.path.relpath(dirpath, root)
            dirnames[:] = [d for d in dirnames if keep(rel + "/" + d)]
            inner += [rel + "/" + d for d in dirnames if rel + "/" + d not in held]
    if inner:
        # inside, what git ignores stays out (an out/ in an empty folder) / 안에서 git 이 무시하는 것은 뺀다
        try:
            r = subprocess.run(["git", "-C", root, "check-ignore", "-z", "--stdin"], capture_output=True, timeout=60,
                               input="\0".join(d + "/" for d in inner).encode("utf-8", "surrogateescape"))
            ign = [x for x in r.stdout.decode("utf-8", "surrogateescape").split("\0") if x] \
                if r.returncode in (0, 1) else None
        except (OSError, subprocess.TimeoutExpired):
            ign = None
        inner = [d for d in inner if not any((d + "/").startswith(x) for x in ign)] if ign is not None else []
    return sorted(d + "/" for d in found + inner)


# ------------------------------------------------------------------ ssh / ssh
def host_alias(name):
    return "swarm-" + name


def user_of(host):
    return host.split("@")[0] + "@" if "@" in host else ""


def addr_of(host):
    return host.split("@")[-1]


def is_tailscale(addr):
    """100.64.0.0/10 and *.ts.net / Tailscale 주소인지"""
    if addr.endswith(".ts.net"):
        return True
    m = re.match(r"^100\.(\d+)\.\d+\.\d+$", addr)
    return bool(m and 64 <= int(m.group(1)) <= 127)


TS_CLI = ["tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"]


def host_addrs():
    """Where this Mac can be reached: its .local name, LAN addresses, Tailscale address and name.
    The worker agent has the same function. / 이 Mac 에 닿는 주소들. 일꾼 에이전트에도 같은 함수가 있다."""
    def out(argv, timeout=3):
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    name = out(["scutil", "--get", "LocalHostName"])
    lan, ts = [], []
    dev = ""
    for line in out(["ifconfig"]).splitlines():
        m = re.match(r"^(\S+): flags", line)
        if m:
            dev = m.group(1)
            continue
        m = re.match(r"^\s+inet (\d+\.\d+\.\d+\.\d+)", line)
        # Wi-Fi and Ethernet only: bridges of VMs and Docker are not reachable from other Macs
        # Wi-Fi 와 유선만: VM, Docker 의 브리지는 다른 Mac 에서 닿지 않는다
        if m and re.match(r"^en\d+$", dev) and not m.group(1).startswith(("127.", "169.254.")):
            lan.append(m.group(1))
    for cli in TS_CLI:
        st = out([cli, "status", "--json", "--peers=false"])
        if st:
            try:
                d = json.loads(st)
                if d.get("BackendState") == "Running":
                    me = d.get("Self") or {}
                    ts = [ip for ip in me.get("TailscaleIPs", []) if "." in ip][:1] + \
                        [x for x in [(me.get("DNSName") or "").rstrip(".")] if x]
            except ValueError:
                pass
            break
    return {"name": name + ".local" if name else "", "lan": lan, "ts": ts}


def files_print(root, files):
    """A fingerprint of the files' sizes and mtimes (seconds: rsync -a keeps those). The agent computes the same
    over its copy: equal means the copy is already in step, so sync can skip rsync.
    파일 크기와 수정 시각(초: rsync -a 가 그대로 둔다)의 지문. 에이전트가 사본에서 같은 것을 계산한다:
    같으면 사본이 이미 맞으므로 rsync 를 건너뛴다."""
    h = hashlib.sha1()
    for f in files:
        if f.endswith("/"):
            # a folder: only that it is there (its time and size differ between disks)
            # 폴더: 있는지만 (시각과 크기는 디스크마다 다르다)
            there = "d" if os.path.isdir(os.path.join(root, f)) else "-"
            h.update(("%s\t%s\0" % (f, there)).encode("utf-8", "surrogateescape"))
            continue
        try:
            st = os.lstat(os.path.join(root, f))
            h.update(("%s\t%d\t%d\0" % (f, int(st.st_mtime), st.st_size)).encode("utf-8", "surrogateescape"))
        except OSError:
            h.update(("%s\t-\0" % f).encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def file_sigs(root, files):
    """The agent's fix input: each listed path and what rsync -a keeps of it (the agent's file_sig), NUL separated.
    에이전트 fix 의 입력: 목록의 경로마다 rsync -a 가 지키는 것 (에이전트의 file_sig), NUL 로 나눈다."""
    out = []
    for f in files:
        p = os.path.join(root, f)
        if f.endswith("/"):
            sig = "d"
        else:
            try:
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    sig = "l:" + os.readlink(p)
                elif stat.S_ISDIR(st.st_mode):
                    sig = "d"
                else:
                    sig = "f:%d:%d:%o" % (int(st.st_mtime), st.st_size, stat.S_IMODE(st.st_mode))
            except OSError:
                sig = "?"   # gone since the list: rsync says so / 목록 뒤에 사라졌다: rsync 가 알린다
        out += [f, sig]
    return "\0".join(out).encode("utf-8", "surrogateescape")


def _opt_path(p):
    """A path inside an -o value: ssh splits those at spaces unless quoted. / -o 값 안의 경로: 공백에서 나뉘지 않게"""
    return '"%s"' % p if re.search(r"\s", p) else p


def ssh_base(w, first=()):
    """ssh options for a worker entry (host, port, identity, ssh_opts). ssh keeps the first value it sees, so: first
    (what a caller must have), then how swarm knows the worker (batch mode, its host key filed under its name),
    then the worker's ssh_opts, then swarm's defaults they may change (timeouts, keepalives).
    일꾼 항목의 ssh 옵션. ssh 는 처음 본 값을 쓰므로: first (부르는 쪽에 꼭 필요한 것), swarm 이 일꾼을 알아보는 방법
    (배치 모드, 이름으로 적은 호스트 키), 일꾼의 ssh_opts, 그것이 바꿀 수 있는 swarm 의 기본값 (시간 제한, 연결 유지)."""
    o = ["ssh"] + list(first) + ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if w.get("name"):
        o += ["-o", "UserKnownHostsFile=" + _opt_path(KNOWN), "-o", "HostKeyAlias=" + host_alias(w["name"])]
    for x in w.get("ssh_opts", []):
        o += ["-o", x]
    o += ["-o", "ServerAliveInterval=3", "-o", "ServerAliveCountMax=2", "-o", "ConnectTimeout=5",
          "-o", "LogLevel=ERROR"]
    if w.get("port"):
        o += ["-p", str(w["port"])]
    if w.get("identity"):
        o += ["-i", os.path.expanduser(w["identity"]), "-o", "IdentitiesOnly=yes"]
    return o


def ensure_key():
    """swarm's own ssh key, made on first use; returns the public key line. ~/.ssh is never touched.
    swarm 전용 ssh 키. 처음 쓸 때 만들고 공개 키 줄을 돌려준다. ~/.ssh 는 건드리지 않는다."""
    if not os.path.exists(KEY):
        os.makedirs(DATA, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "hivemux-swarm@" + socket.gethostname(),
                        "-f", KEY], check=True, stdin=subprocess.DEVNULL)
    with open(KEY + ".pub") as f:
        return f.read().strip()


def local_ips():
    """This Mac's LAN addresses, the one with the default route first / 이 Mac 의 망 주소, 기본 경로 쪽 먼저"""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packet is sent / 패킷은 나가지 않는다
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    for dev in ("en0", "en1", "en2", "en3"):
        r = subprocess.run(["ipconfig", "getifaddr", dev], capture_output=True, text=True)
        ip = r.stdout.strip()
        if ip and ip not in ips:
            ips.append(ip)
    return [ip for ip in ips if not ip.startswith("127.")]


_rsync_protects = None


def rsync_remote(host, path):
    """host:path for rsync. openrsync and rsync before 3.2.4 hand the path to the worker's shell, so quote it there;
    3.2.4 and later protect it themselves. 그 전 rsync 는 경로를 일꾼 셸에 넘기므로 따옴표로, 3.2.4 부터는 그대로."""
    global _rsync_protects
    if _rsync_protects is None:
        try:
            v = subprocess.run(["rsync", "--version"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            v = ""
        m = re.search(r"rsync\s+version\s+v?(\d+)\.(\d+)\.(\d+)", v)
        _rsync_protects = bool(m) and tuple(int(x) for x in m.groups()) >= (3, 2, 4)
    if _rsync_protects:
        return "%s:%s" % (host, path)
    if path.startswith("~/"):
        # the worker's shell must still expand ~ / 일꾼 셸이 ~ 는 풀어야 한다
        return "%s:~/%s" % (host, shq(path[2:]))
    return "%s:%s" % (host, shq(path))


def ssh_on(w, ctl):
    """ssh through an existing pooled connection, never opening one of its own (ControlMaster=no): a full or
    gone connection fails here instead of quietly opening a new one.
    풀의 연결을 거쳐서만 ssh. 따로 연결을 열지 않는다 (ControlMaster=no): 꽉 차거나 끊긴 연결은 몰래 새 연결을
    여는 대신 여기서 실패한다."""
    # when the connection refuses a session, ssh would quietly dial a new one: ProxyCommand=false makes that
    # dial fail at once instead / 연결이 세션을 거절하면 ssh 는 몰래 새로 연결한다: ProxyCommand=false 로 그 연결을
    # 바로 실패시킨다
    # before the worker's ssh_opts: a ProxyJump there would win over a ProxyCommand after it
    # 일꾼의 ssh_opts 보다 앞에: 거기의 ProxyJump 가 뒤에 오는 ProxyCommand 를 이긴다
    return ssh_base(w, ["-o", "ControlMaster=no", "-o", "ProxyCommand=false"]) + ["-S", ctl]


def rsh(w, ctl):
    """ssh_on as one rsync -e string: rsync splits it at spaces and keeps quoted words whole.
    ssh_on 을 rsync -e 문자열 하나로: rsync 는 공백에서 나누고 따옴표 안은 한 단어로 둔다."""
    return " ".join(shlex.quote(x) for x in ssh_on(w, ctl))


def shq(s):
    """A word quoted for any login shell: '...', with a ! outside the quotes after a backslash (tcsh substitutes
    history even inside single quotes). / 어느 로그인 셸에나 맞게 따옴표로 싼 낱말: '...', ! 는 따옴표 밖에서 백슬래시 뒤에
    (tcsh 는 작은따옴표 안에서도 history 를 바꾼다)."""
    return shlex.quote(s).replace("!", "'\\!'")


def sh_c(script):
    """A script for ssh to run on a worker, whatever that user's login shell is (tcsh and fish do not read sh).
    일꾼 사용자의 로그인 셸이 무엇이든 (tcsh, fish 는 sh 문법이 아니다) ssh 가 돌릴 스크립트."""
    return "sh -c " + shq(script)


def agent_line(agent, args, env=None):
    """The command line that runs the agent on a worker: env, not VAR=..., so any login shell takes it; one line of
    plain words and '...' quotes. / 일꾼에서 에이전트를 돌리는 명령줄. VAR=... 가 아니라 env 로: 어느 셸이든 받는다."""
    return " ".join(["env"] + [shq("%s=%s" % kv) for kv in (env or {}).items()] +
                    ["python3", agent] + [shq(str(a)) for a in args])


# Copies live under a folder whose name ends in .noindex: Spotlight skips it, so a first copy (and its
# node_modules) does not set mds indexing source code. A .metadata_never_index file inside a folder is ignored by
# current macOS; the privacy list needs an administrator. root = "/" keeps the master's paths as they are.
# 사본은 이름이 .noindex 로 끝나는 폴더 아래에 둔다: Spotlight 가 건너뛰어 첫 복사 (와 node_modules) 때 mds 가
# 소스 코드를 색인하지 않는다. 폴더 안의 .metadata_never_index 는 요즘 macOS 가 무시하고, 개인정보 목록은 관리자 권한이 든다.
# root = "/" 이면 마스터와 같은 경로.
COPY_ROOT = "~/hivemux-swarm.noindex"
OLD_COPY_ROOT = "~/hivemux-swarm"


def copy_root(w):
    """The folder copies go under on this worker ("" = the master's own paths).
    이 일꾼에서 사본을 두는 폴더 ("" = 마스터와 같은 경로)."""
    root = w.get("root") or COPY_ROOT
    if root.rstrip("/") == OLD_COPY_ROOT:
        root = COPY_ROOT
    return root.rstrip("/")


def remote_path(w, path):
    """Where a master path lives on the worker: under the worker's copy folder, or the same path.
    마스터 경로가 일꾼에서 있는 곳: 일꾼 사본 폴더 아래, 또는 같은 경로."""
    return copy_root(w) + path


_agent_body = None


def agent_body():
    """The agent as sent to workers: the file with every language's words filled in (share/lang/*.json). Read once:
    a running scheduler keeps sending the agent it started with, even after an upgrade removed the files.
    일꾼에 보내는 에이전트: 파일에 모든 언어의 문구를 채워 넣은 것. 한 번만 읽는다: 업그레이드로 파일이 지워져도
    돌고 있는 배정 담당은 시작할 때의 에이전트를 계속 보낸다."""
    global _agent_body
    if _agent_body is None:
        import swarm_i18n
        with open(AGENT, "rb") as f:
            body = f.read()
        mark = b"LANGS = {}  # filled in by the master when it sends this file"
        _agent_body = body.replace(mark, b"LANGS = " + json.dumps(swarm_i18n.all_tables(),
                                                                  ensure_ascii=True).encode(), 1)
    return _agent_body


_agent_hash = None


def agent_hash():
    global _agent_hash
    if _agent_hash is None:
        _agent_hash = hashlib.sha256(agent_body()).hexdigest()[:16]
    return _agent_hash


def code_version(root=None):
    """A fingerprint of swarm's code in root (this copy by default), or None when there is no scheduler there: a
    scheduler compares it with its own to tell an upgrade, and restarts into the new code when idle.
    root (기본은 이 사본) 에 있는 swarm 코드의 지문. 거기 배정 담당이 없으면 None. 배정 담당은 자신의 것과 비교해
    업그레이드를 알아보고, 한가할 때 새 코드로 다시 뜬다."""
    root = root or ROOT
    lib = os.path.join(root, "lib")
    h = hashlib.sha256()
    try:
        names = sorted(f for f in os.listdir(lib) if f.endswith(".py"))
        for p in [os.path.join(root, "libexec", "hivemux-swarmd"), os.path.join(root, "agent", "hivemux-swarm-agent")] + \
                [os.path.join(lib, f) for f in names] + [os.path.join(root, "share", "commands.toml")]:
            with open(p, "rb") as f:
                h.update(f.read())
    except OSError:
        return None
    return h.hexdigest()[:16]


def agent_remote(w):
    # relative: ssh starts in the worker's home, and a quoted ~ would not expand / 상대 경로: ssh 는 홈에서 시작한다
    return ".cache/hivemux-swarm/agent-%s.py" % agent_hash()


# ------------------------------------------------------------------ Claude permission rules / Claude 권한 규칙
def claude_dir():
    """Claude Code's user folder: $CLAUDE_CONFIG_DIR, else ~/.claude. / Claude Code 의 사용자 폴더."""
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")


def user_settings_path():
    return os.path.join(claude_dir(), "settings.json")


# managed settings an administrator puts there; tests point it elsewhere / 관리자가 두는 설정. 시험은 다른 곳을 가리킨다
MANAGED_DIR = os.environ.get("HIVEMUX_SWARM_TEST_MANAGED_DIR") or (
    "/Library/Application Support/ClaudeCode" if os.uname().sysname == "Darwin" else "/etc/claude-code")


def read_settings(path):
    """A Claude Code settings file: {} when there is none, None when it is there but cannot be read (a BOM is fine).
    Claude Code 설정 파일: 없으면 {}, 있는데 읽을 수 없으면 None (BOM 은 괜찮다)."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            s = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return s if isinstance(s, dict) else None


def proc_argv(pid):
    """(argv, cwd) of a process of ours, its arguments kept apart (sysctl KERN_PROCARGS2, proc_pidinfo), or None.
    우리 프로세스의 (argv, cwd). 인자는 하나하나 따로 (sysctl KERN_PROCARGS2, proc_pidinfo). 못 읽으면 None."""
    import ctypes
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        size = ctypes.c_size_t(0)
        mib = (ctypes.c_int * 3)(1, 49, pid)   # CTL_KERN, KERN_PROCARGS2
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], sys.byteorder)
        i = raw.index(b"\0", 4)             # the executable's path / 실행 파일 경로
        while i < len(raw) and raw[i] == 0:
            i += 1
        argv = [x.decode("utf-8", "surrogateescape") for x in raw[i:].split(b"\0")[:argc]]
        if len(argv) != argc:
            return None
        info = ctypes.create_string_buffer(2352)   # struct proc_vnodepathinfo: cdir, rdir / 현재 폴더, 루트
        n = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo(pid, 9, ctypes.c_uint64(0), info, 2352)
        cwd = info.raw[152:152 + 1024].split(b"\0")[0].decode("utf-8", "surrogateescape") if n == 2352 else ""
        return argv, cwd
    except (OSError, ValueError, AttributeError):
        return None


def _rule_list(v):
    """Rules from a --allowedTools/--disallowedTools value: split at commas and spaces outside (...).
    --disallowedTools 값의 규칙들: (...) 밖의 쉼표와 공백에서 나눈다."""
    out, cur, depth = [], "", 0
    for c in v:
        if c in ", \t\n" and depth == 0:
            if cur:
                out.append(cur)
            cur = ""
            continue
        depth += {"(": 1, ")": -1}.get(c, 0)
        cur += c
    return out + ([cur] if cur else [])


def _claude_flags():
    """--settings (each a dict, or None when it cannot be read), --setting-sources and --disallowedTools of the
    Claude Code above us: ([settings], sources or None, [deny rules]), or None when we cannot tell.
    위에 있는 Claude Code 의 --settings (각각 dict, 못 읽으면 None), --setting-sources, --disallowedTools. 알 수 없으면 None."""
    vals, sources, deny, pid = [], None, [], os.getppid()
    for _i in range(4):
        if pid <= 1:
            break
        try:
            r = subprocess.run(["ps", "-ww", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True,
                               timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        ppid, _s, args = r.stdout.strip().partition(" ")
        if re.search(r"--(settings|setting-sources|disallowedTools|disallowed-tools)\b", args):
            got = proc_argv(pid)
            if got is None:
                return None   # its arguments cannot be told apart / 인자를 나눠 볼 수 없다
            argv, pcwd = got
            i = 1
            while i < len(argv):
                a = argv[i]
                name, eq, val = a.partition("=")
                if name in ("--settings", "--setting-sources", "--disallowedTools", "--disallowed-tools"):
                    vs, i = ([val], i + 1) if eq else (argv[i + 1:i + 2], i + 2)
                    if not eq and name.startswith("--disallowed"):
                        # it takes every word up to the next option / 다음 옵션까지의 모든 낱말을 받는다
                        while i < len(argv) and not argv[i].startswith("-"):
                            vs.append(argv[i])
                            i += 1
                    for v in vs:
                        if name == "--settings":
                            vals.append(_flag_settings(v, pcwd))
                        elif name == "--setting-sources":
                            if sources is None:
                                sources = [x.strip() for x in v.split(",") if x.strip()]
                        else:
                            deny += _rule_list(v)
                    continue
                i += 1
        try:
            pid = int(ppid)
        except ValueError:
            break
    return vals, sources, deny


def _flag_settings(v, cwd=""):
    """The settings a --settings value gives (inline JSON, or a file, relative to cwd), or None.
    --settings 값의 설정 (JSON 그대로, 또는 cwd 에서 본 파일). 못 읽으면 None."""
    if v.lstrip().startswith("{"):
        try:
            s = json.JSONDecoder().raw_decode(v.lstrip())[0]
        except ValueError:
            return None
        return s if isinstance(s, dict) else None
    path = os.path.join(cwd, os.path.expanduser(v)) if cwd or v.startswith(("/", "~")) else ""
    if not path or not os.path.isabs(path):
        return None
    s = read_settings(path)
    return s if os.path.isfile(path) else None


def _local_roots(cwd):
    """Where Claude Code may keep this session's settings.local.json besides the project folder: the git root and the
    main checkout's root (for a worktree). / 프로젝트 폴더 말고 settings.local.json 이 있을 수 있는 곳: git 루트와 본 체크아웃."""
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel", "--git-common-dir"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    lines = r.stdout.splitlines() if r.returncode == 0 else []
    if len(lines) != 2:
        return []
    return [lines[0], os.path.dirname(os.path.realpath(os.path.join(cwd, lines[1])))]


_rules_cache = {}


def claude_rules(cwd):
    """{"allow", "deny", "ask": [rules]} from every settings file Claude Code takes rules from in a session at cwd,
    or None when one of them is there but cannot be read: then we cannot know what it denies.
    Rules found only where Claude Code may not look (a main checkout's local file, sources it was told to skip)
    count for deny and ask, never for allow.
    cwd 에서 Claude Code 가 규칙을 읽는 모든 설정 파일의 규칙. 하나라도 읽을 수 없으면 None (무엇을 막는지 모른다).
    Claude Code 가 보지 않을 수도 있는 곳의 규칙은 거부와 확인에만 센다. 허용에는 쓰지 않는다."""
    key = os.path.realpath(cwd)
    if key in _rules_cache:
        return _rules_cache[key]
    out = None
    flags = _claude_flags()
    if flags is None:
        hook_log("cannot read the arguments of the Claude Code above; this session's commands stay here")
    if flags is not None:
        vals, sources, cli_deny = flags
        ok = lambda src: sources is None or src in sources  # noqa: E731
        files = [(user_settings_path(), ok("user")), (os.path.join(MANAGED_DIR, "managed-settings.json"), True)]
        drop = os.path.join(MANAGED_DIR, "managed-settings.d")
        try:
            files += [(os.path.join(drop, f), True) for f in sorted(os.listdir(drop)) if f.endswith(".json")]
        except FileNotFoundError:
            pass
        except OSError:
            files = None
        d = claude_project_dir(cwd)
        if files is not None and d:
            files += [(os.path.join(d, ".claude", "settings.json"), ok("project")),
                      (os.path.join(d, ".claude", "settings.local.json"), ok("local"))]
        if files is not None:
            files += [(os.path.join(r, ".claude", "settings.local.json"), False) for r in _local_roots(cwd)]
        sets, seen = [], set()
        for p, allow in files or []:
            rp = os.path.realpath(p)
            if rp not in seen:
                seen.add(rp)
                sets.append((read_settings(p), allow))
        sets += [(v, True) for v in vals]
        if files is None:
            hook_log("cannot read %s; this session's commands stay here" % os.path.join(MANAGED_DIR,
                                                                                    "managed-settings.d"))
        for s, _a in sets:
            if s is None:
                hook_log("a settings file of this session cannot be read; its commands stay here")
                break
        if files is not None and all(s is not None for s, _a in sets):
            out = {"allow": [], "deny": list(cli_deny), "ask": []}
            for s, allow in sets:
                perms = s.get("permissions") or {}
                if not isinstance(perms, dict):
                    out = None
                    break
                for kind in ("allow", "deny", "ask") if allow else ("deny", "ask"):
                    rules = perms.get(kind) or []
                    if not isinstance(rules, list):
                        out = None
                        break
                    out[kind] += [r for r in rules if isinstance(r, str)]
                if out is None:
                    break
    _rules_cache[key] = out
    return out


def _claude_pid():
    """The pid of the Claude Code above the hook (the first ancestor named claude), else the hook's parent.
    훅 위의 Claude Code 의 pid (claude 라는 이름의 첫 조상), 없으면 훅의 부모."""
    pid = os.getppid()
    for _i in range(4):
        if pid <= 1:
            break
        try:
            r = subprocess.run(["ps", "-ww", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True,
                               timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            break
        ppid, _s, args = r.stdout.strip().partition(" ")
        if re.search(r"(^|/|\s)claude(\s|$)", args.strip()):
            return pid
        try:
            pid = int(ppid)
        except ValueError:
            break
    return os.getppid()


def hook_log(text):
    """A line in the scheduler's log (English) when the hook leaves a session's commands alone, so doctor and the
    log say why; once per Claude Code (a marker per pid and line in the data folder), not on every command.
    훅이 세션의 명령을 내버려 둘 때 배정 담당의 로그에 한 줄 (영어): 왜인지 남긴다. Claude Code 마다 한 번 (데이터
    폴더에 pid 와 줄마다 표시), 명령마다가 아니다."""
    said = os.path.join(DATA, "hook-said")
    mark = os.path.join(said, "%d-%s" % (_claude_pid(), hashlib.sha1(text.encode()).hexdigest()[:8]))
    try:
        os.makedirs(said, exist_ok=True)
        if os.path.exists(mark) and time.time() - os.path.getmtime(mark) < 86400:
            return
        for f in os.listdir(said):   # a pid used again after a day logs again / 하루 뒤 다시 쓰인 pid 는 다시 남긴다
            try:
                if time.time() - os.path.getmtime(os.path.join(said, f)) >= 86400:
                    os.unlink(os.path.join(said, f))
            except OSError:
                pass
        open(mark, "w").close()
    except OSError:
        pass
    try:
        with open(LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "hook: " + text + "\n")
    except OSError:
        pass


def claude_project_dir(cwd):
    """The folder Claude Code takes project rules from: $CLAUDE_PROJECT_DIR (set for hooks), else the git root of cwd.
    Claude Code 가 프로젝트 규칙을 읽는 폴더: $CLAUDE_PROJECT_DIR (훅에 주어짐), 없으면 cwd 의 git 루트."""
    d = os.environ.get("CLAUDE_PROJECT_DIR")
    if d:
        return os.path.realpath(d)
    d = os.path.realpath(cwd)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def bash_rule_matches(rule, cmd):
    """Claude Code's Bash(...) rule forms: Bash, Bash(*), Bash(npm test), Bash(npm test:*), Bash(npm test *).
    Claude Code 의 Bash(...) 규칙 형식."""
    if rule in ("Bash", "Bash(*)"):
        return True
    m = re.match(r"^Bash\((.*)\)$", rule)
    if not m:
        return False
    pat = m.group(1).strip()
    if pat.endswith(":*"):
        pre = pat[:-2]
        return cmd == pre or cmd.startswith(pre + " ")
    if "*" in pat:
        rx = "^" + ".*".join(re.escape(x) for x in pat.split("*")) + "$"
        return re.match(rx, cmd, re.S) is not None
    return cmd == pat


SAFE_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-./=:,@%+~^*?[] \t")


def plain_pieces(cmd):
    """The commands of a line when it is plainly simple, each with the separator after it ("" for the last), as
    [(text, separator)] that join back into the stripped line exactly; else None. Simple means: words of safe
    characters, '...' quotes, "..." quotes without ` or a backslash, $? (the last exit status), the separators && ||
    ; |, and redirects (> >> < 2>&1 &> N>&-). Anything else (any other $, `, ( ), { }, a backslash, !, #, a lone &,
    a new line, ...) may hide commands: None.
    A list, not a guess: what is not known to be safe is not simple.
    줄이 분명히 단순하면 그 명령들을 뒤의 구분자와 함께 ([(글, 구분자)], 이으면 줄과 똑같다), 아니면 None. 안전하다고
    아는 것만 단순하다 (목록 방식, 추측 아님). $? (마지막 종료 코드) 는 단순하다."""
    s = cmd.strip()
    pieces, start, i, n = [], 0, 0, len(s)

    def cut(end, sep):
        if not s[start:end].strip():
            return False
        pieces.append((s[start:end], sep))
        return True

    while i < n:
        c = s[i]
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                return None
            i = j + 1
            continue
        if c == "$" and s[i + 1:i + 2] == "?":
            i += 2
            continue
        if c == '"':
            j = i + 1
            while j < n and s[j] != '"':
                if s[j] == "$" and s[j + 1:j + 2] == "?":
                    j += 2
                    continue
                if s[j] in "$`\\\n\r":
                    return None
                j += 1
            if j >= n:
                return None
            i = j + 1
            continue
        if c in "&|;":
            if c == "&" and s[i + 1:i + 2] == ">":          # &> &>> file
                i += 3 if s[i + 2:i + 3] == ">" else 2
                continue
            if c == "&" and s[i + 1:i + 2] != "&":
                return None                                  # a lone & / 홀로 쓴 &
            if c == "|" and s[i + 1:i + 2] == "&":
                return None
            w = 2 if s[i + 1:i + 2] == c and c != ";" else 1
            if not cut(i, s[i:i + w]):
                return None
            i += w
            start = i
            continue
        if c in "<>":
            i += 1
            if s[i:i + 1] == c:
                i += 1
            if s[i:i + 1] == "&":                            # 2>&1, >&2, 3>&-
                j = i + 1
                while j < n and s[j].isdigit():
                    j += 1
                if j == i + 1 and s[j:j + 1] == "-":
                    j += 1
                if j == i + 1:
                    return None
                i = j
            elif s[i:i + 1] in ("(", "|"):
                return None                                  # <( ) >( ) >| / 프로세스 치환
            continue
        if c not in SAFE_CHARS:
            return None
        i += 1
    if not cut(n, ""):
        return None
    return pieces


def plain_parts(cmd):
    """The commands of a line when it is plainly simple (plain_pieces), else None.
    줄이 분명히 단순하면 그 명령들 (plain_pieces), 아니면 None."""
    pieces = plain_pieces(cmd)
    return None if pieces is None else [p.strip() for p, _sep in pieces]


def hides_commands(cmd):
    return plain_parts(cmd) is None


def _bare(part):
    """A command without what runs it (sudo, nice, env A=1, ...): for deny rules, as Claude Code would see it.
    실행을 거드는 말 (sudo, nice, env A=1 ...) 을 뗀 명령: 거부 규칙용."""
    w = _words(part)
    while w and w[0] in WRAPPERS:
        takes = WRAPPERS[w[0]]
        w = w[1:]
        while w and w[0].startswith("-") and w[0] != "--":
            w = w[2:] if w[0] in takes and len(w) > 1 else w[1:]
        if w[:1] == ["--"]:
            w = w[1:]
        while w and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w[0]):
            w = w[1:]
    return " ".join(w)


# shells and wrappers that run another command given to them; a deny rule cannot see through these
# (tools like npx or node run their own programs, which a deny rule would not catch in Claude Code either)
# 받은 다른 명령을 돌리는 셸과 감싸는 말. 거부 규칙이 그 안을 볼 수 없다
EXECUTORS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "eval", "exec", "xargs", "timeout", "gtimeout", "stdbuf",
             "ionice", "nice", "nohup", "sudo", "doas", "env", "command", "builtin", "time", "watch", "su", "chroot",
             "caffeinate", "source", ".", "trap", "parallel"}


def allowed_by_rules(cmd, cwd):
    """True when the line is plainly simple, every command of it is allowed by an allow rule, and none hits a deny
    or ask rule. 줄이 분명히 단순하고, 모든 명령이 허용 규칙에 맞고, 거부·확인 규칙에 걸리지 않으면 True."""
    rules = claude_rules(cwd)
    parts = plain_parts(cmd)
    if not parts or rules is None:
        return False
    allow, stop = rules["allow"], rules["deny"] + rules["ask"]
    for p in parts:
        if any(bash_rule_matches(r, p) or bash_rule_matches(r, _bare(p)) for r in stop):
            return False
        if not any(bash_rule_matches(r, p) for r in allow):
            return False
    return True


def denied_by_rules(cmd, cwd):
    """True when a deny or ask rule (settings, or --disallowedTools) hits a command of the line, or, with such rules
    set, when the line is not plainly simple (we cannot check it, so we leave it to Claude Code), or when a settings
    file cannot be read. 거부·확인 규칙 (설정, 또는 --disallowedTools) 에 걸리면 True. 그런 규칙이 있는데 줄이 단순하지
    않거나, 설정 파일을 읽을 수 없어도 True (따질 수 없으니 Claude Code 에 맡긴다)."""
    rules = claude_rules(cwd)
    if rules is None:
        return True
    # ask rules too: the rewritten line would no longer match them, and the user would not be asked
    # 확인 규칙도: 바꾼 줄은 그 규칙에 맞지 않아 사용자에게 묻지 않게 된다
    # only Bash rules matter: a deny of Workflow or Edit says nothing about a command line
    stop = [r for r in rules["deny"] + rules["ask"] if r == "Bash" or r.startswith("Bash(")]
    if not stop:
        return False
    parts = plain_parts(cmd)
    if parts is None:
        return True
    for p in parts:
        w = _words(p)
        if w and os.path.basename(w[0]) in EXECUTORS:
            return True   # it runs another command we cannot see whole / 다른 명령을 돌린다: 전부 볼 수 없다
    return any(bash_rule_matches(r, p) or bash_rule_matches(r, _bare(p)) for p in parts for r in stop)


def docker_line(cmd):
    """True when a command of the line is docker or docker-compose. / 줄의 명령에 docker 나 docker-compose 가 있으면 True"""
    return any((_words(p) or [""])[0] in ("docker", "docker-compose") for p in _simple_parts(cmd))


def docker_home(root):
    """The worker whose engine has the project's containers, or None (none, or the master's own engine).
    프로젝트의 컨테이너가 있는 엔진의 일꾼. 없거나 마스터 자신의 엔진이면 None."""
    ent = (read_json(DOCKER_HOMES, {}) or {}).get(root) if root else None
    if isinstance(ent, list) and len(ent) == 2 and ent[0] != MASTER_NAME and time.time() - ent[1] < DOCKER_HOME_S:
        return ent[0]
    return None


# ------------------------------------------------------------------ build homes / 빌드가 사는 곳
# A build's outputs stay where it ran (target/, dist/, .build/ ... are never sent either way). The computer of a
# project's last build that ended well is its build home: commands that use the outputs go there, and fail with
# "build again" when it cannot take them; a build on the master makes the master the home again. Nothing is ever
# rebuilt by itself. / 빌드 산출물은 빌드가 돈 곳에 남는다. 프로젝트에서 마지막으로 잘 끝난 빌드가 돈 컴퓨터가 빌드
# 집이다: 산출물을 쓰는 명령은 그리로 가고, 거기서 받을 수 없으면 "다시 빌드하라" 며 실패한다. 마스터에서 빌드하면
# 다시 마스터가 집이다. 스스로 다시 빌드하는 일은 없다.
def build_home(root):
    """{"node", "t", "cmd", "cwd", "derived", "os", "arch", "gone", "fetched"} of the project's last build, or None.
    프로젝트의 마지막 빌드 정보, 없으면 None."""
    ent = (read_json(BUILD_HOMES, {}) or {}).get(root) if root else None
    return ent if isinstance(ent, dict) and ent.get("node") else None


def set_build_home(root, node=None, **fields):
    """Write the project's build home: a new one with node, or fields changed in the one there (gone=True ...).
    "fetched" (what `open` brought from a worker) carries over to a worker's build; a build on the master may have
    made those paths itself. Under a lock: the scheduler and the hook both write.
    빌드 집을 쓴다. "fetched" (`open` 이 일꾼에서 가져온 것) 는 일꾼의 빌드로 이어진다. 마스터의 빌드는 그 경로를 직접
    만들었을 수 있다. 배정 담당과 훅이 함께 쓰므로 잠그고."""
    os.makedirs(LOCKS, exist_ok=True)
    with open(os.path.join(LOCKS, "build-homes.lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        homes = read_json(BUILD_HOMES, {}) or {}
        if node:
            old = homes.get(root) if isinstance(homes.get(root), dict) else {}
            if node != MASTER_NAME and old.get("fetched"):
                fields.setdefault("fetched", old["fetched"])
            homes[root] = dict(fields, node=node, t=time.time())
        elif root in homes:
            homes[root].update(fields)
        else:
            return
        write_json(BUILD_HOMES, homes)


def mark_builds_gone(node, root=None):
    """The copies on node (or its copy of root) are gone, and the outputs of builds there with them.
    node 의 사본 (또는 root 의 사본) 이 사라졌다. 거기서 한 빌드의 산출물도 함께."""
    for r, ent in list((read_json(BUILD_HOMES, {}) or {}).items()):
        if isinstance(ent, dict) and ent.get("node") == node and not ent.get("gone") and root in (None, r):
            set_build_home(r, gone=True)


def is_build(cmd, project_settings=None):
    """True when a command of the line is a build that leaves outputs (commands.toml's outputs).
    줄의 명령에 산출물을 남기는 빌드 (commands.toml 의 outputs) 가 있으면 True."""
    outputs = commands_conf().get("outputs", [])
    for part in _simple_parts(cmd):
        w = _words(part)
        if w and any(matches(p, part) for p in outputs) and not _no_output(w, project_settings or {}):
            return True
    return False


def output_dirs():
    return list(commands_conf().get("output_dirs", []))


def _tracked_under(root, rels):
    """Of these paths of root, the ones git tracks files in (a folder) or tracks (a file). Outside git: none.
    이 경로들 가운데 git 이 추적하는 것 (폴더면 안에 추적하는 파일이 있는 것). git 이 아니면 없다."""
    if not rels:
        return set()
    files = _git_files(root, "--cached", "--", *sorted(rels))
    return {r for r in rels for f in files or [] if f == r or f.startswith(r + "/")}


def results_paths(root, settings):
    """The project's [results] paths that git tracks nothing in: those are cleared before a job, not sent, and come
    back whole after it. A tracked one (committed snapshots) is synced and comes back as any changed file.
    git 이 아무것도 추적하지 않는 [results] 경로: 작업 전에 지우고, 보내지 않고, 뒤에 통째로 가져온다. 추적하는 것
    (커밋한 스냅숏) 은 다른 파일처럼 맞추고, 바뀐 파일로 돌아온다."""
    res = [str(x).strip("/") for x in ((settings or {}).get("results", {}) or {}).get("paths", []) if str(x).strip("/")]
    tracked = _tracked_under(root, res) if root else set()
    return [x for x in res if x not in tracked]


def in_outputs(rels, root, home=None):
    """Of these paths (relative to root), the ones inside a build output folder: a top folder named in commands.toml's
    output_dirs that git tracks nothing in (a tracked build/ holds sources), or Xcode's derived path of the build.
    이 경로들 (root 기준) 가운데 빌드 산출물 폴더 안의 것: commands.toml 의 output_dirs 에 있고 git 이 아무것도 추적하지
    않는 맨 위 폴더 (추적하는 build/ 는 소스다), 또는 빌드의 Xcode 산출물 경로."""
    derived = (home or {}).get("derived") or DERIVED
    outs = {r.split("/")[0] for r in rels if "/" in r and r.split("/")[0] in set(output_dirs())}
    outs -= _tracked_under(root, outs)
    return [r for r in rels if r.startswith(derived + "/") or ("/" in r and r.split("/")[0] in outs)]


def kept_here(cmd, project_settings=None):
    """True when a command of the line matches the project's [commands] remove: it stays on this Mac, whatever it
    is. 줄의 명령이 프로젝트의 [commands] remove 에 맞으면 True: 무엇이든 이 Mac 에 남는다."""
    remove = ((project_settings or {}).get("commands", {}) or {}).get("remove", [])
    return any(matches(r, part) for part in _simple_parts(cmd) for r in remove)


def _project_paths(cmd, cwd, root):
    """(word, path relative to root) for the words of the line that are paths inside the project.
    줄의 단어 가운데 프로젝트 안 경로인 것 (단어, root 기준 상대 경로)."""
    out = []
    for part in _simple_parts(cmd):
        for x in _words(part):
            if x.startswith(("-", "~", "$")) or "://" in x or "/" not in x:
                continue
            full = os.path.normpath(os.path.join(os.path.realpath(cwd), x))
            if full.startswith(root.rstrip("/") + "/"):
                out.append((x, full[len(root.rstrip("/")) + 1:]))
    return out


def uses_outputs(cmd, project_settings, root, cwd, home=None):
    """True when the line uses a build's outputs: commands.toml's uses ([commands] uses adds), or a path inside one
    of the project's output folders (out/app, dist/index.js; see in_outputs). Never a line [commands] remove keeps
    here. 줄이 빌드 산출물을 쓰면 True: commands.toml 의 uses, 또는 프로젝트의 산출물 폴더 안 경로. [commands] remove
    가 여기 두는 줄은 아니다."""
    if kept_here(cmd, project_settings):
        return False
    ps = (project_settings or {}).get("commands", {}) or {}
    pats = commands_conf().get("uses", []) + list(ps.get("uses", []))
    if any(matches(p, part) for part in _simple_parts(cmd) for p in pats):
        return True
    results = results_paths(root, project_settings)
    rels = [rel for _w, rel in _project_paths(cmd, cwd, root)
            if not any(rel == x or rel.startswith(x + "/") for x in results)]
    return bool(in_outputs(rels, root, home))


def opens_output(cmd, cwd, root, home):
    """For a line that is one `open` of build outputs (paths in the project's output folders or Xcode's derived
    path): those paths relative to root, an .app as its bundle. Else None (also when one of them is outside the
    project). 빌드 산출물을 여는 `open` 한 줄이면 그 경로들 (root 기준, .app 은 묶음째). 아니면 None (하나라도
    프로젝트 밖이면 None)."""
    parts = _simple_parts(cmd)
    w = _words(parts[0]) if len(parts) == 1 else []
    if not w or w[0] != "open" or not root:
        return None
    args, i = [], 1
    while i < len(w):
        x = w[i]
        if x == "--args":
            break
        if x in ("-a", "-b", "--env", "--stdin", "--stdout", "--stderr", "-u"):
            i += 2
            continue
        if not x.startswith("-"):
            args.append(x)
        i += 1
    if not args:
        return None
    rels = []
    for x in args:
        if x.startswith(("~", "$")) or "://" in x:
            return None
        full = os.path.normpath(os.path.join(os.path.realpath(cwd), x))
        if not full.startswith(root.rstrip("/") + "/"):
            return None
        rels.append(full[len(root.rstrip("/")) + 1:])
    if len(in_outputs(rels, root, home)) != len(rels):
        return None
    arts = []
    for rel in rels:
        m = re.match(r"^(.*?\.app)(/|$)", rel)
        arts.append(m.group(1) if m else rel)
    return arts


def fetchable(rel):
    """An output `open` may bring from a worker: an .app bundle or a binary (a name without an extension). A page
    or a document needs the files around it. / `open` 이 일꾼에서 가져와도 되는 산출물: .app 묶음이나 실행 파일
    (확장자 없는 이름). 페이지나 문서는 주변 파일이 필요하다."""
    base = os.path.basename(rel)
    return base.endswith(".app") or "." not in base


def xcode_derived(cmd, cwd, root):
    """(line, folder) with -derivedDataPath pointing into the project (swarm's folder) for an xcodebuild that names
    none and does not sign, so its outputs stay in the copy where open can find them; else (line, None). Only the
    commands that are xcodebuild get it, not the word in another command's arguments.
    -derivedDataPath 가 없고 서명하지 않는 xcodebuild 에 프로젝트 안 (swarm 의 폴더) 을 가리키게 한 줄. 아니면 그대로.
    xcodebuild 인 명령에만 넣는다. 다른 명령의 인자 속 단어에는 넣지 않는다."""
    if not root or "-derivedDataPath" in cmd:
        return cmd, None
    pieces = re.split(r"(\s*(?:&&|\|\||;|\|)\s*)", cmd)
    rel = os.path.relpath(os.path.join(root, DERIVED), os.path.realpath(cwd))
    found = False
    for k in range(0, len(pieces), 2):
        part = pieces[k]
        w = _words(part)
        if not w or w[0] != "xcodebuild":
            continue
        try:
            raw = shlex.split(part)
        except ValueError:
            return cmd, None
        if signs(raw) or _no_output(w, {}):
            return cmd, None
        put = lambda m: m.group(1) + "xcodebuild -derivedDataPath " + shlex.quote(rel)  # noqa: E731
        pieces[k], hit = re.subn(r"^(\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)xcodebuild(?=\s|$)", put, part, count=1)
        # not placed (a quoted prefix with spaces): the outputs stay where Xcode puts them, nothing claimed
        # 넣지 못했다 (공백 든 따옴표 접두어): 산출물은 Xcode 가 두는 곳에. 아무것도 주장하지 않는다
        found = found or bool(hit)
    if not found:
        return cmd, None
    return "".join(pieces), DERIVED


# folders a job fills with what is not source: dependencies, caches, tools' own folders (never searched for new
# files after a job) / 작업이 소스 아닌 것으로 채우는 폴더: 의존성, 캐시, 도구의 폴더 (작업 뒤 새 파일을 찾지 않는다)
WALK_SKIP = {".build", ".swiftpm", ".hivemux", "Pods", ".dart_tool", ".tox", ".nox", ".angular", ".parcel-cache",
             ".expo", ".ruff_cache", ".eggs", "elm-stuff", ".stack-work", "zig-cache", ".zig-cache", "zig-out",
             "_opam", "bower_components", ".svelte-kit", ".output", ".vercel", ".netlify", ".terraform"}


def walk_skip():
    """Folder names a worker does not look in for new files after a job (unless they hold synced files): what each
    computer makes for itself, dependencies, caches and build outputs. / 작업 뒤 일꾼이 새 파일을 찾지 않는 폴더 이름."""
    return sorted(set(NEVER_SEND) | DEPS_SKIP | WALK_SKIP | set(output_dirs()))


def kind_of(cmd, project_settings=None):
    """short (test, build: placed per run) | long (dev server: placed once, ports relayed) | docker
    short (테스트·빌드: 실행마다 배정) | long (개발 서버: 한 번 배정, 포트 중계) | docker"""
    c = read_toml(DEFAULT_COMMANDS).get("commands", {})
    ps = (project_settings or {}).get("commands", {})
    parts = _simple_parts(cmd)
    for part in parts:
        if any(matches(p, part) for p in c.get("docker", []) + ps.get("docker", [])):
            return "docker"
    if docker_line(cmd):
        return "docker"   # logs, ps, down...: the same engine as the rest of the project's / 프로젝트의 다른 것과 같은 엔진
    for part in parts:
        # a build that starts like a dev server (vite build) ends: it is not long / 개발 서버처럼 시작하는 빌드는 끝난다
        if any(matches(p, part) for p in c.get("long", []) + ps.get("long", [])) and \
                not any(matches(p, part) for p in c.get("outputs", [])):
            return "long"
    if re.search(r"(^|\s)&\s*$", cmd.strip()) or cmd.strip().startswith("nohup "):
        return "long"
    return "short"


# flags and variables that make a test or a lint write files of the project (snapshots, golden files, fixes)
# 테스트나 린트가 프로젝트 파일을 쓰게 하는 옵션과 변수 (스냅숏, 골든 파일, 고치기)
WRITE_FLAGS = {"-u", "--fix", "--write", "--snapshot-update", "--accept", "-update", "--bless", "--overwrite"}
WRITE_ENV = re.compile(r"^(?:[A-Z0-9_]*UPDATE[A-Z0-9_]*|TRYBUILD)=(?!(?:0|no|false|never)?$)", re.I)
# make targets that are not a build: a make is one unless all its targets are these (make clean all, make server are)
# 빌드가 아닌 make 대상: 대상이 모두 이것이 아니면 make 는 빌드다 (make clean all, make server 는 빌드다)
MAKE_NOT_BUILD = {"clean", "distclean", "mostlyclean", "realclean", "maintainer-clean", "help", "install",
                  "uninstall", "test", "tests", "check", "installcheck", "lint", "vet", "fmt", "format", "deploy",
                  "publish", "tags", "TAGS", "doc", "docs", "info"}
MAKE_NO_RUN = {"-n", "--dry-run", "--just-print", "--recon", "-q", "--question", "-p", "--print-data-base", "-v",
               "--version", "-h", "--help"}
MAKE_VALUE = {"-C", "-f", "-I", "-o", "-W", "--directory", "--file", "--include-dir"}
QUIET_PATHS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")
# paths the same on every Mac / 어느 Mac 에서나 같은 경로
SAME_PATHS = ("/dev/", "/usr/", "/bin/", "/sbin/", "/System/")


def _no_output(w, project_settings):
    """True when a build (by commands.toml's outputs) leaves nothing anyone would use; for make, a dry run or only
    MAKE_NOT_BUILD targets. 빌드가 (commands.toml 의 outputs) 쓸 것을 남기지 않으면 True. make 는 시늉만 하거나 대상이
    모두 MAKE_NOT_BUILD 일 때."""
    if w[0] == "xcodebuild":
        return xcode_local(w)
    if w[0] == "make":
        targets, i = [], 1
        while i < len(w):
            if w[i] in MAKE_VALUE:
                i += 2
                continue
            if w[i] in MAKE_NO_RUN:
                return True
            if not w[i].startswith("-") and "=" not in w[i] and not w[i].isdigit():
                targets.append(w[i])
            i += 1
        return bool(targets) and all(t in MAKE_NOT_BUILD or t.startswith("print-") for t in targets)
    if "tsc" in w[:2]:
        return "--noEmit" in w
    if w[:2] == ["go", "build"]:
        # several packages, or -o /dev/null: go keeps nothing / 패키지 여럿이나 -o /dev/null: 아무것도 남기지 않는다
        return any(x.endswith("/...") for x in w) or "/dev/null" in w
    return False


def _unquoted(s):
    return re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", "''", s)   # what quotes hold is not syntax / 따옴표 안은 문법이 아니다


def runs_in_background(cmd):
    """The line leaves something running in the background (& or nohup). / 줄이 뒤에서 도는 것을 남긴다 (& 나 nohup)"""
    bare = _unquoted(cmd.strip())
    first = [(_words(p) or [""])[0].lstrip("({") for p in _simple_parts(bare)]
    return bool(re.search(r"(?<![&>|<])&(?![&>])", bare)) or "nohup" in first


# Xcode builds that sign for a device or make an archive: the keys and profiles are in this Mac's keychain
# 기기용으로 서명하거나 아카이브를 만드는 Xcode 빌드: 키와 프로필은 이 Mac 의 키체인에 있다
SIGN_WORDS = {"archive", "-exportArchive", "-allowProvisioningUpdates", "-allowProvisioningDeviceRegistration"}
SIGN_SETTINGS = ("CODE_SIGN_IDENTITY=", "DEVELOPMENT_TEAM=", "PROVISIONING_PROFILE", "CODE_SIGN_STYLE=")


def signs(raw):
    """True when an xcodebuild / swift line signs for a device or archives. / 기기용 서명이나 아카이브면 True"""
    for i, x in enumerate(raw):
        nxt = raw[i + 1] if i + 1 < len(raw) else ""
        if x in SIGN_WORDS or x.startswith(SIGN_SETTINGS):
            return True
        if x == "-sdk" and re.match(r"^(iphoneos|appletvos|watchos|xros)", nxt):
            return True
        if x == "-destination" and re.search(r"platform=(iOS|tvOS|watchOS|visionOS)(?! Simulator)", nxt):
            return True
    return False


# xcodebuild options that report on or change this Mac's Xcode, not build: they stay here, and are not builds
# 빌드가 아니라 이 Mac 의 Xcode 를 알려 주거나 바꾸는 xcodebuild 옵션: 여기 남고, 빌드가 아니다
XCODE_LOCAL = {"-list", "-version", "-license", "-checkFirstLaunchStatus", "-runFirstLaunch", "-usage", "-help",
               "-resolvePackageDependencies", "-exportLocalizations", "-importLocalizations", "-find-executable",
               "-find-library", "-find"}


def xcode_local(w):
    return any(x in XCODE_LOCAL or x.startswith(("-show", "-download", "-find")) for x in w[1:])


def xcode_unsigned(raw):
    """True when an xcodebuild line cannot sign with this Mac's keys: signing turned off, or every destination a
    simulator. Signing set in the project file does not show on the command line, so nothing else is sure.
    xcodebuild 줄이 이 Mac 의 키로 서명할 수 없으면 True: 서명을 껐거나, 대상이 모두 시뮬레이터. 프로젝트 파일에 둔
    서명은 명령줄에 보이지 않으니 다른 것은 확실하지 않다."""
    sdks = [raw[i + 1] for i, x in enumerate(raw[:-1]) if x == "-sdk"]
    dests = [raw[i + 1] for i, x in enumerate(raw[:-1]) if x == "-destination"]
    if any(re.match(r"^CODE_SIGNING_ALLOWED=(NO|no|0|false)$", x) for x in raw):
        return True
    sim = lambda d: re.search(  # noqa: E731
        r"(^|,)\s*(generic/)?platform=(iOS|tvOS|watchOS|visionOS|xrOS) Simulator\s*(,|$)", d)
    if sdks and all(re.match(r"^(iphone|appletv|watch|xr)simulator", x) for x in sdks):
        return all(sim(d) for d in dests)
    return bool(dests) and all(sim(d) for d in dests)


def git_project(root):
    """The project is (in) a git work tree: what a job on a worker changes can come back by the file list.
    프로젝트가 git 작업 트리 (안) 이다: 일꾼의 작업이 바꾼 것을 파일 목록으로 가져올 수 있다."""
    return bool(root) and git_root(root) is not None


def stays_here(cmd, project_settings=None, cwd=None, root=None, kind="short", hook=False):
    """Why a line has to run on this Mac, or None: on a worker it would not do the same. It runs in the background;
    it writes files that would not come back (a redirect into a file, tee, an update or fix flag outside a git
    project); it signs for a device; it opens a window; or it names paths of this Mac or outside the project. Through
    the hook a line that changes folder stays too: Claude Code follows the folder of what it runs.
    줄이 이 Mac 에서 돌아야 하는 이유, 아니면 None: 일꾼에서는 같게 돌지 않는다. 뒤에서 돌거나, 돌아오지 않을 파일을
    쓰거나 (파일로 보내는 출력, tee, git 프로젝트가 아닐 때 고치기·갱신 옵션), 기기용으로 서명하거나, 창을 열거나,
    이 Mac 이나 프로젝트 밖의 경로를 가리키는 줄. 훅을 거치면 폴더를 바꾸는 줄도 남는다."""
    s = cmd.strip()
    bare = _unquoted(s)
    parts = _simple_parts(bare)
    first = [(_words(p) or [""])[0].lstrip("({") for p in parts]
    if runs_in_background(s):
        return _("it runs in the background")
    if hook and any(w in ("cd", "pushd", "popd") for w in first):
        return _("it changes folder")
    if kind == "docker":
        return None   # the docker command runs here; its engine is the worker's / docker 명령은 여기서 돈다
    for m in re.finditer(r"(?:&>>?|\d*>>?)(?!&)\|?\s*([^\s;&|<>()]*)", bare):
        if m.group(1) and m.group(1) not in QUIET_PATHS:
            return _("it writes files that would stay on the worker")
    if re.search(r"\$\{?(HOME|TMPDIR)\b", s):
        return _("it names a path on this Mac")
    # in a git project the files a job changes come back (bring_back): fix and update flags may go out
    # git 프로젝트에서는 작업이 바꾼 파일이 돌아온다: 고치기·갱신 옵션도 나가도 된다
    for part in _simple_parts(s):
        try:
            raw = shlex.split(part)
        except ValueError:
            raw = part.split()
        w = _words(part)
        if not w:
            # only variables set (S=/private/tmp/x; ...): what they name is used by the rest of the line
            # 변수만 정한다 (S=/private/tmp/x; ...): 그 값은 줄의 나머지가 쓴다
            for x in raw:
                c = x.partition("=")[2]
                if c.startswith("~") or (c.startswith("/") and not c.startswith(SAME_PATHS) and not no_such_top(c)):
                    return _("it names a path on this Mac")
            continue
        if w[0] in THIS_MAC:
            return _("it works on this Mac's own sessions or processes (%s)", w[0])
        if w[0] == "tee":
            return _("it writes files that would stay on the worker")
        if w[0] == "open":
            return _("it opens a window on this Mac's screen")
        why = copy_cannot(raw, w, root)
        if why:
            return why
        for x in raw:
            for c in (x, x.partition("=")[2]):
                if c.startswith("~") or (c.startswith("/") and not c.startswith(SAME_PATHS) and not no_such_top(c)):
                    return _("it names a path on this Mac")
                if cwd and root and re.search(r"(^|/)\.\.(/|$)", c):
                    full = os.path.normpath(os.path.join(os.path.realpath(cwd), c))
                    if full != root and not full.startswith(root.rstrip("/") + "/"):
                        return _("it names files outside the project")
    return None


def copy_cannot(raw, w, root):
    """Why one command cannot run in a copy on a worker, or None: it signs with this Mac's keys or changes its Xcode, it
    needs the git history, or it updates files outside a git project (they would not come back).
    명령 하나가 일꾼의 사본에서 돌 수 없는 이유, 아니면 None: 이 Mac 의 키로 서명하거나 Xcode 를 바꾸거나, git 기록이
    필요하거나, git 프로젝트가 아닌데 파일을 고친다 (돌아오지 않는다)."""
    if w[0] in ("xcodebuild", "swift", "xcrun") and signs(raw):
        return _("it signs for a device or makes an archive (keys and profiles are on this Mac)")
    if w[0] == "xcodebuild":
        if xcode_local(w):
            return _("it asks about or changes this Mac's Xcode")
        if not xcode_unsigned(raw):
            return _("Xcode may sign it with this Mac's keys (only simulator builds and CODE_SIGNING_ALLOWED=NO "
                     "go out)")
    if (w[:2] == ["cargo", "fix"] or (w[:2] == ["cargo", "clippy"] and "--fix" in w)) and \
            "--allow-no-vcs" not in w:
        return _("it needs the project's git history, which a copy does not have")
    if any(x.startswith(("--onlyChanged", "--changedSince", "--lastCommit", "--changed")) for x in w[1:]) or \
            ("-o" in w[1:] and w[0] in ("jest", "vitest") or w[:2] in (["npx", "jest"], ["npx", "vitest"])
             and "-o" in w):
        return _("it needs the project's git history, which a copy does not have")
    if any(WRITE_ENV.match(x) for x in raw[:len(raw) - len(w)]) or any(
            (x.split("=")[0] in WRITE_FLAGS and not (x == "-u" and w[0].startswith("python"))) or
            x.startswith(("--update", "--inline-snapshot=")) for x in w[1:]):
        if not git_project(root):
            return _("it writes files that would stay on the worker")
    return None


# commands about this Mac itself: its terminal sessions, windows, processes, clipboard and settings
# 이 Mac 자신에 대한 명령: 터미널 세션, 창, 프로세스, 클립보드, 설정
THIS_MAC = {"tmux", "screen", "osascript", "pbcopy", "pbpaste", "launchctl", "pkill", "kill", "killall", "lsof",
            "say", "defaults", "caffeinate", "hivemux", "ps", "pgrep", "top", "vm_stat", "uptime", "netstat"}


# a command's own redirects at its end: what stays on this Mac when only the command goes out (heavy_segment)
# 명령 끝의 자기 출력 보내기: 명령만 나갈 때 이 Mac 에 남는 것 (heavy_segment)
REDIRECT_AT = re.compile(r"(?:(?<=\s)|^)\d+(?=[<>])|&>|[<>]")
REDIRECTS = re.compile(r"(?:\s*(?:\d*>&(?:\d+|-)(?=\s|$)|(?:\d*>>?|&>>?)(?!&)\s*[^\s<>&|;]+))+\s*")


def _masked(s):
    """s with what quotes hold made into x, the same length: what is left is syntax. / 따옴표 안을 x 로 (길이는 같게)"""
    return re.sub(r"'[^']*'|\"[^\"]*\"", lambda m: "x" * len(m.group(0)), s)


def given_segment(cmd, cwd, root, project_settings=None, node=None):
    """For a line in a folder given to a worker that has to stay here as a whole (it writes its output to a file of
    this Mac, it reads one afterwards): (before, command, after) when it runs one program and the rest only looks at
    or makes files, so `before + run -c command + after` runs only that program there and its output reaches the file
    here. As heavy_segment: the line plainly simple, the program not fed by a pipe or a <, after no cd, its own
    redirects at its end; by itself it can go there, and it does not end sooner than the trip (quick). Else None.
    맡긴 폴더의 줄이 통째로는 여기 남아야 할 때 (출력을 이 Mac 의 파일로 쓰거나, 뒤에서 그것을 읽는다): 프로그램 하나를
    돌리고 나머지는 파일을 보거나 만들 뿐이면 (앞, 명령, 뒤). `앞 + run -c 명령 + 뒤` 는 그 프로그램만 거기서 돌리고,
    출력은 여기 파일로 온다. heavy_segment 처럼: 줄은 분명히 단순하고, 프로그램은 파이프나 < 로 입력을 받지 않고 cd 뒤에
    오지 않으며, 자기 출력 보내기는 끝에. 혼자서는 거기 갈 수 있고, 가는 길보다 빨리 끝나지 않는다. 아니면 None."""
    pieces = plain_pieces(cmd)
    if not pieces or docker_line(cmd):
        return None
    progs = []
    for k, (p, _sep) in enumerate(pieces):
        try:
            light = light_line(p)
        except Exception:
            return None
        if not light:
            progs.append(k)
    if len(progs) != 1:
        return None
    k = progs[0]
    if k and pieces[k - 1][1] == "|":
        return None   # its input would not reach a worker / 입력이 일꾼에 가지 않는다
    if any((_words(p) or [""])[0] in ("cd", "pushd", "popd") for p, _sep in pieces[:k]):
        return None
    raw = pieces[k][0]
    m = REDIRECT_AT.search(_masked(raw))
    at = m.start() if m else len(raw)
    if at < len(raw) and not REDIRECTS.fullmatch(_masked(raw[at:])):
        return None
    seg = raw[:at].strip()
    if not seg or kind_of(seg, project_settings) != "short" or quick(root, seg) or \
            here_only(seg, cwd, root, project_settings, node=node, follow=True):
        return None
    lead = raw[:len(raw) - len(raw.lstrip())]
    before = "".join(p + sep for p, sep in pieces[:k]) + lead
    after = raw[len(lead) + len(seg):] + pieces[k][1] + "".join(p + sep for p, sep in pieces[k + 1:])
    return before, seg, after


def heavy_segment(cmd, project_settings=None, cwd=None, root=None, hints=None):
    """For a line that has to stay here as a whole: (before, command, after) when only one of its commands is heavy
    and that command could go out by itself, so `before + run -c command + after` does the same with only that part
    on a worker. The line is plainly simple (plain_pieces); the command is not fed by a pipe or a < and comes after no
    cd; its own redirects at its end (> f, 2>&1 ...) stay in after, done here, so its output reaches this Mac's file;
    by itself it would go out (stays_here, through the hook); it is short (not a dev server or Docker); a build only
    when it is the line's only one; and no other command of the line uses a build's outputs. Else None: the line stays
    here as it is.
    통째로는 여기 남아야 하는 줄에서, 무거운 명령이 하나뿐이고 그것만은 나갈 수 있으면 (앞, 명령, 뒤): `앞 + run -c
    명령 + 뒤` 는 그 부분만 일꾼에서 돌며 같은 일을 한다. 줄은 분명히 단순하고, 명령은 파이프나 < 로 입력을 받지 않고
    cd 뒤에 오지 않는다. 명령 끝의 자기 출력 보내기 (> f, 2>&1 ...) 는 뒤에 남아 여기서 하므로, 출력은 이 Mac 의 파일로
    간다. 혼자서는 나갈 수 있고 (훅을 거친 stays_here), 짧은 것이고 (개발 서버나 Docker 가 아님), 빌드라면 줄의 유일한
    빌드이고, 줄의 다른 명령은 빌드 산출물을 쓰지 않는다. 아니면 None: 줄은 그대로 여기 남는다."""
    pieces = plain_pieces(cmd)
    if not pieces or docker_line(cmd):
        return None
    # each piece by itself, as the shell splits the line (heavy() splits roughly, inside quotes too)
    # 셸이 나누는 대로 조각마다 (heavy() 는 따옴표 안에서도 대충 나눈다)
    send, remove = command_patterns(project_settings)
    if any(matches(r, p) for p, _sep in pieces for r in remove):
        return None
    hits = [k for k, (p, _sep) in enumerate(pieces) if any(matches(x, p) for x in send)]
    judged = False
    if not hits:
        # no pattern names one: a piece judge() finds heavy, in the folder the cds before it lead to (inside an on
        # project) / 패턴에 없다: judge() 가 무겁다고 보는 조각. 앞의 cd 가 데려가는 폴더에서 (켜진 프로젝트 안)
        if not cwd:
            return None
        at = os.path.realpath(cwd)
        for k, (p, _sep) in enumerate(pieces):
            w = _words(p)
            if w[:1] == ["cd"]:
                if len(w) != 2 or "$" in p or w[1] == "-":
                    break
                at = os.path.realpath(os.path.join(at, os.path.expanduser(w[1])))
                if not os.path.isdir(at):
                    break
                continue
            if w[:1] in (["pushd"], ["popd"]):
                break
            r2, s2 = project_of(at)
            j = judge(p, at, r2, s2, hints) if r2 else None
            if j and not j.get("stay"):
                hits, judged = [k], True
                cwd, root, project_settings = at, r2, s2
            if j:
                break
        if not hits:
            return None
    if len(hits) != 1:
        return None
    k = hits[0]
    if k and pieces[k - 1][1] == "|":
        return None   # its input would not reach a worker / 입력이 일꾼에 가지 않는다
    if not judged and any((_words(p) or [""])[0] in ("cd", "pushd", "popd") for p, _sep in pieces[:k]):
        return None
    raw = pieces[k][0]
    m = REDIRECT_AT.search(_masked(raw))
    at = m.start() if m else len(raw)
    if at < len(raw) and not REDIRECTS.fullmatch(_masked(raw[at:])):
        return None   # a redirect amid its words, or an input / 낱말 사이의 출력 보내기, 또는 입력
    seg = raw[:at].strip()
    if not seg or "$" in seg or kind_of(seg, project_settings) != "short" or \
            stays_here(seg, project_settings, cwd, root, "short", hook=True):
        return None
    if is_build(cmd, project_settings) and not is_build(seg, project_settings):
        return None
    home = build_home(root)
    if any(uses_outputs(p.strip(), project_settings, root, cwd, home) for j, (p, _sep) in enumerate(pieces) if j != k):
        return None
    lead = raw[:len(raw) - len(raw.lstrip())]
    before = "".join(p + sep for p, sep in pieces[:k]) + lead
    mid = raw[len(lead) + len(seg):]
    after = mid + pieces[k][1] + "".join(p + sep for p, sep in pieces[k + 1:])
    return before, seg, after


# words that run the next one, and their options that take a value / 다음 말을 실행하는 말과 값을 받는 옵션
WRAPPERS = {"sudo": {"-u", "-g", "-h", "-p", "-C", "-U", "-D", "-r", "-t"}, "command": set(), "env": {"-u", "-C", "-S"},
            "time": set(), "nice": {"-n"}, "nohup": set(), "exec": {"-a"}}
ENGINE_PATHS = ("/var/run/docker.sock", "/run/docker.sock")   # every engine has these / 어느 엔진에나 있다
# docker's global options: with a value / without / docker 전역 옵션: 값 있음 / 없음
DOCKER_GLOBAL_VALUE = {"--config", "-c", "--context", "-H", "--host", "-l", "--log-level", "--tlscacert",
                       "--tlscert", "--tlskey"}
DOCKER_GLOBAL_FLAG = {"-D", "--debug", "--tls", "--tlsverify"}
COMPOSE_VALUE = {"-f", "--file", "-p", "--project-name", "--env-file", "--profile", "--project-directory",
                 "--ansi", "--progress", "--parallel"}
COMPOSE_FLAG = {"--compatibility", "--dry-run", "--all-resources"}
# subcommands that never mount a folder of this Mac / 이 Mac 의 폴더를 붙일 일이 없는 하위 명령
DOCKER_NO_MOUNT = {"build", "buildx", "pull", "push", "images", "image", "ps", "logs", "tag", "login", "logout",
                   "version", "info", "inspect", "stop", "kill", "rm", "rmi", "start", "restart", "exec", "cp",
                   "network", "system", "builder", "manifest", "save", "load", "top", "stats", "wait",
                   "port", "pause", "unpause", "events", "history", "search"}


def _host_bind(src):
    src = src.strip("\"'")
    if src in ENGINE_PATHS:
        return False
    return src.startswith(("./", "../", "/", "~", "$")) or src in (".", "..")


def _flag_binds(w):
    """True when the words may mount a folder of this Mac: -v SRC:DST, --volume, --mount type=bind, -itv ...
    단어들이 이 Mac 의 폴더를 붙일 수 있으면 True."""
    for i, x in enumerate(w):
        v = None
        if (x in ("-v", "--volume", "--mount") or re.match(r"^-[A-Za-z]*v$", x)) and i + 1 < len(w):
            v = w[i + 1]
        elif x.startswith(("--volume=", "--mount=")):
            v = x.split("=", 1)[1]
        elif re.match(r"^-[A-Za-z]*v.", x) and not x.startswith("--"):
            v = x[x.index("v") + 1:]
            v = v[1:] if v.startswith("=") else v   # -v=SRC:DST
        if v is None:
            continue
        if x.startswith("--mount"):   # type=bind,source=/a,target=/b / volume-opt can make a volume a bind
            kv = dict(p.split("=", 1) for p in v.split(",") if "=" in p)
            if "volume-opt" in v or (kv.get("type", "volume") == "bind" and
                                     _host_bind(kv.get("source") or kv.get("src") or "/")):
                return True
        elif ":" not in v or _host_bind(v.split(":", 1)[0]):
            return True    # -v /x (anonymous at a path) or SRC:DST with a path / 경로를 붙임
    return False


def _compose_binds(w, cwd):
    """Ask compose itself (docker compose config, every profile): True when a service binds a folder of this Mac,
    or a secret / config / volume comes from one. None when it cannot say.
    compose 에게 직접 묻는다 (모든 프로필). 이 Mac 의 폴더를 붙이거나 거기서 secret·config·볼륨을 가져오면 True."""
    head = ["docker", "compose"] if w[0] == "docker" else ["docker-compose"]
    i = w.index("compose") + 1 if w[0] == "docker" else 1
    while i < len(w) and w[i].startswith("-"):
        x = w[i]
        if x in COMPOSE_VALUE and i + 1 < len(w):
            head += [x, w[i + 1]]
            i += 2
        elif x.split("=", 1)[0] in COMPOSE_VALUE or x in COMPOSE_FLAG:
            head.append(x)
            i += 1
        else:
            return None
    try:
        if "-" in head or "--file=-" in head:
            return None   # the file comes on stdin: that is the job's / 파일이 표준 입력으로 온다: 그건 작업의 것
        r = subprocess.run(head + ["--profile", "*", "config", "--format", "json"], cwd=cwd, capture_output=True,
                           text=True, timeout=15, stdin=subprocess.DEVNULL, env=dict(os.environ, HIVEMUX_SWARM="0"))
        data = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        data = None
    if not isinstance(data, dict):
        return None
    for svc in (data.get("services") or {}).values():
        for v in (svc or {}).get("volumes") or []:
            if not isinstance(v, dict) or (v.get("type") == "bind" and _host_bind(v.get("source") or "/")):
                return True
    for key in ("secrets", "configs"):
        for v in (data.get(key) or {}).values():
            if isinstance(v, dict) and v.get("file"):
                return True
    for v in (data.get("volumes") or {}).values():
        o = ((v or {}).get("driver_opts") or {}) if isinstance(v, dict) else {}
        if "bind" in str(o.get("o", "")) or o.get("device"):
            return True
    return False


def docker_binds_here(cmd, cwd):
    """False only when we know the Docker command mounts no folder of this Mac; anything we cannot read for sure
    (an unknown option, a wrapper, a variable, a subshell, compose not answering) is True, and the job stays on the
    master, where it is right. The worker's engine would mount its own, empty or missing, folder instead.
    Docker 명령이 이 Mac 의 폴더를 붙이지 않는다고 알 때만 False. 확실히 못 읽으면 True: 맞게 도는 마스터에 남는다."""
    parts = plain_parts(cmd)
    if parts is None:
        return True
    here = cwd
    if any(_words(p)[:1] == ["cd"] for p in parts) and "|" in cmd:
        return True   # cd | ..., cd || ...: compose may not run where cd went / cd 가 간 곳에서 돈다고 할 수 없다
    for part in parts:
        w = _words(part)
        if not w:
            continue
        if w[0] in ("cd", "pushd", "popd"):
            if w[0] != "cd" or len(w) != 2:
                return True
            here = os.path.join(here, os.path.expanduser(w[1]))   # cd sub && docker compose up
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", part.split()[0]) or w[0] in WRAPPERS:
            if "docker" in part:
                return True   # env / sudo before docker: compose may read other files / 앞에 붙은 것이 있으면 모른다
            continue
        if "docker" in w[0] and w[0] not in ("docker", "docker-compose"):
            return True       # ./bin/docker-compose, a script: not ours to run or read / 스크립트는 모른다
        if w[0] == "docker-compose":
            if _flag_binds(w) or _compose_binds(w, here) is not False:
                return True
            continue
        if w[0] != "docker":
            if "docker" in part:
                return True   # timeout 600 docker run ..., bash -c "docker ...": not read for sure / 확실히 못 읽는다
            continue
        k = 1
        while k < len(w) and w[k].startswith("-"):
            x = w[k]
            if x in DOCKER_GLOBAL_VALUE:
                k += 2
            elif x.split("=", 1)[0] in DOCKER_GLOBAL_VALUE or x in DOCKER_GLOBAL_FLAG:
                k += 1
            else:
                return True   # an option we do not know / 모르는 옵션
        sub = w[k] if k < len(w) else ""
        if sub in DOCKER_NO_MOUNT:
            continue
        if sub == "compose":
            if _flag_binds(w) or _compose_binds(w[:1] + w[k:], here) is not False:
                return True
            continue
        if sub == "volume":
            if any(x in ("-o", "--opt") or x.startswith(("-o", "--opt=")) for x in w[k + 1:]):
                return True   # driver options can point a volume at a folder (o=bind) / 볼륨이 폴더를 가리킬 수 있다
            continue
        if sub in ("run", "create", "container"):
            if _flag_binds(w[k:]):
                return True
            continue
        return True           # a subcommand we do not know / 모르는 하위 명령
    return False


def cmd_key(cmd):
    """What history groups runs by: the first words of each command, flags and paths dropped, a + when it is given
    more (files, tests). / 실행 기록을 묶는 열쇠: 명령마다 앞 단어들. 옵션과 경로는 빼고, 더 받으면 (파일, 테스트) +."""
    keys = []
    for part in _simple_parts(cmd):
        # a script a runner runs keeps its path: node a.mjs and node b.mjs are not one thing
        # 실행기가 돌리는 스크립트는 경로를 남긴다: node a.mjs 와 node b.mjs 는 같은 것이 아니다
        words = [x for x in _words(part) if not x.startswith("-")]
        w = [x for x in words if "/" not in x or x.endswith(SCRIPT_EXT)][:3]
        if w and w[0] not in SKIP_WORDS:
            # what it is given beyond them (files, tests) marked: vitest run a.test.ts is not the whole suite
            # 그 뒤에 받는 것 (파일, 테스트) 은 표시만: vitest run a.test.ts 는 전체가 아니다
            keys.append(" ".join(w) + (" +" if len(words) > len(w) and words[:len(w)] == w else ""))
    return " | ".join(keys)[:120] or cmd[:120]


# ------------------------------------------------------------------ judging a line before it runs / 돌기 전에 줄 판단
# A line no pattern of commands.toml names may still be heavy: a script of the project that starts a browser, a
# package.json script that runs a test, a command Claude gave many minutes, or one that was heavy the last times.
# judge() looks before it runs, and says what the job needs on a worker (files, tools, this Mac's ports).
# commands.toml 의 패턴에 없는 줄도 무거울 수 있다: 브라우저를 띄우는 프로젝트의 스크립트, 테스트를 돌리는
# package.json 스크립트, Claude 가 몇 분을 준 명령, 지난번에 무거웠던 명령. judge() 는 돌기 전에 보고, 작업이 일꾼에서
# 무엇이 필요한지 (파일, 도구, 이 Mac 의 포트) 말한다.

# apps a job may start, as tools: (the app in /Applications, its Homebrew cask) / 작업이 띄울 수 있는 앱을 도구로
APP_TOOLS = {"chrome": ("Google Chrome.app", "google-chrome"), "chromium": ("Chromium.app", "chromium"),
             "firefox": ("Firefox.app", "firefox")}
SCRIPT_EXT = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".py")
SCRIPT_RUNNERS = {"node", "bun", "deno", "tsx", "ts-node", "python", "python3"}
# runner options that take a value / 값을 받는 실행기 옵션
RUNNER_VALUE = {"-r", "--require", "--import", "--loader", "--experimental-loader", "--env-file", "-W", "-X",
                "--conditions", "-C", "--inspect-port", "--title", "--max-old-space-size"}
SCRIPT_READ_MAX = 24            # files read per line / 줄마다 읽는 파일 수
SCRIPT_BYTES_MAX = 1 << 20
# what makes a script heavy: (pattern, why, tool it needs or None, stays: why it cannot go yet)
# 스크립트를 무겁게 만드는 것: (패턴, 이유, 필요한 도구, 아직 나갈 수 없는 이유)
SCRIPT_MARKS = [
    (re.compile(r"/Applications/Google Chrome\.app|chrome-launcher|['\"]--headless(?:=new)?['\"]"),
     "it starts Chrome", "chrome", None),
    (re.compile(r"/Applications/Chromium\.app"), "it starts Chromium", "chromium", None),
    (re.compile(r"/Applications/Firefox\.app"), "it starts Firefox", "firefox", None),
    (re.compile(r"""['"](?:puppeteer|puppeteer-core)['"]"""), "it drives a browser", None, None),
    (re.compile(r"""['"](?:playwright|@playwright/test|playwright-core)['"]|^\s*(?:from|import)\s+playwright\b""",
                re.M), "it drives a browser", None,
     "Playwright's own browsers are not set up on workers yet"),
    (re.compile(r"""\bspawn(?:Sync)?\(\s*['"]ffmpeg['"]|['"]ffmpeg['"]\s*,|^\s*import\s+ffmpeg\b""", re.M),
     "it runs ffmpeg", "ffmpeg", None),
    (re.compile(r"^\s*(?:import|from)\s+(?:torch|tensorflow|jax)\b|['\"]@tensorflow/tfjs-node", re.M),
     "it trains or runs a model", None, None),
    (re.compile(r"['\"](?:node:)?worker_threads['\"]|^\s*(?:import|from)\s+(?:multiprocessing|concurrent\.futures)\b",
                re.M), "it runs work in parallel", None, None),
]
JS_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+)['"](\.{1,2}/[^'"]+)['"]""",
                       re.M)
PY_IMPORT = re.compile(r"^\s*(?:from\s+(\.*[A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.]*))", re.M)
LOCAL_PORT = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0):(\d{2,5})\b")
# a path literal in a script: one of this Mac (on a worker it is not there, or not the same)
# 스크립트 안의 경로 글자: 이 Mac 의 것 (일꾼에는 없거나 같지 않다)
SCRIPT_PATH = re.compile(r"""['"`]((?:~|/(?:Users|Volumes|private|tmp|var|opt|Library))/[^'"`\s$]*)""")
SCRIPT_APP = re.compile(r"""['"`]/Applications/([^'"`/]+\.app)\b""")
LONG_TIMEOUT_MS = 300000        # Claude gave it this long or more / Claude 가 이만큼 이상을 주었다


def unwrapped(words):
    """The words of what wrappers run: timeout 900 node x -> node x (also env A=1, nice -n 5, nohup, time).
    감싸는 말이 돌리는 것의 낱말: timeout 900 node x -> node x."""
    w = list(words)
    if w and w[0][:1] in "({":
        w = ([w[0].lstrip("({")] if w[0].lstrip("({") else []) + w[1:]   # (node x) / (A=1 node x)
    while w and re.match(r"^[A-Za-z_]\w*=", w[0]):
        w = w[1:]
    while w and w[0] in ("timeout", "gtimeout", "env", "nice", "nohup", "time", "command", "exec", "caffeinate"):
        first, w = w[0], w[1:]
        while w and w[0].startswith("-") and w[0] != "--":
            takes = (first, w[0]) in (("timeout", "-s"), ("timeout", "-k"), ("timeout", "--signal"), ("timeout", "--kill-after"), ("gtimeout", "-s"), ("gtimeout", "-k"), ("gtimeout", "--signal"), ("gtimeout", "--kill-after"), ("nice", "-n"), ("env", "-u"),
                                      ("env", "-C"), ("caffeinate", "-t"), ("caffeinate", "-w"))
            w = w[2:] if takes else w[1:]
        if w[:1] == ["--"]:
            w = w[1:]
        if first in ("timeout", "gtimeout") and w:
            w = w[1:]   # the duration / 시간
        while w and re.match(r"^[A-Za-z_]\w*=", w[0]):
            w = w[1:]
    return w


def script_of(words, cwd, root):
    """The project file a command runs (node x.mjs, npx tsx x.ts, deno run x.ts, uv run python x.py), as a real path
    inside root, or None. / 명령이 돌리는 프로젝트 파일 (root 안의 실제 경로), 아니면 None."""
    w = unwrapped(words)
    if w[:1] == ["npx"] and len(w) > 1 and w[1] in ("tsx", "ts-node"):
        w = w[1:]
    if w[:2] == ["uv", "run"]:
        w = w[2:]
    if not w or os.path.basename(w[0]) not in SCRIPT_RUNNERS:
        return None
    i = 1
    if w[0] == "deno" and w[1:2] == ["run"]:
        i = 2
    while i < len(w):
        x = w[i]
        if x in ("-e", "--eval", "-p", "--print", "-c", "-m"):
            return None   # code on the line, or a module by name / 줄 위의 코드, 또는 이름으로 부른 모듈
        if x in RUNNER_VALUE:
            i += 2
            continue
        if x.startswith("-"):
            i += 1
            continue
        break
    if i >= len(w) or not w[i].endswith(SCRIPT_EXT):
        return None
    p = os.path.realpath(os.path.join(cwd, os.path.expanduser(w[i])))
    if not os.path.isfile(p) or not p.startswith(os.path.realpath(root).rstrip("/") + "/"):
        return None
    return p


def _imports(path, text, root):
    """Local files a script imports (relative imports; a Python module beside it). / 스크립트가 불러오는 로컬 파일"""
    d, out = os.path.dirname(path), []
    if path.endswith(".py"):
        for m in PY_IMPORT.finditer(text):
            name = (m.group(1) or m.group(2) or "").lstrip(".").split(".")[0]
            if name:
                out.append(os.path.join(d, name + ".py"))
    else:
        for m in JS_IMPORT.finditer(text):
            base = os.path.normpath(os.path.join(d, m.group(1)))
            for cand in (base,) + tuple(base + e for e in (".mjs", ".js", ".ts", ".cjs", "/index.js", "/index.mjs")):
                if os.path.isfile(cand):
                    out.append(cand)
                    break
    top = os.path.realpath(root).rstrip("/") + "/"
    return [os.path.realpath(p) for p in out if os.path.isfile(p) and os.path.realpath(p).startswith(top)]


def script_texts(path, root):
    """{real path: text} of a script and what it imports locally, bounded. / 스크립트와 그것이 불러오는 로컬 파일 (한도 안)"""
    seen, todo = {}, [path]
    while todo and len(seen) < SCRIPT_READ_MAX:
        p = todo.pop(0)
        if p in seen:
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read(SCRIPT_BYTES_MAX)
        except OSError:
            continue
        seen[p] = text
        todo += [x for x in _imports(p, text, root) if x not in seen]
    return seen


def package_script(words, cwd, root):
    """The text of the package.json script a command runs (npm run x, npm test, pnpm x, yarn x, bun run x), or None.
    명령이 돌리는 package.json 스크립트의 글, 아니면 None."""
    if not words or words[0] not in ("npm", "pnpm", "yarn", "bun"):
        return None
    w = [x for x in words[1:] if not x.startswith("-")]
    if not w:
        return None
    if w[0] in ("run", "run-script"):
        name = w[1] if len(w) > 1 else None
    elif w[0] in ("test", "t", "start", "stop", "restart") and words[0] != "bun":
        name = "test" if w[0] == "t" else w[0]
    elif words[0] in ("pnpm", "yarn"):
        name = w[0]
    else:
        return None
    d, top = os.path.realpath(cwd), os.path.realpath(root)
    while name:
        pj = os.path.join(d, "package.json")
        if os.path.isfile(pj):
            scripts = (read_json(pj, {}) or {}).get("scripts") or {}
            return scripts.get(name) if isinstance(scripts.get(name), str) else None
        if d == top or len(d) <= len(top):
            break
        d = os.path.dirname(d)
    return None


def _listening(port):
    """True when something on this Mac answers on localhost:port. / 이 Mac 에서 localhost:port 에 누가 답하면 True"""
    for fam, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        s = socket.socket(fam, socket.SOCK_STREAM)
        s.settimeout(0.2)
        try:
            if s.connect_ex((addr, port)) == 0:
                return True
        except OSError:
            pass
        finally:
            s.close()
    return False


def learned(root, cmd):
    """'heavy', 'light' or None from the runs swarm saw of this line (its history). / 기록으로 본 무게"""
    try:
        import sqlite3
        db = sqlite3.connect("file:%s?mode=ro" % HISTORY, uri=True, timeout=0.5)
        rows = db.execute("select secs, cpu from runs where project=? and key=? and cpu >= 0 order by t desc "
                          "limit 5", (project_id(root), cmd_key(cmd))).fetchall()
        db.close()
    except Exception:
        return None
    if len(rows) < 2:
        return None
    secs = sorted(r[0] for r in rows)[len(rows) // 2]
    cpu = sorted(r[1] for r in rows)[len(rows) // 2]
    if secs >= 20 or cpu >= 1.0:
        return "heavy"
    if secs < 3 and cpu < 0.5:
        return "light"
    return None


SPEED = os.path.join(DATA, "speed.json")   # each Mac's core_time, the best seen / Mac 마다 core_time, 본 것 가운데 가장 빠른 것


def core_time():
    """Seconds one core takes for a fixed piece of work, the best of five (the agent's core_time does the same).
    정해진 일에 코어 하나가 걸리는 초, 다섯 번 가운데 가장 빠른 것 (에이전트의 core_time 과 같은 일)."""
    best = None
    for _i in range(5):
        t, x = time.perf_counter(), 0
        for i in range(1500000):
            x += i * i % 7
        d = time.perf_counter() - t
        best = d if best is None else min(best, d)
    return best


def keep_speed(name, core, py):
    """Keep a Mac's core_time, the best seen: a busy moment measures the Mac's load, not its cores.
    Mac 의 core_time 을 남긴다. 본 것 가운데 가장 빠른 것: 바쁜 때 잰 것은 코어가 아니라 부하를 잰다."""
    with lock_file(SPEED + ".lock"):
        s = read_json(SPEED, {}) or {}
        old = s.get(name) or {}
        if not old.get("core") or old.get("py") != py or core < old["core"]:
            s[name] = {"core": core, "py": py, "t": time.time()}
        else:
            s[name] = dict(old, t=time.time())
        write_json(SPEED, s)


def speed_factor(node):
    """How many times slower a core of node is than one of this Mac (core_time, the same Python), or None.
    node 의 코어가 이 Mac 것보다 몇 배 느린지 (core_time, 같은 Python). 모르면 None."""
    s = read_json(SPEED, {}) or {}
    m, w = s.get(MASTER_NAME) or {}, s.get(node) or {}
    if m.get("core") and w.get("core") and m.get("py") == w.get("py"):
        return w["core"] / m["core"]
    return None


def node_times(root, cmd):
    """{computer: the middle of its last runs of this line}, in root, else in the other checkouts of its repository.
    {컴퓨터: 이 줄의 지난 실행 가운데 값}. root 에서, 없으면 같은 저장소의 다른 체크아웃에서."""
    try:
        import sqlite3
        db = sqlite3.connect("file:%s?mode=ro" % HISTORY, uri=True, timeout=0.5)
        try:
            key = cmd_key(cmd)
            for ids in ([project_id(root)], [project_id(r) for r in family_of(root)]):
                q = ",".join("?" * len(ids))
                rows = db.execute("select node, secs from runs where project in (%s) and key=? order by t desc "
                                  "limit 40" % q, ids + [key]).fetchall()
                by = {}
                for n, t in rows:
                    if len(by.setdefault(n, [])) < 5:
                        by[n].append(t)
                if len(by) > 1:
                    return {n: sorted(v)[len(v) // 2] for n, v in by.items()}
            return {}
        finally:
            db.close()
    except Exception:
        return {}


TRIP_S = 1.0   # what a job's trip to a worker and back costs, about / 작업이 일꾼까지 갔다 오는 데 드는 시간, 어림
TRIP = os.path.join(DATA, "trip.json")   # {computer: the trips of its last jobs} / {컴퓨터: 지난 작업들이 오간 시간}


def keep_trip(node, secs):
    """What a job on node cost besides its run (waiting, the copy made in step, coming back): its last seven.
    node 의 작업이 실행 말고 든 시간 (기다림, 사본 맞추기, 돌아오기): 마지막 일곱."""
    s = read_json(TRIP, {}) or {}
    s[node] = ((s.get(node) or [])[-6:]) + [round(max(0.0, secs), 2)]
    write_json(TRIP, s)


def trip_of(node):
    """The middle of node's last trips, or TRIP_S when none is known. / node 의 지난 오간 시간 가운데 값, 모르면 TRIP_S."""
    xs = sorted((read_json(TRIP, {}) or {}).get(node) or [])
    return xs[len(xs) // 2] if xs else TRIP_S


def slower_there(root, cmd, node):
    """Why this line would end later on node than here, or None. By its last runs on both when there are some,
    and by how much slower node's cores are against how crowded this Mac's are now (load per core): a line that
    leans on one core goes only when this Mac's are busier than node's are slow.
    이 줄이 node 에서 여기보다 늦게 끝날 까닭, 아니면 None. 둘 다에서 돈 적이 있으면 그 시간으로, 그리고 node 의 코어가
    얼마나 느린지를 지금 이 Mac 코어가 얼마나 붐비는지 (코어당 부하) 와 견준다: 코어 하나에 기대는 줄은 이 Mac 이 node
    가 느린 것보다 더 붐빌 때만 간다."""
    t = node_times(root, cmd)
    here, there = t.get(MASTER_NAME), t.get(node)
    trip = trip_of(node)
    if here is not None and there is not None and there + trip > here * 1.1:
        return "it took %.0fs on %s and %.0fs here the last times" % (there, node, here)
    # faster there once (this Mac crowded then) is not faster now: the cores against the load now too
    # 한때 거기가 더 빨랐다 (그때 이 Mac 이 붐볐다) 고 지금도 그렇지는 않다: 지금 부하와 코어도 견준다
    f = speed_factor(node)
    try:
        crowd = os.getloadavg()[0] / (os.cpu_count() or 1)
    except OSError:
        return None
    # its length known: here it stretches with the crowd, there with the slower cores plus the trip
    # 길이를 알면: 여기서는 붐비는 만큼, 거기서는 느린 코어만큼 늘고 오가는 시간이 더해진다
    long_ = took(root, cmd) if f else None
    if long_ is not None and long_ * f + trip >= long_ * max(1.0, crowd):
        return "about %.0fs here (load %.1f per core) against %.0fs on %s with its trip (%.0fs)" % (
            long_ * max(1.0, crowd), crowd, long_ * f + trip, node, trip)
    if not f or f <= 1.1:
        return None
    return "a core of %s is %.1fx slower and this Mac has room (load %.1f per core)" % (node, f, crowd) \
        if crowd < f else None


QUICK_S = 3.0   # a line that ends sooner than this runs here: sending it would cost about as long / 이보다 빨리 끝나는 줄은 여기서


def family_of(root):
    """The checkouts of root's repository that are there now: its main checkout first, then its linked worktrees
    (root itself among them). [root] for a folder outside git or a plain checkout without worktrees.
    root 의 저장소에서 지금 있는 체크아웃들: 본 체크아웃 먼저, 그다음 연결된 워크트리 (root 도 그 가운데). git 밖의
    폴더나 워크트리 없는 체크아웃이면 [root]."""
    root = os.path.realpath(root)
    main = linked_worktree(root)
    main = main if main else (root if os.path.isdir(os.path.join(root, ".git")) else None)
    if not main:
        return [root]
    out = [main]
    wt = os.path.join(main, ".git", "worktrees")
    try:
        names = sorted(os.listdir(wt))
    except OSError:
        names = []
    for n in names:
        try:
            with open(os.path.join(wt, n, "gitdir"), encoding="utf-8", errors="surrogateescape") as f:
                d = os.path.dirname(f.read().strip())
        except OSError:
            continue
        if os.path.isdir(d):
            out.append(os.path.realpath(d))
    if root not in out:
        out.append(root)
    return out


def _history_rows(db, ids, key, limit=5):
    q = ",".join("?" * len(ids))
    return db.execute("select secs from runs where project in (%s) and key=? order by t desc limit %d" % (q, limit),
                      list(ids) + [key]).fetchall()


def took(root, cmd):
    """How long this line took the last times: the middle of up to five runs (here or on a worker), in root, else in
    the other checkouts of its repository (each worktree is a project of its own, and new ones come all the time);
    else from its commands: a command that every line holding it took long with (two at least, none waiting with
    sleep) is long. From elsewhere than root only a long time counts. None when nothing is known.
    이 줄이 지난번에 걸린 시간: 최대 다섯 번 (여기든 일꾼이든) 의 가운데 값. root 에서, 없으면 같은 저장소의 다른
    체크아웃에서 (워크트리마다 따로인 프로젝트이고, 새것이 늘 생긴다). 그래도 없으면 명령마다: 그 명령이 든 줄이 모두
    (적어도 둘, sleep 으로 기다린 것은 빼고) 오래 걸렸으면 길다. root 밖의 것은 긴 시간만 친다. 아는 것이 없으면 None."""
    try:
        import sqlite3
        db = sqlite3.connect("file:%s?mode=ro" % HISTORY, uri=True, timeout=0.5)
        try:
            key = cmd_key(cmd)
            rows = _history_rows(db, [project_id(root)], key)
            if rows:
                return sorted(r[0] for r in rows)[len(rows) // 2]
            # from elsewhere only that it is long: the key drops paths, so a quick run of one file in another
            # checkout must not keep the whole suite here / 다른 곳에서는 길다는 것만: 열쇠가 경로를 빼므로, 다른
            # 체크아웃에서 파일 하나를 빨리 돌린 것이 전체를 여기 붙잡으면 안 된다
            fam = [project_id(r) for r in family_of(root)]
            rows = _history_rows(db, fam, key) if len(fam) > 1 else []
            if rows:
                t = sorted(r[0] for r in rows)[len(rows) // 2]
                return t if t >= QUICK_S else None
            best = None
            for part in _simple_parts(without_heredocs(cmd)):
                if light_line(part):
                    continue
                k = cmd_key(part)
                if not k or " | " in k:
                    continue
                pat = [k, k + " | %", "% | " + k, "% | " + k + " | %"]
                q = ",".join("?" * len(fam))
                got = [r[0] for r in db.execute(
                    "select secs, key from runs where project in (%s) and (key=? or key like ? or key like ? or key "
                    "like ?) order by t desc limit 8" % q, fam + pat).fetchall()
                    if not re.search(r"(^| )sleep( |$)", r[1])]
                if len(got) >= 2 and min(got) >= QUICK_S:
                    best = max(best or 0.0, min(got))
            return best
        finally:
            db.close()
    except Exception:
        return None


def quick(root, cmd):
    """True when the last runs of this line in root ended within QUICK_S (the middle of up to five, one at least):
    its trip to a worker (the copy checked, ssh, the output back: about a second) would cost more than it saves.
    이 줄의 지난 실행들이 QUICK_S 안에 끝났으면 True (최대 다섯 번의 가운데 값, 적어도 한 번): 일꾼까지의 길 (사본 확인,
    ssh, 출력 되돌리기: 1초쯤) 이 아끼는 것보다 더 든다."""
    t = took(root, cmd)
    return t is not None and t < QUICK_S


def worth_sending(root, cmd, settings=None):
    """For a line of a folder given to a worker: why it is worth the trip there (a test, a build, a server or Docker
    by the patterns, or it took QUICK_S or more the last times), or None: it runs here, where it is sooner, and its
    time is kept for next time. / 일꾼에 맡긴 폴더의 줄: 거기까지 갈 만한 이유 (패턴으로 본 테스트, 빌드, 서버, Docker,
    또는 지난번에 QUICK_S 이상 걸림). 없으면 None: 더 빠른 여기서 돌고, 걸린 시간을 다음을 위해 남긴다."""
    t = took(root, cmd)
    if t is not None:
        return _("it took %.0fs the last times", t) if t >= QUICK_S else None
    p = heavy(cmd, settings)
    if not p:
        # inside a loop, a subshell or a wrapper (for ... do npm test; done, (A=1 npm test), env CI=1 npm test)
        # 반복, 서브셸, 감싸는 말 안 (for ... do npm test; done, (A=1 npm test), env CI=1 npm test)
        for part in _simple_parts(without_heredocs(cmd)):
            w = _words(part)
            while w and w[0] in ("do", "then", "else", "{", "!", "time"):
                w = w[1:]
            w = unwrapped(w)
            if w and w != _words(part):
                p = heavy(" ".join(shlex.quote(x) for x in w), settings)
                if p:
                    break
    return p and _("it is %s", p)


# what the hook sends to a worker: checks, lines that only read the project and print (a test run, a type check, a
# lint, a format check). Nothing they make is used here, so only their output comes back; every other line runs here
# as written, with no judging of what it touches. / 훅이 일꾼에 보내는 것: 검사. 프로젝트를 읽고 출력만 하는 줄
# (테스트, 타입 검사, 린트, 포맷 검사). 만든 것을 여기서 쓰지 않으니 출력만 돌아온다. 다른 줄은 무엇을 건드리는지 따지지
# 않고 적힌 대로 여기서 돈다
CHECKS = {
    # tool: (words that make it write or keep running, words one of which it needs)
    # 도구: (쓰게 하거나 계속 돌게 하는 말, 그 가운데 하나가 있어야 하는 말)
    "vitest": (("-u", "--update", "--coverage", "--ui", "--watch", "-w", "watch", "dev", "bench", "--outputFile",
                "init", "list"), ()),
    "jest": (("-u", "--updateSnapshot", "--coverage", "--watch", "--watchAll", "--outputFile", "--init"), ()),
    "svelte-check": (("--watch", "-w"), ()),
    "tsc": (("--watch", "-w", "--build", "-b", "--init"), ("--noEmit", "-noEmit")),
    "vue-tsc": (("--watch", "-w", "--build", "-b"), ("--noEmit", "-noEmit")),
    "eslint": (("--fix", "--fix-type", "-o", "--output-file", "--init"), ()),
    "prettier": (("--write", "-w"), ("--check", "-c", "--list-different", "-l")),
    "stylelint": (("--fix", "-o", "--output-file"), ()),
    "biome": (("--write", "--apply", "--apply-unsafe", "--fix", "--unsafe", "init", "migrate"), ("check", "lint", "ci")),
}
# what a package.json script may do around its checks: files only the copy there keeps
# package.json 스크립트가 검사 앞뒤로 해도 되는 것: 거기 사본에만 남는 파일
CHECK_PREP = (["svelte-kit", "sync"],)


def checker(words, cwd, root, seen=()):
    """The check a command runs (its tool's name) when all it does is read the project and print, else None.
    Wrappers (env, timeout), npx, npm exec, node_modules/.bin and package.json scripts made only of checks are
    followed: `npm run check` is svelte-check when its script is `svelte-kit sync && svelte-check`.
    명령이 프로젝트를 읽고 출력만 하는 검사면 그 도구 이름, 아니면 None. 감싸는 말 (env, timeout), npx, npm exec,
    node_modules/.bin, 검사로만 된 package.json 스크립트를 따라간다."""
    w = unwrapped(words)
    if not w or len(seen) > 4:
        return None
    body = package_script(w, cwd, root) if root else None
    if body is not None:
        # what follows the script's name (npm test -- -u) goes to its last command / 스크립트 이름 뒤의 말은 마지막 명령으로
        name = [x for x in w[1:] if not x.startswith("-")]
        name = name[1] if name[:1] in (["run"], ["run-script"]) and len(name) > 1 else name[0]
        extra = [x for x in w[w.index(name) + 1:] if x != "--"] if name in w else []
        if re.search(r"[|<>`$(){}]|(?<!&)&(?!&)", body):
            return None
        parts = [x for x in re.split(r"&&|;", body) if x.strip()]
        found = None
        for i, part in enumerate(parts):
            pw = _words(part) + (extra if i == len(parts) - 1 else [])
            if pw in CHECK_PREP:
                continue
            c = checker(pw, cwd, root, seen + (body,))
            if not c:
                return None
            found = found or c
        return found
    if w[0] in ("npx", "bunx") or w[:2] in (["npm", "exec"], ["pnpm", "exec"], ["pnpm", "dlx"], ["yarn", "exec"],
                                             ["yarn", "dlx"], ["bun", "x"]):
        w = w[1:] if w[0] in ("npx", "bunx") else w[2:]
        while w and w[0].startswith("-"):
            w = w[1:]   # npx --yes, npm exec -- / npx --yes, npm exec --
    elif w[0] in ("pnpm", "yarn") and len(w) > 1:
        w = w[1:]       # pnpm vitest (no script of that name) / 그 이름의 스크립트가 없는 pnpm vitest
    if not w:
        return None
    tool = os.path.basename(w[0])
    rule = CHECKS.get(tool)
    if not rule or (os.sep in w[0] and os.path.basename(os.path.dirname(w[0])) != ".bin"):
        return None
    bad, need = rule
    args = w[1:]
    if any(a == b or a.startswith(b + "=") or (b.startswith("--") and a.startswith(b + ".")) for a in args
           for b in bad):
        return None
    if need and not any(a in need or a.split("=")[0] in need for a in args):
        return None
    return tool


def check_line(cmd, cwd, root):
    """The check one pipeline runs (its first command; what it feeds, like tail or grep, goes along), else None.
    파이프라인 하나가 돌리는 검사 (첫 명령. tail, grep 처럼 그것이 먹이는 것은 함께 간다). 아니면 None."""
    parts = [p for p in _simple_parts(cmd)]
    if not parts or re.search(r"(^|[^<])<(?!\()|`|\$\(", _masked(cmd)):
        return None
    return checker(_words(parts[0]), cwd, root)


def first_stage(cmd):
    """(its first command, the rest from the | on) of a pipeline, or (cmd, "") when nothing is piped: the check is the
    first command, and what it feeds (tail, grep) decides the line's exit code, not whether the check passed.
    파이프라인의 (첫 명령, | 부터 나머지). 파이프가 없으면 (cmd, ""). 검사는 첫 명령이고, 그것이 먹이는 것 (tail, grep)
    이 줄의 종료 코드를 정한다. 검사가 통과했는지는 아니다."""
    m = _masked(cmd)
    if "||" in m:
        return cmd, ""
    for i, ch in enumerate(m):
        if ch == "|" and m[i - 1:i] != ">":
            return cmd[:i].rstrip(), cmd[i:]
    return cmd, ""


# checks that failed on a worker and passed here, by project: they run here for a while
# 일꾼에서 실패하고 여기서 통과한 검사 (프로젝트별): 한동안 여기서 돈다
DIFFERS = os.path.join(DATA, "differs.json")
DIFFERS_DAYS = 7


def mark_differs(root, tool):
    d = read_json(DIFFERS, {}) or {}
    d.setdefault(project_id(root), {})[tool] = time.time()
    try:
        write_json(DIFFERS, d)
    except OSError:
        pass


def differs(root, tool):
    """True when this project's check (its tool) failed on a worker and passed here in the last DIFFERS_DAYS: what
    the copy lacks (git, a file, a tool) makes it fail there, so it runs here.
    이 프로젝트의 검사 (도구) 가 최근 DIFFERS_DAYS 안에 일꾼에서 실패하고 여기서 통과했으면 True: 사본에 없는 것 (git,
    파일, 도구) 때문에 거기서 실패한다. 그래서 여기서 돈다."""
    t = ((read_json(DIFFERS, {}) or {}).get(project_id(root)) or {}).get(tool)
    return isinstance(t, (int, float)) and time.time() - t < DIFFERS_DAYS * 86400


# checks that fail the same way on a worker and here (a project that always has errors): their output there is kept,
# and the same output there next time is taken as it is, not run again here
# 일꾼에서나 여기서나 똑같이 실패하는 검사 (늘 오류가 있는 프로젝트): 거기 출력을 기억해 두고, 다음에 같은 출력이
# 나오면 여기서 다시 돌리지 않고 그대로 쓴다
SAMEFAIL = os.path.join(DATA, "samefail.json")
SAMEFAIL_DAYS = 3


def fail_print(out):
    """A fingerprint of a failed check's output without its times and colours.
    실패한 검사 출력의 지문 (시간과 색은 뺀다)."""
    import hashlib
    t = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
    t = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", t)
    t = re.sub(r"\d+(\.\d+)?\s*(ms|s|sec|secs|seconds|m|min)\b", "T", t)
    t = re.sub(r"\d{1,2}:\d{2}(:\d{2})?(\.\d+)?", "T", t)
    return hashlib.sha1(t.encode()).hexdigest()


def mark_samefail(root, tool, rc, fp):
    d = read_json(SAMEFAIL, {}) or {}
    d.setdefault(project_id(root), {})[tool] = {"rc": rc, "fp": fp, "at": time.time()}
    try:
        write_json(SAMEFAIL, d)
    except OSError:
        pass


def samefail(root, tool, rc, fp):
    """True when this check failed here with the same exit code and output as the worker's, lately.
    이 검사가 최근 여기서도 일꾼과 같은 종료 코드와 출력으로 실패했으면 True."""
    e = ((read_json(SAMEFAIL, {}) or {}).get(project_id(root)) or {}).get(tool)
    return isinstance(e, dict) and e.get("rc") == rc and e.get("fp") == fp and \
        time.time() - (e.get("at") or 0) < SAMEFAIL_DAYS * 86400


# this Mac's idle cores, kept by the scheduler from its own measurements every 2 s / 이 Mac 의 노는 코어.
# 배정 담당이 2초마다 잰 값으로 적어 둔다
CPU = os.path.join(DATA, "cpu.json")


def free_cores():
    """Cores of this Mac idle over the last seconds, or None when the scheduler has not measured lately.
    최근 몇 초 동안 노는 이 Mac 의 코어 수. 배정 담당이 최근에 재지 않았으면 None."""
    test = os.environ.get("HIVEMUX_SWARM_TEST_FREE")
    if test:
        return float(test)
    d = read_json(CPU, None) or {}
    if not isinstance(d.get("t"), (int, float)) or time.time() - d["t"] > 30 or d.get("busy") is None:
        return None
    return max(0.0, float(d.get("cores") or os.cpu_count() or 1) - float(d["busy"]))


def busy_here():
    """Why a check goes to a worker now: this Mac has fewer idle cores than a third of them (4 at least), as a test
    run or a type check would want. None when it has room, or nobody measured.
    지금 검사가 일꾼으로 가는 이유: 이 Mac 의 노는 코어가 전체의 3분의 1 (적어도 4개) 보다 적다. 테스트나 타입 검사가
    쓸 만큼이 없다. 여유가 있거나 잰 값이 없으면 None."""
    free = free_cores()
    if free is None:
        return None
    d = read_json(CPU, None) or {}
    tight = os.environ.get("HIVEMUX_SWARM_TEST_TIGHT") or d.get("tight_text") or d.get("tight")
    if tight:
        return _("this Mac is short of memory (%s)", tight)
    want = max(4.0, (os.cpu_count() or 8) / 3.0)
    if free >= want:
        return None
    return _("this Mac has %.0f idle cores", free)


# lines the hook left here to time (by the Bash call's id): what they were, for the history
# 훅이 시간을 재려고 여기 남긴 줄 (Bash 호출의 id 로): 무엇이었는지. 실행 기록용
TOOK = os.path.join(DATA, "took")


def time_here(call, root, cmd):
    """Remember a line left here by its Bash call's id, so the hook after it keeps how long it took.
    여기 남긴 줄을 Bash 호출의 id 로 적어 둔다. 그 뒤의 훅이 걸린 시간을 남기게."""
    if not call or not re.match(r"^[\w-]+$", call) or not took_hooked():
        return
    try:
        os.makedirs(TOOK, exist_ok=True)
        with open(os.path.join(TOOK, call), "w") as f:
            json.dump({"project": project_id(root), "key": cmd_key(cmd), "cmd": cmd[:200], "t": time.time()}, f)
    except OSError:
        pass


_TOOK_HOOKED = []


def took_hooked():
    """Whether Claude Code runs swarm's hooks after a Bash call (hook install puts them in), which read the marks.
    Claude Code 가 Bash 호출 뒤에 swarm 의 훅을 돌리는지 (hook install 이 넣는다). 그 훅이 표시를 읽는다."""
    if not _TOOK_HOOKED:
        s = read_settings(user_settings_path()) or {}
        hooks = s.get("hooks", {}) or {}
        _TOOK_HOOKED.append(all(any("hivemux-swarm-took" in h.get("command", "") for e in hooks.get(ev, []) or []
                                    for h in e.get("hooks", []) or [])
                                for ev in ("PostToolUse", "PostToolUseFailure")))
    return _TOOK_HOOKED[0]


def keep_took(data):
    """After a Bash call (PostToolUse or PostToolUseFailure): the time a line the hook left here took, into the
    history as this Mac's run; an interrupted one is not a time. / Bash 호출 뒤: 훅이 여기 남긴 줄이 걸린 시간을 이 Mac
    의 실행으로 기록에 넣는다. 끊긴 것은 시간이 아니다."""
    call = str(data.get("tool_use_id") or "")
    if not re.match(r"^[\w-]+$", call):
        return False
    path = os.path.join(TOOK, call)
    try:
        with open(path) as f:
            m = json.load(f)
        os.unlink(path)
    except (OSError, ValueError):
        return False
    secs = data.get("duration_ms")
    secs = secs / 1000.0 if isinstance(secs, (int, float)) else time.time() - m.get("t", time.time())
    code = 0
    if data.get("hook_event_name") == "PostToolUseFailure":
        if data.get("is_interrupt"):
            return False
        mm = re.match(r"\s*Exit code (\d+)", str(data.get("error") or ""))
        code = int(mm.group(1)) if mm else 1
    try:
        import sqlite3
        db = sqlite3.connect(HISTORY, timeout=2)
        # cpu -1: not measured, so an estimate leaves it out / cpu -1: 재지 않았다. 추정에서 뺀다
        c = db.execute("insert into runs values (?,?,?,?,?,?,?,?,?)",
                       (m["project"], m["key"], MASTER_NAME, secs, -1, 0, 0, code, time.time()))
        try:
            db.execute("insert or replace into said values (?,?)", (c.lastrowid, m.get("cmd")))
        except sqlite3.Error:
            pass
        db.commit()
        db.close()
    except Exception:
        return False
    try:
        for f in os.listdir(TOOK):   # marks of calls that never ended / 끝나지 않은 호출의 표시
            q = os.path.join(TOOK, f)
            if time.time() - os.path.getmtime(q) > 86400:
                os.unlink(q)
    except OSError:
        pass
    return True


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def without_heredocs(cmd):
    """The line with the bodies of its here-documents taken out: what they hold is input, not commands.
    줄에서 here-document 의 본문을 뺀 것: 그 안은 입력이지 명령이 아니다."""
    lines, out, end = cmd.split("\n"), [], []
    for ln in lines:
        if end:
            if ln.strip() == end[0] or (ln.lstrip("\t") == end[0]):
                end.pop(0)
            continue
        out.append(ln)
        end = [m.group(2) for m in HEREDOC.finditer(_unquoted(ln))] or [m.group(2) for m in HEREDOC.finditer(ln)]
    return "\n".join(out)


OPENS = {"for", "while", "until", "if", "case", "select", "function", "{"}
CLOSES = {"done", "fi", "esac", "}"}


def _segments(cmd, opens=None):
    """The simple lists of a line in order, as (start, end, ends_with, depth): ends_with is ; newline && || & ) or
    "" at the end; depth counts the ( it is in. Quotes, comments and here-document bodies are not split. None when
    the line does not close (an open quote, case patterns). opens, a list, gets for each one where the ( it is in
    starts (None at depth 0).
    줄의 단순 목록들을 순서대로 (시작, 끝, 끝난 기호, 깊이). 따옴표, 주석, here-document 본문은 나누지 않는다. 줄이 닫히지
    않으면 (열린 따옴표, case 패턴) None."""
    n, i, starts, out, docs, paren = len(cmd), 0, [0], [], [], [None]

    def cut(b, sep):
        out.append((starts[-1], b, sep, len(starts) - 1))
        if opens is not None:
            opens.append(paren[-1])

    while i < n:
        c = cmd[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                return None
            i = j + 1
            continue
        if c == '"' or c == "`":
            j = i + 1
            while j < n and cmd[j] != c:
                j += 2 if cmd[j] == "\\" else 1
            if j >= n:
                return None
            i = j + 1
            continue
        if c == "#" and (i == 0 or cmd[i - 1] in " \t\n;&|("):
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        if cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            m = re.match(r"<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1", cmd[i:])
            if m:
                docs.append(m.group(2))
                i += m.end()
                continue
        if c == "(":
            starts.append(i + 1)
            paren.append(i)
        elif c == ")":
            if len(starts) < 2:
                return None   # case patterns / case 의 패턴
            cut(i, ")")
            starts.pop()
            paren.pop()
        elif c == "\n":
            cut(i, "\n")
            i += 1
            while docs:
                # here-document bodies: input, not commands / here-document 본문은 입력
                end = docs.pop(0)
                while i < n:
                    j = cmd.find("\n", i)
                    ln = cmd[i:] if j < 0 else cmd[i:j]
                    i = n if j < 0 else j + 1
                    if ln.strip() == end:
                        break
            starts[-1] = i
            continue
        elif cmd.startswith("&&", i) or cmd.startswith("||", i):
            cut(i, cmd[i:i + 2])
            i += 2
            starts[-1] = i
            continue
        elif c == ";":
            if cmd.startswith(";;", i):
                return None
            cut(i, ";")
            i += 1
            starts[-1] = i
            continue
        elif c == "&" and cmd[i - 1:i] not in (">", "<", "|") and cmd[i + 1:i + 2] != ">":
            cut(i, "&")
            i += 1
            starts[-1] = i
            continue
        i += 1
    if len(starts) != 1 or docs:
        return None
    cut(n, "")
    return out


def background_items(cmd):
    """The commands a line sends to the background with a trailing & (also inside ( ... ), as in (nohup x &)), as
    (start, end) spans of the line (redirects included, the & not), when the line is plain enough to be sure: none
    inside a loop, an if or { }. None when not sure; [] when there are none.
    줄이 끝의 & 로 뒤에 보내는 명령들 (( ... ) 안의 것도, (nohup x &) 처럼) 의 (시작, 끝) 위치 (출력 돌리기 포함, & 는
    빼고). 확실할 만큼 단순한 줄일 때만: 반복, if, { } 안의 것은 없어야 한다. 확실하지 않으면 None, 없으면 []."""
    segs = _segments(cmd)
    if segs is None:
        return None
    nest, items = 0, []
    for a, b, sep, _d in segs:
        text = cmd[a:b]
        w = text.strip().split(None, 1)
        w = w[0] if w else ""
        if w in OPENS or w.startswith(("function", "{")):
            nest += 1
        if w in CLOSES:
            nest -= 1
        if sep == "&":
            if nest != 0 or w in CLOSES or w in OPENS or not w:
                return None
            items.append((a + len(text) - len(text.lstrip()), a + len(text.rstrip())))
    if nest != 0:
        return None
    # one that holds another runs it in the background itself: only the inner one / 다른 것을 품은 것은 그것을 스스로
    # 뒤에서 돌린다: 안의 것만
    return sorted(x for x in items if not any(y != x and x[0] <= y[0] and y[1] <= x[1] for y in items))


def moves_to(cmd, cwd):
    """The first cd of the line itself (not in ( ... ) or the background): (the folder it moves to, the rest of the
    line after it); (None, None) when the folder is not plain (a variable, a command); None when there is none.
    줄 자신의 첫 cd (( ... ) 나 뒤의 것이 아닌): (옮겨 가는 폴더, 그 뒤의 줄). 폴더가 단순하지 않으면 (변수, 명령)
    (None, None), 없으면 None."""
    segs = _segments(cmd)
    if segs is None:
        return (None, None) if changes_folder(cmd) else None
    for k, (a, b, sep, depth) in enumerate(segs):
        if depth or sep == "&":
            continue
        w = _words(cmd[a:b])
        w = w[1:] if w[:1] == ["{"] else w
        if not w or w[0] not in ("cd", "pushd", "popd"):
            continue
        to = [x for x in w[1:] if not x.startswith("-")]
        raw = cmd[a:b]
        if w[0] != "cd" or len(to) != 1 or re.search(r"[$`*?]", raw):
            return None, None
        rest = cmd[segs[k + 1][0]:] if k + 1 < len(segs) else ""
        return os.path.normpath(os.path.join(cwd, os.path.expanduser(to[0]))), rest
    return None


def set_before(cmd, item):
    """The shell variables a part of the line uses that the line sets itself, as [(name, "NAME=value")]: a part sent
    to a worker takes them along, and is judged with their values.
    줄의 한 부분이 쓰는, 줄이 스스로 정한 셸 변수들 [(이름, "NAME=값")]. 일꾼에 보내는 부분이 들고 가고, 그 값으로
    따진다."""
    out = []
    for name in dict.fromkeys(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", item)):
        m = None
        for m in re.finditer(r"(?:^|[;\s&|(])(?:export\s+)?%s=('[^']*'|\"[^\"]*\"|[^\s;&|)]*)" % name, cmd):
            pass
        if m:
            out.append((name, "%s=%s" % (name, m.group(1))))
    return out


def truncated_targets(cmd):
    """The files a line empties as it starts them (> file, &> file, tee file; not >> or tee -a), as written, up to
    its first cd. / 줄이 시작하며 비우는 파일들 (> 파일, &> 파일, tee 파일. >> 나 tee -a 는 아니다). 적힌 그대로, 첫 cd 까지."""
    out = []
    for part in _simple_parts(without_heredocs(cmd)):
        w = _words(part)
        w0 = w[0].lstrip("(") if w else ""
        if w0 in ("cd", "pushd", "popd"):
            break
        for m in re.finditer(r"(?<![>&\d])(?:&>|\d?>\|?)(?![>&])\s*([^\s;&|<>()'\"]+)", part):
            out.append(m.group(1))
        if w0 == "tee" and not any(x.startswith("-") and "a" in x for x in w[1:]):
            out += [x for x in w[1:] if not x.startswith("-")]
    return [t for t in dict.fromkeys(out) if not t.startswith("/dev/") and "$" not in t and "`" not in t]


def written_files(cmd, cwd, root):
    """The files inside root a line writes by name (> file, >> file, tee file), relative to root, in order.
    줄이 이름으로 쓰는 root 안의 파일들 (> 파일, >> 파일, tee 파일). root 기준 상대 경로, 순서대로."""
    top = os.path.realpath(root)
    base, out = cwd, []

    def add(t):
        if not t or t.startswith(("/dev/", "$")) or "$" in t:
            return
        p = os.path.normpath(os.path.join(base, os.path.expanduser(t)))
        rp = os.path.realpath(p)
        if rp.startswith(top + "/"):
            rel = os.path.relpath(rp, top)
            if rel not in out:
                out.append(rel)

    for part in _simple_parts(without_heredocs(cmd)):
        w = _words(part)
        w0 = w[0].lstrip("(") if w else ""
        if w0 == "cd" and len(w) > 1 and not w[-1].startswith("-") and "$" not in w[-1]:
            base = os.path.normpath(os.path.join(base, os.path.expanduser(w[-1])))
            continue
        for m in re.finditer(r"(?:&>>?|\d*>>?)(?!&)\|?\s*([^\s;&|<>()'\"]+)", part):
            add(m.group(1))
        if w0 == "tee":
            for x in w[1:]:
                if not x.startswith("-"):
                    add(x)
    return out[:20]


ENV_NAMES = re.compile(r"""process\.env\.([A-Za-z_]\w*)|process\.env\[['"](\w+)['"]\]|"""
                       r"""os\.environ(?:\.get\(|\[)\s*['"](\w+)['"]|os\.getenv\(\s*['"](\w+)['"]""")


def judge(cmd, cwd, root, project_settings=None, hints=None, depth=0, env=None, force=False, same=None):
    """For a line no pattern names: None (light, or nothing tells), {"stay": why} (heavy, but it cannot go yet), or
    {"why", "tools", "files", "ports"}: heavy, with what a worker needs: tools (chrome, ffmpeg), files swarm does not
    send by itself (scripts under .hivemux/ or git-ignored, relative to root) and ports of this Mac it talks to.
    hints: Claude's Bash input (timeout). A pattern the project removes keeps a line here.
    패턴에 없는 줄: None (가볍거나 알 수 없다), {"stay": 이유} (무겁지만 아직 나갈 수 없다), 또는 {"why", "tools",
    "files", "ports"}: 무겁고, 일꾼에 필요한 것: 도구, swarm 이 스스로 보내지 않는 파일 (.hivemux/ 아래나 git 이 무시하는
    스크립트, root 기준), 말을 거는 이 Mac 의 포트. hints: Claude 의 Bash 입력 (timeout)."""
    if not root:
        return None
    send, remove = command_patterns(project_settings)
    why, tools, files, texts, stay = [], [], [], {}, None
    cmd = without_heredocs(cmd)
    for part in _simple_parts(cmd):
        if any(matches(r, part) for r in remove):
            return None
        w = _words(part)
        if not w:
            continue
        body = package_script(w, cwd, root) if depth < 2 else None
        if body:
            # only a body of short tests and checks, or of scripts judged heavy: a build there would leave its
            # outputs on a worker unknown as the build home, a dev server would get no ports, a deploy would go
            # 짧은 테스트·검사나 무겁다고 판단한 스크립트로만 된 본문: 빌드는 빌드 집으로 알려지지 않은 채 산출물을
            # 일꾼에 두고, 개발 서버는 포트를 받지 못하고, 배포가 나간다
            pats = [x for x in _simple_parts(body) if (_words(x) or [""])[0] not in SKIP_WORDS]
            named = [x for x in pats if any(matches(p, x) for p in send)]
            if named and len(named) == len(pats) and all(
                    kind_of(x, project_settings) == "short" and not is_build(x, project_settings)
                    and not docker_line(x) for x in named):
                why.append("`%s` runs `%s`" % (" ".join(w[:3]), body[:60]))
                continue
            if named:
                return None
            sub = judge(body, cwd, root, project_settings, None, depth + 1, same=same)
            if sub and sub.get("stay"):
                return sub
            if sub and all(script_of(_words(x), cwd, root) for x in pats):
                why.append("`%s`: %s" % (" ".join(w[:3]), sub["why"]))
                tools += sub["tools"]
                files += sub["files"]
                texts.update(sub.get("_texts") or {})
            continue
        script = script_of(w, cwd, root)
        if not script:
            continue
        got = script_texts(script, root)
        texts.update(got)
        for _pat, said, tool, cannot in SCRIPT_MARKS:
            if any(_pat.search(t) for t in got.values()):
                if cannot:
                    stay = _(cannot)
                why.append("%s %s" % (os.path.basename(script), said))
                if tool:
                    tools.append(tool)
        top = os.path.realpath(root).rstrip("/") + "/"
        rels = [p[len(top):] for p in got if p.startswith(top)]
        loose = [r for r in rels if r.startswith(NEVER_SEND_PATHS)]
        rest = [r for r in rels if r not in loose]
        if rest:
            try:
                r = subprocess.run(["git", "-C", root, "check-ignore", "--stdin", "-z"], input="\0".join(rest).encode(),
                                   capture_output=True, timeout=5)
                loose += [x for x in r.stdout.decode().split("\0") if x]
            except (OSError, subprocess.TimeoutExpired):
                pass
        files += loose
    if not why and depth == 0:
        t = (hints or {}).get("timeout")
        if isinstance(t, (int, float)) and t >= LONG_TIMEOUT_MS and texts:
            why.append("Claude gave it %d minutes" % (t // 60000))
        lw = learned(root, cmd)
        if lw == "heavy" and (texts or any(package_script(_words(p), cwd, root) for p in _simple_parts(cmd))):
            why.append("it was heavy the last times")
    if not why and force and texts:
        why.append("sent")   # run: what a line sent out needs / run: 내보낸 줄에 필요한 것
    if not why:
        return None
    if stay:
        return {"stay": stay}
    if depth == 0 and not force and learned(root, cmd) == "light":
        return None
    # what a worker would not have / 일꾼에 없을 것
    ports = []
    # and the variables the scripts read, set earlier on the line or in the shell (API=http://localhost:8982)
    # 그리고 스크립트가 읽는 변수. 줄 앞이나 셸에서 정한 것 (API=http://localhost:8982)
    names = {n for t in texts.values() for m in ENV_NAMES.finditer(t) for n in m.groups() if n}
    vals = [str((env or {}).get(n) or "") for n in sorted(names)]
    for src in [cmd] + list(texts.values()) + vals:
        for m in LOCAL_PORT.finditer(src):
            p = int(m.group(1))
            if p not in ports and 0 < p < 65536 and _listening(p):
                ports.append(p)
    for t in texts.values():
        for tool in tools_named(t):
            if tool not in tools:
                tools.append(tool)   # /opt/homebrew/bin/mise in a script: mise there / 스크립트의 mise 경로: 거기 mise
        for m in SCRIPT_APP.finditer(t):
            tool = next((k for k, v in APP_TOOLS.items() if v[0] == m.group(1)), None)
            if not tool:
                return {"stay": _("it starts %s, which swarm cannot install on a worker", m.group(1))}
            if tool not in tools:
                tools.append(tool)
        m = next((x for x in SCRIPT_PATH.finditer(t) if _outside(x.group(1), same)), None)
        if m:
            return {"stay": _("its script names a path on this Mac (%s)", m.group(1)[:60])}
    out = {"why": "; ".join(dict.fromkeys(why)), "tools": list(dict.fromkeys(tools)),
           "files": sorted(set(files)), "ports": ports}
    if depth:
        out["_texts"] = texts
    return out


# ------------------------------------------------------------------ folders given to a worker / 일꾼에 맡긴 폴더
# `hivemux swarm assign` gives a project folder to one worker: every line run there goes to it, unless it can only
# run on this Mac (git, logins, this Mac's own sessions, paths outside the folder). Nothing is guessed about weight:
# the copy matches before each run and what a line writes comes back, so where it runs does not change what it does.
# `hivemux swarm assign` 은 프로젝트 폴더를 일꾼 하나에 맡긴다: 거기서 도는 줄은 모두 그리로 간다. 이 Mac 에서만 돌 수
# 있는 줄 (git, 로그인, 이 Mac 의 세션, 폴더 밖 경로) 만 남는다. 무게는 짐작하지 않는다: 실행마다 사본을 맞추고 줄이
# 쓴 것은 돌아오므로, 어디서 돌든 하는 일은 같다.
ASSIGN = os.path.join(DATA, "assign.json")
# commands that use this Mac's logins, keys or tools / 이 Mac 의 로그인, 열쇠, 도구를 쓰는 명령
HERE_TOOLS = {"git", "gh", "glab", "ssh", "scp", "sftp", "rsync", "sudo", "brew", "claude", "vercel", "netlify",
              "firebase", "fly", "flyctl", "heroku", "aws", "gcloud", "gsutil", "az", "eas", "fastlane", "terraform",
              "pulumi", "kubectl", "helm", "op", "security", "mise", "asdf", "nvm", "code", "cursor", "zed", "subl"}
# subcommands that log in or publish / 로그인하거나 내보내는 하위 명령
HERE_SUBS = {("npm", "publish"), ("npm", "login"), ("npm", "adduser"), ("npm", "whoami"), ("npm", "token"),
             ("npm", "deprecate"), ("npm", "owner"), ("npm", "dist-tag"), ("pnpm", "publish"), ("pnpm", "login"),
             ("yarn", "publish"), ("yarn", "npm"), ("bun", "publish"), ("cargo", "publish"), ("cargo", "login"),
             ("gem", "push"), ("twine", "upload"), ("poetry", "publish"), ("uv", "publish"),
             ("wrangler", "deploy"), ("wrangler", "publish"), ("wrangler", "login"), ("wrangler", "logout"),
             ("wrangler", "whoami"), ("wrangler", "secret"), ("wrangler", "versions"), ("wrangler", "deployments"),
             ("wrangler", "rollback"), ("wrangler", "tail"), ("wrangler", "pages")}
ASSIGN_FILES_MAX = 48             # ignored files a line may take along / 줄이 들고 갈 수 있는 무시된 파일 수
ASSIGN_FILE_BYTES = 4 << 20
_VAR = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_REDIR_TO = re.compile(r"(?:&>>?|\d*>>?)(?!&)\|?\s*([^\s;&|<>()]+)")


# shell tools that look at or move files: a line of only these runs here, where the files are, at once; any other
# program goes to the folder's worker / 파일을 보거나 옮기는 셸 도구: 이것만으로 된 줄은 파일이 있는 여기서 바로 돈다.
# 그 밖의 프로그램은 폴더의 일꾼으로
LIGHT_TOOLS = {"cat", "grep", "egrep", "fgrep", "rg", "sed", "awk", "head", "tail", "ls", "wc", "echo", "printf",
               "cut", "sort", "uniq", "tr", "find", "fd", "date", "sleep", "test", "[", "[[", "true", "false", "mkdir",
               "cp", "mv", "rm", "rmdir", "ln", "touch", "diff", "cmp", "stat", "file", "du", "df", "which", "command",
               "type", "jq", "yq", "tee", "basename", "dirname", "realpath", "readlink", "pwd", "export", "set",
               "unset", "uptime", "pgrep", "ps", "column", "nl", "rev", "od", "xxd", "hexdump", "base64", "shasum",
               "md5", "sha256sum", "md5sum", "less", "more", "tree", "chmod", "paste", "join", "comm", "fold", "fmt",
               "expand", "seq", "yes", "read", "local", "return", "exit", "shift", "break", "continue", ":", "done", "fi",
               "esac", "}", "wait", "trap", "source", ".", "printenv", "hostname", "whoami", "id", "uname", "sw_vers", "sysctl", "vm_stat",
               "top", "iostat", "nproc", "getconf", "tput", "clear", "history", "alias", "split", "csplit",
               "iconv", "strings", "zip", "unzip", "tar", "gzip", "gunzip", "zcat", "bzip2", "xz", "sips", "mdls",
               "plutil", "xattr", "curl", "wget", "nc", "ping", "dig", "host", "nslookup"}
# runners given code inline (-c, -e, -): small edits and looks, not work / 코드를 바로 받는 실행기: 작은 고치기
INLINE = {"python": ("-c", "-"), "python3": ("-c", "-"), "node": ("-e", "-p", "--eval", "--print"),
          "perl": ("-e", "-pe", "-pi", "-ne", "-i"), "ruby": ("-e",), "osascript": ("-e",)}
RUN_WRAPPERS = {"time", "nice", "nohup", "command", "exec", "builtin"}
# words that open a part of a compound command; the command follows them / 복합 명령의 앞말. 명령은 그 뒤에
SHELL_LEAD = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "time"}


def light_line(cmd):
    """A line of only shell tools that look at or move files, and inline snippets (python3 - <<EOF, node -e):
    it runs here. / 파일을 보거나 옮기는 셸 도구와 바로 준 코드만으로 된 줄: 여기서 돈다."""
    body = without_heredocs(cmd)
    # sh -c '...': what it is given / sh -c '...': 받은 것
    for m in re.finditer(r"\b(?:ba|z)?sh\s+-c\s+('[^']*'|\"[^\"]*\")", body):
        try:
            inner = shlex.split(m.group(1))[0]
        except (ValueError, IndexError):
            return False   # quotes it cannot read: not known to be light / 읽을 수 없는 따옴표: 가볍다고 알 수 없다
        if not light_line(inner):
            return False
    body = re.sub(r"\b(?:ba|z)?sh\s+-c\s+('[^']*'|\"[^\"]*\")", "true", body)
    # commands inside $( ) and backquotes count as commands of the line / $( ) 와 ` ` 안도 줄의 명령
    for part in _simple_parts(_unquoted(body).replace("$(", "; ").replace("`", "; ")):
        w = _words(part)
        if w and w[0] in ("for", "case", "select"):
            continue   # its header: words, not a command / 머리: 낱말이지 명령이 아니다
        while w and w[0] in SHELL_LEAD:
            w = w[1:]
        # (A=1 node x): the subshell's own words, after the variables it sets / (A=1 node x): 정하는 변수 뒤의 말
        if w and w[0][:1] in "({":
            w = ([w[0].lstrip("({")] if w[0].lstrip("({") else []) + w[1:]
        while w and re.match(r"^[A-Za-z_]\w*=", w[0]):
            w = w[1:]
        fed = False   # xargs adds words to what it runs / xargs 는 돌리는 것에 낱말을 더한다
        while w and (w[0] in RUN_WRAPPERS or w[0] in ("timeout", "env", "xargs")):
            fed = fed or w[0] == "xargs"
            # what they run comes after their options (env's VAR=x, xargs' -n 1) / 옵션 뒤의 것을 돌린다
            first, w = w[0], (w[2:] if w[0] == "timeout" and len(w) > 1 else w[1:])
            while w and (w[0].startswith("-") or (first == "env" and "=" in w[0])):
                w = w[2:] if first == "xargs" and w[0] in ("-n", "-I", "-P", "-L", "-s", "-E", "-J") else w[1:]
        if not w:
            continue
        if w[0] == "find" and any(x in ("-exec", "-execdir", "-ok") for x in w):
            k = next(i for i, x in enumerate(w) if x in ("-exec", "-execdir", "-ok"))
            if not light_line(" ".join(shlex.quote(x) for x in w[k + 1:] if x not in (";", "{}", "+", "\\;"))):
                return False
            continue
        w0 = w[0].lstrip("({!").rstrip(")}")
        if not w0 or w0 in LIGHT_TOOLS or re.match(r"^[A-Za-z_]\w*=", w0) or w0.startswith(("$((", "((")):
            continue
        base = os.path.basename(w0)
        if base in INLINE and ((len(w) == 1 and not fed) or (len(w) > 1 and w[1] in INLINE[base])):
            continue
        return False
    return True


class lock_file:
    """with lock_file(path): one process at a time / 한 번에 한 프로세스"""

    def __init__(self, path):
        self.path, self.f = path, None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def assignments():
    a = read_json(ASSIGN, {})
    return a if isinstance(a, dict) else {}


def assigned(root):
    """{"node", "ready"} when root is given to a worker (or to "master": kept here), else None.
    root 이 일꾼에 맡겨졌으면 (또는 "master": 여기 고정) {"node", "ready"}, 아니면 None."""
    a = assignments().get(os.path.realpath(root)) if root else None
    return a if isinstance(a, dict) and a.get("node") else None


def set_assigned(root, node, ready=False, auto=False):
    with lock_file(ASSIGN + ".lock"):
        a = assignments()
        root = os.path.realpath(root)
        if node:
            a[root] = {"node": node, "ready": bool(ready), "t": time.time(), "auto": bool(auto)}
        else:
            a.pop(root, None)
        write_json(ASSIGN, a)


# what a folder of source has at its top besides git: a package's or a build's own file
# git 말고 소스 폴더가 맨 위에 갖는 것: 패키지나 빌드의 파일
SOURCE_FILES = ("package.json", "pyproject.toml", "setup.py", "requirements.txt", "Cargo.toml", "go.mod",
                "Package.swift", "build.gradle", "build.gradle.kts", "pom.xml", "Gemfile", "CMakeLists.txt",
                "Makefile", "deno.json", "composer.json", "mix.exs", "pubspec.yaml")


def source_folder(root):
    """Whether root is a folder of source: in a git checkout, or with a package's or a build's file at its top (an
    Xcode project too). A workspace of notes, media and scripts is not: swarm does not give it a worker by itself.
    root 가 소스 폴더인지: git 체크아웃 안이거나, 맨 위에 패키지나 빌드의 파일 (Xcode 프로젝트도) 이 있다. 메모, 영상,
    스크립트가 섞인 작업 공간은 아니다: swarm 이 스스로 일꾼에 맡기지 않는다."""
    if in_git(root):
        return True
    try:
        names = os.listdir(root)
    except OSError:
        return False
    return any(n in SOURCE_FILES or n.endswith((".xcodeproj", ".xcworkspace")) for n in names)


def want_auto(root):
    """True when root, a folder of source (source_folder), has no worker yet and swarm should pick one by itself now
    (not tried in the last retry_s).
    Marks the try. / root 에 아직 일꾼이 없고 지금 스스로 고를 때 True (retry_s 안에 해 보지 않았으면). 시도를 적는다."""
    conf = load_config()
    if not conf["assign"].get("auto") or not conf["worker"] or assigned(root) or not source_folder(root):
        return False
    path = os.path.join(DATA, "assign-tried.json")
    with lock_file(path + ".lock"):
        tried = read_json(path, {}) or {}
        root = os.path.realpath(root)
        if time.time() - float(tried.get(root) or 0) < float(conf["assign"].get("retry_s") or 120):
            return False
        tried[root] = time.time()
        write_json(path, tried)
    return True


def lead_cds(cmd, cwd):
    """A line that starts with `cd DIR &&` (or `;`, or a new line; one or more): (the cds, the rest, the folder they lead to),
    when the rest is plain to hand on; else ("", cmd, cwd). / `cd 폴더 &&` 로 시작하는 줄: (cd 들, 나머지, 그 폴더)."""
    s, pre, at = cmd.strip(), "", os.path.realpath(cwd)
    while True:
        m = re.match(r"cd\s+('[^']*'|\"[^\"$`\\]*\"|[^\s;&|<>()$`'\"\\]+)[ \t]*(?:&&|;|\n)\s*", s)
        if not m:
            break
        try:
            d = shlex.split(m.group(1))[0]
        except (ValueError, IndexError):
            break
        nxt = os.path.realpath(os.path.join(at, os.path.expanduser(d)))
        if not os.path.isdir(nxt):
            break
        pre, s, at = pre + m.group(0), s[m.end():], nxt
    return (pre, s, at) if pre and s else ("", cmd, os.path.realpath(cwd))


def _named(cmd):
    """The words of a line that may be paths, with variables set earlier on the line put in: [(word, written to)].
    줄에서 경로일 수 있는 낱말. 줄 앞에서 정한 변수를 넣는다: [(낱말, 쓰는 곳인지)]."""
    out, vars_ = [], {}
    put = lambda x: _VAR.sub(lambda m: vars_.get(m.group(1) or m.group(2), m.group(0)), x)  # noqa: E731
    body = without_heredocs(cmd)
    for part in _simple_parts(body):
        for m in _REDIR_TO.finditer(_unquoted(part)):
            out.append((put(m.group(1)), True))
        part = re.sub(r"(?:&>>?|\d*>>?|<)(?!&)\|?\s*[^\s;&|<>()]+", " ", part)
        try:
            raw = shlex.split(part)
        except ValueError:
            raw = part.split()
        lead = True
        makes = bool(raw) and raw[0] in ("mkdir", "rmdir", "rm", "touch")
        for x in raw:
            if lead and re.match(r"^[A-Za-z_]\w*=", x):
                k, _e, v = x.partition("=")
                vars_[k] = put(v)
                out.append((vars_[k], False))
                continue
            lead = False
            x = put(x)
            if not makes:
                out.append((x.partition("=")[2] if re.match(r"^-{1,2}[\w-]+=", x) else x, False))
        if raw and raw[0] in ("mkdir", "touch", "tee", "cp", "mv"):
            out += [(put(x), True) for x in raw[1:] if not x.startswith("-")]
    return out


# tools whose "dev", "serve" or "preview" is a dev server / "dev", "serve", "preview" 가 개발 서버인 도구
DEV_SERVERS = {"vite", "wrangler", "next", "nuxt", "astro", "remix", "svelte-kit", "webpack", "webpack-dev-server",
               "parcel", "ng", "vue-cli-service", "gatsby", "eleventy", "hugo", "jekyll", "rails", "php", "flask",
               "uvicorn", "firebase", "netlify", "vercel", "expo", "react-scripts", "docusaurus", "storybook"}
SHELL_PATH = re.compile(r"""(?:^|[\s='"`:(])((?:~|\$\{?HOME\b|/(?:Users|Volumes|private|tmp|var|opt|Library)/)[^\s'"`;|&)]*)""",
                        re.M)


def shell_script_of(words, cwd, root):
    """The shell script a command runs (./run.sh, sh run.sh, bash -e run.sh), as a real path inside root, or None.
    명령이 돌리는 셸 스크립트 (root 안의 실제 경로), 아니면 None."""
    w = unwrapped(words)
    if w and w[0] in ("source", "."):
        w = w[1:]
        if not w:
            return None
        w = ["./" + w[0] if "/" not in w[0] else w[0]] + w[1:]
    if w and os.path.basename(w[0]) in ("sh", "bash", "zsh", "dash"):
        w = w[1:]
        while w and w[0].startswith("-") and w[0] not in ("-c",):
            w = w[1:]
        if not w or w[0] == "-c":
            return None
    elif not w or "/" not in w[0]:
        return None
    p = os.path.realpath(os.path.join(cwd, os.path.expanduser(w[0])))
    if not os.path.isfile(p) or not p.startswith(os.path.realpath(root).rstrip("/") + "/"):
        return None
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if b"\0" in head:
        return None   # a program, not a script / 스크립트가 아니라 프로그램
    first = head.split(b"\n", 1)[0]
    if first.startswith(b"#!") and not re.search(rb"\b(?:ba|z|da)?sh\b", first):
        return None   # another language: script_of reads those it knows / 다른 언어
    return p


def _shell_body(path):
    try:
        with open(path, errors="replace") as f:
            return f.read(256 * 1024)
    except OSError:
        return ""


def changes_folder(cmd):
    """A line that moves its own shell to another folder (not inside a script or ( ... )).
    제 셸을 다른 폴더로 옮기는 줄 (스크립트나 ( ... ) 안이 아니라)."""
    for part in _simple_parts(_unquoted(without_heredocs(cmd.strip()))):
        w = _words(part)
        w = w[1:] if w[:1] == ["{"] else w
        if w and w[0] in ("cd", "pushd", "popd"):
            return True
    return False


def same_path_on(node, root):
    """True when node's copy of root has a link at root's own path: scripts that name it run there unchanged.
    node 의 root 사본이 root 와 같은 경로에 링크를 가졌으면 True: 그 경로를 적은 스크립트가 거기서 그대로 돈다."""
    st = read_json(os.path.join(WORKERS, "%s.json" % node), {}) if node else {}
    return os.path.realpath(root) in ((st or {}).get("same_path") or [])


# a tool's own place, the same on every Mac that has it (Homebrew's bin, mise's shims): a tool a worker gets, not a
# path of this Mac / 도구 자신의 자리. 그 도구가 있는 어느 Mac 에서나 같다 (Homebrew 의 bin, mise 의 shim): 이 Mac 의
# 경로가 아니라 일꾼이 받는 도구
TOOL_BIN = re.compile(r"^(?:/opt/homebrew|/usr/local)/s?bin/([\w.+-]+)$|^%s/\.local/share/mise/shims/([\w.+-]+)$"
                      % re.escape(os.path.expanduser("~")))
# a file scripts take turns by (a lock), shared with whoever runs on this Mac: a copy of it locks out nobody here
# 스크립트들이 차례를 맞추는 파일 (잠금). 이 Mac 에서 도는 것과 함께 쓴다: 그 사본으로는 여기 누구도 막지 못한다
# what a hivemux team's members keep together (notes, board, questions, the run's state): read and written by whoever runs here, so a
# worker's copy would be old or unseen / hivemux 팀원이 함께 두는 것 (메모, 진행 상태): 여기서 도는 이들이 읽고 쓰므로,
# 일꾼의 사본은 낡거나 보이지 않는다
SHARED_PATHS = (".hivemux/",)
OWN_PATHS = (".hivemux/work/",)   # each member's own work: it goes / 팀원마다 자기 작업: 간다
LOCKISH = re.compile(r"(?:^|[/._-])locks?(?:$|[/._-])", re.I)


def tool_path(p):
    """The tool a path names when it is a tool's own place (/opt/homebrew/bin/mise -> mise), else None.
    경로가 도구 자신의 자리면 그 도구 (/opt/homebrew/bin/mise -> mise), 아니면 None."""
    p = (p or "").rstrip(")\"'`;")   # $(command -v mise || echo /opt/homebrew/bin/mise)
    m = TOOL_BIN.match(os.path.normpath(os.path.expanduser(p))) if p else None
    return (m.group(1) or m.group(2)) if m else None


def no_such_top(word):
    """A word that starts like an absolute path but whose first part is nothing at this Mac's root: a pattern (sed's
    /x/d, a regex), not a file here. No one but the system makes new folders at / on a Mac.
    절대 경로처럼 시작하지만 첫 부분이 이 Mac 의 / 에 없는 낱말: 파일이 아니라 패턴 (sed 의 /x/d, 정규식). Mac 에서
    / 에 새 폴더는 시스템만 만든다."""
    if not word.startswith("/") or word.startswith("//"):
        return False
    first = word[1:].split("/", 1)[0]
    return bool(first) and not os.path.lexists("/" + first)


def _outside(m_path, same):
    """A path a script names that a worker lacks: any of this Mac's, except a tool's own place, and inside the folder
    when its copy is there at the same path; even then not what a hivemux team keeps together (.hivemux/, but each member's work/), a
    project inside it (a worktree), nor a lock, which works only where everyone takes it.
    일꾼에 없는, 스크립트가 적은 경로: 이 Mac 의 것 모두. 도구 자신의 자리는 빼고, 사본이 같은 경로에 있으면 폴더 안도
    뺀다. 그래도 hivemux 팀이 함께 두는 것 (.hivemux/. 팀원마다의 work/ 는 빼고), 안쪽 프로젝트 (워크트리), 잠금은 아니다: 잠금은 모두가
    같은 것을 잡는 곳에서만 듣는다."""
    if tool_path(m_path) or no_such_top(m_path):
        return False
    if not same:
        return True
    top = os.path.realpath(same)
    p = os.path.normpath(m_path)
    for t in (top, same.rstrip("/")):
        if p == t:
            return False
        if p.startswith(t + "/"):
            rel = p[len(t) + 1:]
            lock = LOCKISH.search(rel) and os.path.basename(rel) not in {x[0] for x in DEPS}   # not package-lock.json
            shared = rel.startswith(SHARED_PATHS) and not rel.startswith(OWN_PATHS)
            return shared or bool(lock) or _inner_project(t, rel)
    return True


def _inner_project(top, rel):
    """rel lies in another project inside top (a worktree, a repository of its own): not in top's copy.
    rel 이 top 안의 다른 프로젝트 (워크트리, 따로인 저장소) 안에 있다: top 의 사본에 없다."""
    parts = rel.split("/")
    for i in range(1, len(parts)):
        d = os.path.join(top, *parts[:i])
        if os.path.exists(os.path.join(d, ".git")) or os.path.isfile(os.path.join(d, PROJECT_FILE)):
            return True
    return False


def here_only(cmd, cwd, root, project_settings=None, _depth=0, node=None, _child=False, follow=False):
    """Why a line in a folder given to a worker has to run on this Mac, or None. Only what a worker cannot do the
    same: background jobs, git and logins, this Mac's own sessions and windows, paths outside the folder or with
    $HOME/$TMPDIR, scripts that name this Mac's paths, more ignored files than a line takes along.
    일꾼에 맡긴 폴더의 줄이 이 Mac 에서 돌아야 하는 이유, 아니면 None. 일꾼이 같게 할 수 없는 것만: 뒤에서 도는 작업,
    git 과 로그인, 이 Mac 의 세션과 창, 폴더 밖이나 $HOME/$TMPDIR 경로, 이 Mac 경로를 적은 스크립트, 들고 갈 수 있는 것보다
    많은 무시된 파일."""
    s = cmd.strip()
    same = root if node and same_path_on(node, root) else None
    if runs_in_background(s):
        return _("it runs in the background")
    if follow and not _child:
        # what comes after a cd is judged from the folder it moves to / cd 뒤의 것은 옮겨 간 폴더에서 따진다
        mv = moves_to(s, cwd)
        if mv and mv[0] is None:
            return _("it changes folder")
        if mv and mv[1].strip():
            why = here_only(mv[1], mv[0], root, project_settings, _depth, node, False, True)
            if why:
                return why
    if re.search(r"\$\{?(HOME|TMPDIR)\b", s):
        return _("it names a path on this Mac")
    for part in _simple_parts(_unquoted(without_heredocs(s))):
        w = _words(part)
        w = w[1:] if w[:1] == ["{"] else w
        if not w:
            continue
        w0 = w[0].lstrip("({")
        if w0 in ("cd", "pushd", "popd"):
            # Claude Code stays in the folder a line ends in; a script or ( ... ) changes only its own, and run
            # follows the folder a line ends in there (follow). Home and the last folder are this Mac's own
            # Claude Code 는 줄이 끝난 폴더에 머문다. 스크립트나 ( ... ) 는 제 폴더만 바꾸고, run 은 거기서 줄이 끝난
            # 폴더를 따라간다 (follow). 홈과 직전 폴더는 이 Mac 의 것
            to = [x for x in w[1:] if not x.startswith("-")]
            if w0 == "cd" and to and w[-1] != "-" and (_child or follow or part.lstrip().startswith("(")):
                continue
            return _("it changes folder")
        if w0 in THIS_MAC or w0 in HERE_TOOLS or w0 == "open":
            return _("it uses this Mac's own logins, sessions or windows (%s)", w0)
        if len(w) > 1 and ((w0, w[1]) in HERE_SUBS or (w0 == "wrangler" and "--remote" in w)):
            return _("it uses this Mac's own logins, sessions or windows (%s)", "%s %s" % (w0, w[1]))
        if w0 in ("npx", "pnpm", "bunx") and len(w) > 2 and (w[1], w[2]) in HERE_SUBS:
            return _("it uses this Mac's own logins, sessions or windows (%s)", "%s %s" % (w[1], w[2]))
    for part in _simple_parts(without_heredocs(s)):
        # a dev server serves the files as Claude edits them here; the copy follows only when a line starts there
        # 개발 서버는 Claude 가 여기서 고치는 파일을 보여 준다. 사본은 줄이 거기서 시작할 때만 따라온다
        w = unwrapped(_words(part))
        if not w:
            continue
        u = w[1:] if w[0] in ("npx", "bunx", "pnpx") or w[:2] == ["pnpm", "exec"] else w
        u = u[1:] if w[:2] == ["pnpm", "exec"] else u
        if kind_of(part, project_settings) == "long" or (len(u) > 1 and u[1] in ("dev", "serve", "preview") and
                                                          os.path.basename(u[0]) in DEV_SERVERS):
            return _("it serves the files as they are edited here")
        body = package_script(w, cwd, root)
        if body:
            why = here_only(body, cwd, root, project_settings, _depth + 1, node, True) if _depth < 3 else \
                _("it runs a script that runs a script")
            if why:
                return why
    for part in _simple_parts(without_heredocs(s)):
        try:
            raw = shlex.split(part)
        except ValueError:
            raw = part.split()
        w = _words(part)
        why = copy_cannot(raw, w, root) if w else None
        if why:
            return why
        # a shell script it runs: judged as its lines would be, from the same folder
        # 돌리는 셸 스크립트: 그 줄들을 같은 폴더에서 돌린 것처럼 따진다
        uw = unwrapped(w)
        if uw and "/" in uw[0] and uw[0].endswith(SCRIPT_EXT) and not shell_script_of(w, cwd, root):
            runner = "python3" if uw[0].endswith(".py") else "node"
            j = judge("%s %s" % (runner, shlex.quote(uw[0])), cwd, root, project_settings, force=True, same=same)
            if j and j.get("stay"):
                return j["stay"]
        sh = shell_script_of(w, cwd, root) if w else None
        if sh:
            body = _shell_body(sh)
            m = next((x for x in SHELL_PATH.finditer(body) if _outside(x.group(1), same)), None)
            if m:
                return _("its script names a path on this Mac (%s)", m.group(1)[:60])
            why = here_only(body, cwd, root, project_settings, _depth + 1, node,
                            _child or uw[0] not in ("source", ".")) if _depth < 2 else \
                _("it runs a script that runs a script")
            if why:
                return why
    top = os.path.realpath(root)
    for word, _w in _named(s):
        if not word or "://" in word:
            continue
        if word.startswith("~"):
            return _("it names a path on this Mac")
        if word.startswith("/"):
            if word.startswith(SAME_PATHS) or word in QUIET_PATHS or tool_path(word) or no_such_top(word):
                continue
            p = os.path.realpath(word)
            if p != top and not p.startswith(top + "/"):
                return _("it names a path outside this folder (%s)", word[:60])
        elif ".." in word.split("/"):
            p = os.path.realpath(os.path.join(cwd, word))
            if p != top and not p.startswith(top + "/"):
                return _("it names a path outside this folder (%s)", word[:60])
    j = judge(s, cwd, root, project_settings, force=True, same=same)
    if j and j.get("stay"):
        return j["stay"]
    files, _back, lost, _seen = taken_files(s, cwd, root)
    if len(files) > ASSIGN_FILES_MAX:
        return _("it uses more files git ignores than swarm takes along")
    if lost:
        return _("it writes a new file swarm would not bring back (%s)", lost[0][:60])
    return None


def _not_sent(root, rels):
    """Of rels (relative to root), those the copy does not get by itself: under .hivemux/ or .claude/worktrees/, or
    ignored by git. / rels 중 사본이 스스로 받지 않는 것: .hivemux/ 등 아래, 또는 git 이 무시하는 것."""
    out = [r for r in rels if r.startswith(NEVER_SEND_PATHS)]
    rest = [r for r in rels if r not in out]
    if rest:
        try:
            r = subprocess.run(["git", "-C", root, "check-ignore", "--stdin", "-z"], input="\0".join(rest).encode(),
                               capture_output=True, timeout=5)
            out += [x for x in r.stdout.decode().split("\0") if x]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return out


def taken_files(cmd, cwd, root):
    """What a line in a given folder takes along and brings back besides the copy: (ignored files it names, sent with
    it; folders under which what it writes comes back even when ignored; new files it writes where nothing comes back;
    ignored folders it reads), relative to root.
    맡긴 폴더의 줄이 사본 말고 들고 가고 가져오는 것: (적은 무시된 파일: 함께 보낸다, 거기 쓴 것은 무시돼도 돌아오는
    폴더), root 기준."""
    import glob as _glob
    top = os.path.realpath(root)
    files, back, lost, seen = [], [], [], []
    for word, writes in _named(cmd):
        if "$" in word and writes:
            # out/w$i.log: what comes before the variable / 변수 앞까지
            word = os.path.dirname(word[:word.index("$")])
            if not word:
                continue
            word += "/"
        if not word or "://" in word or word.startswith(("-", "~")) or "$" in word:
            continue
        p = os.path.realpath(os.path.join(cwd, word))
        if not p.startswith(top + "/"):
            continue
        rel = p[len(top) + 1:]
        if writes:
            d = rel if os.path.isdir(p) or (not os.path.exists(p) and not re.search(r"\.\w{1,5}$", rel)) else \
                os.path.dirname(rel)
            if d and (d + "/") not in NEVER_SEND_PATHS and d not in (".hivemux", ".claude"):
                back.append(d)
            elif not os.path.exists(p):
                lost.append(rel)   # a new file there would not come back / 거기 새 파일은 돌아오지 않는다
        try:
            hits = _glob.glob(p) if any(c in word for c in "*?[") else [p]
        except re.error:
            hits = [p]   # code that only looks like a pattern ([i-2]) / 패턴처럼 보이기만 하는 코드
        for h in hits:
            if os.path.isfile(h) and not os.path.islink(h):
                files.append(os.path.relpath(h, top))
            elif os.path.isdir(h) and not writes:
                seen.append(os.path.relpath(h, top))
                n = 0
                for dp, dn, fn in os.walk(h):
                    dn[:] = [d for d in dn if d not in NEVER_SEND and d != ".git"]
                    for f in fn:
                        files.append(os.path.relpath(os.path.join(dp, f), top))
                        n += 1
                    if n > ASSIGN_FILES_MAX:
                        break
    files = sorted(set(files))
    loose = sorted(set(_not_sent(root, files)))
    loose = [f for f in loose if os.path.isfile(os.path.join(top, f)) and
             os.path.getsize(os.path.join(top, f)) <= ASSIGN_FILE_BYTES]
    back = sorted({b for b in back if b and _not_sent(root, [b + "/x"])})
    seen = sorted({d for d in seen if d and d != "." and _not_sent(root, [d + "/x"])})
    return loose, back, lost, seen


def assigned_needs(cmd, cwd, root, project_settings=None, env=None, _depth=0, node=None):
    """What a line in a given folder needs on its worker: {"tools", "files", "back", "ports"}.
    맡긴 폴더의 줄이 일꾼에서 필요한 것."""
    same = root if node and same_path_on(node, root) else None
    j = judge(cmd, cwd, root, project_settings, env=env, force=True, same=same)
    j = j if j and not j.get("stay") else {"tools": [], "files": [], "ports": []}
    # what a wrapper runs, and tools named by their own place / 감싸는 것이 돌리는 것, 자기 자리로 부른 도구
    j["tools"] = list(dict.fromkeys(list(j["tools"]) + tools_for(cmd, cwd) + tools_named(without_heredocs(cmd))))
    files, back, _lost, seen = taken_files(cmd, cwd, root)
    ports = list(j["ports"])
    # what the shell scripts it runs need (here_only let them go) / 돌리는 셸 스크립트에 필요한 것
    for part in _simple_parts(without_heredocs(cmd)):
        w = _words(part)
        sh = shell_script_of(w, cwd, root) if w else None
        if sh and _depth < 2:
            sub = assigned_needs(_shell_body(sh), cwd, root, project_settings, env, _depth + 1, node)
            j["tools"] = list(dict.fromkeys(list(j["tools"]) + sub["tools"]))
            files, seen = files + sub["files"], seen + sub["mirror"]
            back = sorted(set(back) | set(sub["back"]))
            ports += [p for p in sub["ports"] if p not in ports]
    for m in LOCAL_PORT.finditer(cmd):
        p = int(m.group(1))
        if p not in ports and 0 < p < 65536 and _listening(p):
            ports.append(p)
    # the folder of an ignored script it runs: what the script writes beside itself (by its full path too) comes back
    # 돌리는 무시된 스크립트의 폴더: 스크립트가 제 곁에 쓰는 것 (전체 경로로도) 이 돌아온다
    for f in j["files"]:
        d = os.path.dirname(f)
        if d and f.endswith(SCRIPT_EXT + (".sh",)) and (d + "/") not in NEVER_SEND_PATHS and d not in NEVER_SEND_PATHS:
            back = sorted(set(back) | {d})
    # what comes after a cd, from the folder it moves to / cd 뒤의 것은 옮겨 간 폴더에서
    mv = moves_to(cmd, cwd)
    if mv and mv[0] and mv[1].strip():
        sub = assigned_needs(mv[1], mv[0], root, project_settings, env, _depth, node)
        j["tools"] = list(dict.fromkeys(list(j["tools"]) + sub["tools"]))
        j["files"] = list(j["files"]) + sub["files"]
        files, seen = files + sub["files"], seen + sub["mirror"]
        back = sorted(set(back) | set(sub["back"]))
        ports += [p for p in sub["ports"] if p not in ports]
    # the ignored folders it uses: what was deleted here goes there too / 쓰는 무시된 폴더: 여기서 지운 것은 거기서도
    mirror = sorted(set(back) | set(seen))
    return {"tools": j["tools"], "files": sorted(set(j["files"]) | set(files)), "back": back, "ports": ports,
            "mirror": mirror}


# ------------------------------------------------------------------ install methods / 설치 방법
MISE_PLUGIN = {"node": "node", "python3": "python", "go": "go", "cargo": "rust", "pnpm": "pnpm", "bun": "bun",
               "uv": "uv", "deno": "deno", "java": "java", "yarn": "yarn"}


def _run(argv, timeout=15):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


_VERSION = []


def own_version():
    """This copy's release: from its Homebrew Cellar path, else a source checkout's last tag; "" when unknown.
    이 사본의 릴리스: Homebrew Cellar 경로에서, 아니면 소스의 마지막 태그. 모르면 ""."""
    if not _VERSION:
        real = os.path.realpath(__file__)
        m = re.search(r"/Cellar/hivemux-swarm/([0-9][^/_]*)", real)
        v = m.group(1) if m else _run(["git", "-C", os.path.dirname(real), "describe", "--tags", "--abbrev=0"])
        _VERSION.append(v.lstrip("v"))
    return _VERSION[0]


def master_tools(names):
    """Like the agent's `tools`, for this computer (runs the agent locally). / 이 컴퓨터의 도구 (에이전트를 직접 실행)."""
    out = _run(["/usr/bin/env", "python3", AGENT, "tools"] + list(names), timeout=60)
    try:
        return json.loads(out)
    except ValueError:
        return {}


def install_spec(tool, info):
    """How this computer got a tool, as an agent install spec (brew:ripgrep, mise:node@22.1.0, ...), or None.
    이 컴퓨터가 도구를 어떻게 설치했는지, 에이전트 설치 형식으로. 모르면 None."""
    if not info or not info.get("path"):
        return None
    if tool in APP_TOOLS:
        return "cask:" + APP_TOOLS[tool][1]
    path = info["path"]
    real = os.path.realpath(path)
    home = os.path.expanduser("~")
    ver = info.get("version") or ""
    if "/mise/" in path or "/mise/" in real:
        plugin = MISE_PLUGIN.get(tool)
        if plugin:
            # the version mise resolves here (the shim's own path does not say) / 여기서 mise 가 고르는 버전
            v = _run(["mise", "current", plugin]).split()
            return "mise:%s@%s" % (plugin, v[0] if v else ver or "latest")
    m = re.search(r"/Cellar/([^/]+)/", real)
    if m:
        return "brew:" + m.group(1)
    if real.startswith(home + "/.rustup/") or path.startswith(home + "/.cargo/bin/"):
        if tool == "cargo":
            return "rustup:stable"
        return "cargo:" + tool
    if path.startswith(home + "/.bun/"):
        return "brew:oven-sh/bun/bun"
    if path.startswith(home + "/.local/bin/"):
        if tool in _run(["uv", "tool", "list"]):
            return "uv:" + tool
        if tool in _run(["pipx", "list", "--short"]):
            return "pipx:" + tool
    if path.startswith("/usr/bin/") or path.startswith("/bin/"):
        return None
    if "/lib/node_modules/" in real:
        return "npm:" + tool
    return None


def mise_env(spec):
    """MISE_<TOOL>_VERSION for a mise spec, so a worker's shim picks the master's version without changing the
    worker's own default. / mise 형식에 맞는 MISE_<도구>_VERSION. 일꾼 자신의 기본값은 그대로 두고 같은 버전을 고른다."""
    if not spec or not spec.startswith("mise:") or "@" not in spec:
        return {}
    plugin, ver = spec[5:].split("@", 1)
    return {"MISE_%s_VERSION" % plugin.upper().replace("-", "_"): ver}


def major(v):
    m = re.match(r"(\d+)(?:\.(\d+))?", v or "")
    if not m:
        return ""
    return m.group(1) if m.group(1) != "0" else m.group(1) + "." + (m.group(2) or "0")


# tools whose minor versions differ in what they build (Package.swift tools-version, go.mod go, Python syntax)
# 작은 버전에 따라 빌드되는 것이 다른 도구
MINOR_MATTERS = {"python3", "swift", "go"}


def version_key(tool, v, loose=False):
    """The part of a version two computers must share to run the tool's jobs alike: major.minor for python3,
    swift and go, the major for the rest (loose: the major for all). / 두 컴퓨터가 같아야 하는 버전의 앞부분 (loose: 모두 큰 버전)."""
    m = re.match(r"(\d+)\.(\d+)", v or "")
    if tool in MINOR_MATTERS and m and not loose:
        return "%s.%s" % m.groups()
    return major(v)


def own_python(deps):
    """True when a project's installs (deps_of) make its own Python environment (uv, Poetry): its jobs run with
    the interpreter that picks, not the worker's python3. / 프로젝트의 설치가 자신의 Python 환경을 만들면 (uv, Poetry)
    True: 작업은 일꾼의 python3 가 아니라 그것이 고른 인터프리터로 돈다."""
    return any(os.path.basename(lock) in ("uv.lock", "poetry.lock") for lock, _d, _c, _h in deps)


def spec_env(specs):
    """Environment that makes a worker run the master's tools: MISE_<TOOL>_VERSION for mise specs, and the
    keg-only Homebrew formulas (node@22, python@3.12) for the agent to put in front of PATH.
    일꾼이 마스터의 도구를 쓰게 하는 환경: mise 형식엔 MISE_<도구>_VERSION, Homebrew 의 keg-only 포뮬러 (node@22,
    python@3.12) 는 에이전트가 PATH 앞에 두도록."""
    env, kegs = {}, []
    for spec in specs:
        env.update(mise_env(spec))
        if spec and spec.startswith("brew:") and "@" in spec and "/" not in spec:
            kegs.append(spec[5:])
    if kegs:
        env["HIVEMUX_SWARM_KEGS"] = ",".join(sorted(set(kegs)))
    return env
