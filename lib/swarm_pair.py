"""Adding a worker without typing an address: the one line to paste, `join` found over Bonjour, and AirDrop.
주소를 치지 않고 일꾼 추가: 붙여 넣을 한 줄, Bonjour 로 찾는 `join`, AirDrop.

join, step by step (the master is `add` waiting, the worker is `join`):
  1. worker GET  /join/hello         master's public key, a session id, and sha256 of the master's nonce
  2. worker POST /join/SID/nonce     the worker's nonce; the master answers with its nonce
     Both show the same 6 digits made from (key, both nonces). The master committed to its nonce before seeing the
     worker's, so nobody in the middle can steer the digits; matching digits mean both talk to each other.
  3. both users press y; the worker polls /join/SID/wait until the master said yes
  4. the worker lets the key in, waits for Remote Login, POST /join/SID/done with where it is (like the line)
It runs nothing fetched from the network. / 네트워크에서 받은 코드는 실행하지 않는다.
"""
import hashlib, http.server, json, os, queue, re, secrets, shutil, socket, subprocess, sys, tempfile, threading, time
import urllib.parse, urllib.request

import swarm_common as C

SERVICE = "_hivemux-swarm._tcp"
PORT = int(os.environ.get("HIVEMUX_SWARM_PAIR_PORT") or 47821)  # tried first, so `join IP` needs no port
BREW = "brew install hivemux/tap/hivemux-swarm"
KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]+( [\w.@+-]*)?$")
# Tests: authorized_keys elsewhere, no Remote Login wait, no xcode-select / 시험: 다른 authorized_keys, 기다림 없음
TEST_DIR = os.environ.get("HIVEMUX_SWARM_TEST_JOIN_DIR")


def lang():
    """The Mac's first language when we have words for it, else English. HIVEMUX_SWARM_LANG overrides.
    Mac 의 첫 번째 언어 (문구가 있을 때), 아니면 영어. HIVEMUX_SWARM_LANG 이 우선."""
    v = os.environ.get("HIVEMUX_SWARM_LANG", "")
    if not v:
        r = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True)
        lines = r.stdout.splitlines()
        m = re.match(r"\W*([A-Za-z]+)", lines[1] if len(lines) > 1 else "")
        v = m.group(1) if m else os.environ.get("LANG", "")
    v = v.lower()[:2]
    return v if v in MSG["waiting"] else "en"


# Every line a person reads while adding a worker. Another language: add its column to each entry.
# 일꾼을 추가하는 동안 사람이 읽는 문구. 다른 언어는 항목마다 그 언어를 더하면 된다.
MSG = {
    "intro": {"en": "On the Mac to add, open Terminal and do one of these:",
              "ko": "추가할 Mac 에서 터미널을 열고 둘 중 하나를 하세요."},
    "way_a": {"en": "  A. paste this one line:", "ko": "  A. 이 한 줄을 붙여 넣기:"},
    "way_b": {"en": "  B. install swarm there and join:", "ko": "  B. 거기에 swarm 을 설치하고 join:"},
    "other_range": {"en": "     (not found there? another network range: %s)",
                    "ko": "     (거기서 마스터를 못 찾으면, 네트워크 대역이 다른 경우: %s)"},
    "file": {"en": "Add this Mac to hivemux swarm on %s: open Terminal and paste the line below.\n\n%s\n\n"
                   "Or:\n  %s\n  %s\n",
             "ko": "이 Mac 을 %s 의 hivemux swarm 에 추가합니다. 터미널을 열고 아래 줄을 붙여 넣으세요.\n\n%s\n\n"
                   "또는:\n  %s\n  %s\n"},
    "file_name": {"en": "hivemux-swarm join.txt", "ko": "hivemux-swarm 추가.txt"},
    "airdrop_open": {"en": "(AirDrop window opened: pick the Mac)", "ko": "(AirDrop 창이 열렸습니다. 그 Mac 을 고르세요)"},
    "airdrop_fail": {"en": "  ✗ AirDrop did not open; the file is %s", "ko": "  ✗ AirDrop 창이 열리지 않았습니다. 파일: %s"},
    "copied": {"en": "(line copied to the clipboard)", "ko": "(한 줄을 클립보드에 복사했습니다)"},
    "hint_airdrop": {"en": "(a Mac on another Apple account? send it with AirDrop: %s add --airdrop)",
                     "ko": "(Apple 계정이 다른 Mac 이면 AirDrop 으로 보내세요: %s add --airdrop)"},
    "waiting": {"en": "waiting ... (Ctrl-C to stop)", "ko": "기다리는 중 ... (멈추려면 Ctrl-C)"},
    "wants": {"en": "\n  %s (%s) wants to join. Code: %s", "ko": "\n  들어오려는 Mac: %s (%s). 숫자: %s"},
    "same_there": {"en": "  Same digits on that Mac? [y/N] ", "ko": "  그 Mac 의 숫자와 같나요? [y/N] "},
    "wait_that": {"en": "  waiting for that Mac ...", "ko": "  그 Mac 을 기다리는 중 ..."},
    "refused": {"en": "  refused", "ko": "  거절했습니다"},
    "nothing": {"en": "  ✗ nothing came back in %d min", "ko": "  ✗ %d분 동안 아무 답이 없었습니다"},
    "answered": {"en": "  ✓ %s answered", "ko": "  ✓ %s 에서 답이 왔습니다"},
    "looking": {"en": "looking for a master on this network ...", "ko": "이 네트워크에서 마스터를 찾는 중 ..."},
    "none": {"en": "  ✗ none found. On the master run  hivemux swarm add  and try again; if it still is not found,\n"
                   "    give its address:  hivemux-swarm join 192.168.x.x",
             "ko": "  ✗ 찾지 못했습니다. 마스터에서  hivemux swarm add  를 실행하고 다시 해 보세요. 그래도 안 되면\n"
                   "    주소를 적어 주세요:  hivemux-swarm join 192.168.x.x"},
    "which": {"en": "which one? [1-%d] ", "ko": "어느 것인가요? [1-%d] "},
    "no_talk": {"en": "  ✗ cannot talk to %s: %s", "ko": "  ✗ %s 에 연결할 수 없습니다: %s"},
    "code": {"en": "\n  master: %s\n  Code: %s\n", "ko": "\n  마스터: %s\n  숫자: %s\n"},
    "same_master": {"en": "  Does the master show the same digits? [y/N] ", "ko": "  마스터에도 같은 숫자가 나오나요? [y/N] "},
    "stopped": {"en": "  stopped", "ko": "  멈췄습니다"},
    "press_y": {"en": "  press y on the master too ...", "ko": "  마스터에서도 y 를 눌러 주세요 ..."},
    "no_yes": {"en": "  ✗ the master did not say yes", "ko": "  ✗ 마스터가 받아들이지 않았습니다"},
    "let_in": {"en": "  ✓ the master may log in here now", "ko": "  ✓ 이제 마스터가 이 Mac 에 들어올 수 있습니다"},
    "remote_login": {"en": "Turn on Remote Login in the window that opens", "ko": "열리는 창에서 원격 로그인을 켜 주세요"},
    "tell": {"en": "Tell the master: hivemux swarm add %s", "ko": "마스터에서 이렇게 실행하세요: hivemux swarm add %s"},
    "done": {"en": "  Done. The master sets up the rest.", "ko": "  완료. 나머지는 마스터가 합니다."},
    "line_done": {"en": "Done.", "ko": "완료."},
}
L = None


def t(key, *args):
    global L
    L = L or lang()
    text = MSG[key].get(L) or MSG[key]["en"]
    return text % args if args else text


def code_of(pub, nw, nm):
    n = int(hashlib.sha256(("%s\n%s\n%s" % (pub, nw, nm)).encode()).hexdigest(), 16) % 10 ** 6
    return "%03d %03d" % (n // 1000, n % 1000)


def mac_name():
    r = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True)
    return r.stdout.strip() or socket.gethostname()


def pair_line(pub, url):
    """The one line to paste on the new worker: lets our key in, waits for Remote Login, tells us where it is.
    새 일꾼에 붙여 넣을 한 줄: 키 등록, 원격 로그인 대기, 주소 알림."""
    body = pub.split()[1]
    q = lambda key, lg: MSG[key][lg].replace("'", "")  # noqa: E731
    pick = ("L=$(defaults read -g AppleLanguages 2>/dev/null | sed -n '2s/[^a-zA-Z]*\\([a-zA-Z]*\\).*/\\1/p'); "
            "R='%s'; D='%s'; X='%s'; " % (q("remote_login", "en"), q("line_done", "en"), q("tell", "en") % "")
            + "".join("[ \"$L\" = %s ] && R='%s' && D='%s' && X='%s'; " % (
                lg, q("remote_login", lg), q("line_done", lg), q("tell", lg) % "")
                for lg in MSG["waiting"] if lg != "en"))
    return (pick + "mkdir -p ~/.ssh && chmod 700 ~/.ssh && { grep -qF '%s' ~/.ssh/authorized_keys 2>/dev/null || "
            "echo '%s' >> ~/.ssh/authorized_keys; } && chmod 600 ~/.ssh/authorized_keys && "
            "{ nc -z -G 2 127.0.0.1 22 2>/dev/null || { echo \"$R\"; open x-apple.systempreferences:com.apple.Sharing-Settings.extension; "
            "until nc -z -G 2 127.0.0.1 22 2>/dev/null; do sleep 2; done; }; } && "
            "{ xcode-select -p >/dev/null 2>&1 || xcode-select --install 2>/dev/null; true; } && "
            "A=\"$(whoami)@$(scutil --get LocalHostName).local\" && "
            "curl -fsS -m 5 --data-urlencode \"a=$A\" --data-urlencode \"ip=$(ipconfig getifaddr en0 || "
            "ipconfig getifaddr en1)\" %s >/dev/null && echo \"$D\" || echo \"$X$A\"" % (body, pub, url))


# ====================================================================== master: waiting / 마스터: 기다리기
def airdrop(path):
    """Open the AirDrop window for one file; the process lives until we stop it. / 파일 하나로 AirDrop 창을 연다"""
    js = ("ObjC.import('AppKit');"
          "var app = $.NSApplication.sharedApplication; app.setActivationPolicy(1);"
          "var s = $.NSSharingService.sharingServiceNamed('com.apple.share.AirDrop.send');"
          "s.performWithItems($([$.NSURL.fileURLWithPath(%s)]));"
          "app.activateIgnoringOtherApps(true);"
          "$.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(900));" % json.dumps(path))
    try:
        return subprocess.Popen(["osascript", "-l", "JavaScript", "-e", js],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def pair(wait=900, me="hivemux swarm", use_airdrop=False):
    """Wait for a new worker: the pasted line or `join`; returns its candidate addresses, best first.
    새 일꾼을 기다린다 (붙여 넣은 한 줄 또는 `join`). 쓸 만한 주소를 좋은 순서로 돌려준다."""
    pub = C.ensure_key()
    token = secrets.token_urlsafe(12)
    got = {}
    sessions = {}           # sid -> {"nm", "nw", "state": "new"|"asked"|"ok"|"no", ...}
    asks = queue.Queue()    # sids whose digits the user must check here / 여기서 숫자를 확인할 세션
    lock = threading.Lock()
    done = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def reply(self, code, obj=None):
            body = json.dumps(obj or {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def form(self):
            n = int(self.headers.get("Content-Length") or 0)
            q = urllib.parse.parse_qs(self.rfile.read(min(n, 4096)).decode("utf-8", "replace"))
            return {k: v[0] for k, v in q.items()}

        def do_GET(self):
            parts = self.path.strip("/").split("/")
            with lock:
                if parts == ["join", "hello"]:
                    if len(sessions) >= 20:
                        return self.reply(429)
                    sid, nm = secrets.token_urlsafe(9), secrets.token_hex(16)
                    sessions[sid] = {"nm": nm, "state": "new"}
                    return self.reply(200, {"v": 1, "name": mac_name(), "pub": pub, "sid": sid,
                                            "commit": hashlib.sha256(nm.encode()).hexdigest()})
                if len(parts) == 3 and parts[0] == "join" and parts[2] == "wait" and parts[1] in sessions:
                    return self.reply(200, {"state": sessions[parts[1]]["state"]})
            self.reply(404)

        def do_POST(self):
            parts = self.path.strip("/").split("/")
            if parts == [token]:
                with lock:
                    got.update(self.form(), peer=self.client_address[0])
                done.set()
                return self.reply(200)
            if len(parts) != 3 or parts[0] != "join":
                return self.reply(404)
            with lock:
                s = sessions.get(parts[1])
                if not s:
                    return self.reply(404)
                if parts[2] == "nonce" and s["state"] == "new":
                    f = self.form()
                    s.update(nw=f.get("nonce", "")[:64], who=f.get("name", "?")[:60], peer=self.client_address[0],
                             state="asked")
                    asks.put(parts[1])
                    return self.reply(200, {"nonce": s["nm"]})
                if parts[2] == "done" and s["state"] == "ok":
                    got.update(self.form(), peer=self.client_address[0])
                    done.set()
                    return self.reply(200)
            self.reply(409)

        def log_message(self, *a):
            pass

    try:
        srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H)
    except OSError:
        srv = http.server.ThreadingHTTPServer(("0.0.0.0", 0), H)
    srv.daemon_threads = True
    port = srv.server_address[1]
    ips = C.local_ips()
    if not ips:
        print("  ✗ this Mac has no network address", file=sys.stderr)
        srv.server_close()
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://%s:%d/%s" % (ips[0], port, token)
    line = pair_line(pub, url)
    join = "hivemux-swarm join" + ("" if port == PORT else " %s:%d" % (ips[0], port))
    kids = []
    try:
        # dns-sd outlives a killed parent, so a small shell watches us and takes it down
        # 부모가 죽어도 dns-sd 는 남으므로, 작은 셸이 우리를 지켜보다가 함께 내린다
        kids.append(subprocess.Popen(
            ["/bin/sh", "-c", 'dns-sd -R "$1" %s local "$2" v=1 >/dev/null 2>&1 & c=$!; trap \'kill $c\' EXIT; '
             'trap exit INT TERM; while kill -0 "$3" 2>/dev/null; do sleep 1; done' % SERVICE,
             "sh", "hivemux swarm on " + mac_name(), str(port), str(os.getpid())],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    except OSError:
        pass
    print(t("intro") + "\n")
    print(t("way_a") + "\n")
    print(line + "\n")
    print(t("way_b") + "\n")
    print("     %s\n     %s\n" % (BREW, join))
    if port == PORT:
        print(t("other_range", "%s %s" % (join, ips[0])) + "\n")
    if use_airdrop:
        d = tempfile.mkdtemp(prefix="hivemux-swarm-")
        path = os.path.join(d, t("file_name"))
        with open(path, "w") as f:
            f.write(t("file", mac_name(), line, BREW, join))
        p = airdrop(path)
        if p:
            kids.append(p)
            print(t("airdrop_open"))
        else:
            print(t("airdrop_fail", path), file=sys.stderr)
    elif not TEST_DIR:
        try:
            subprocess.run(["pbcopy"], input=line, text=True, timeout=5)
            print(t("copied"))
        except (OSError, subprocess.SubprocessError):
            pass
    if not use_airdrop:
        print(t("hint_airdrop", me))
    print(t("waiting"), flush=True)
    end = time.time() + wait
    try:
        while not done.is_set() and time.time() < end:
            try:
                sid = asks.get(timeout=0.5)
            except queue.Empty:
                continue
            with lock:
                s = dict(sessions[sid])
            print(t("wants", s["who"], s["peer"], code_of(pub, s["nw"], s["nm"])))
            try:
                yes = input(t("same_there")).strip().lower() in ("y", "yes")
            except EOFError:
                yes = False
            with lock:
                sessions[sid]["state"] = "ok" if yes else "no"
            print(t("wait_that") if yes else t("refused"), flush=True)
    except KeyboardInterrupt:
        print()
        return None
    finally:
        time.sleep(0.3)  # let a polling worker hear "ok"/"no" / 기다리는 일꾼이 답을 듣게
        srv.shutdown()
        srv.server_close()
        for k in kids:
            k.terminate()
    if not got:
        print(t("nothing", wait // 60), file=sys.stderr)
        return None
    user = got.get("a", "").split("@")[0]
    if not re.match(r"^[A-Za-z0-9._-]+$", user):
        return None
    cands = [got["a"]] if re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$", got.get("a", "")) else []
    for ip in (got.get("ip"), got.get("peer")):
        if ip and re.match(r"^[0-9.]+$", ip) and user + "@" + ip not in cands:
            cands.append(user + "@" + ip)
    print(t("answered", cands[0] if cands else "?"))
    return cands


# ====================================================================== worker: join / 일꾼: 들어가기
def _lines_for(cmd, seconds):
    """Lines a never-ending command prints in the first few seconds. / 끝나지 않는 명령이 몇 초 동안 내는 줄"""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return []
    out = []
    t = threading.Thread(target=lambda: out.extend(iter(p.stdout.readline, "")), daemon=True)
    t.start()
    t.join(seconds)
    p.terminate()
    return list(out)


def browse(seconds=3):
    """Masters waiting on this network: [(name, host, port)]. / 이 네트워크에서 기다리는 마스터들"""
    names = []
    for ln in _lines_for(["dns-sd", "-B", SERVICE, "local"], seconds):
        m = re.search(r"\sAdd\s+\d+\s+\d+\s+\S+\s+" + re.escape(SERVICE) + r"\.\s+(.+?)\s*$", ln)
        if m and m.group(1) not in names:
            names.append(m.group(1))
    found = []
    for n in names:
        for ln in _lines_for(["dns-sd", "-L", n, SERVICE, "local"], 2):
            m = re.search(r"can be reached at (\S+?)\.?:(\d+)", ln)
            if m:
                found.append((n, m.group(1), int(m.group(2))))
                break
    return found


def _call(base, path, data=None, timeout=10):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    with urllib.request.urlopen(base + path, data=body, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _ask(q):
    try:
        return input(q).strip().lower()
    except EOFError:
        return ""


def _let_in(pub):
    d = TEST_DIR or os.path.expanduser("~/.ssh")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    path = os.path.join(d, "authorized_keys")
    have = open(path).read() if os.path.exists(path) else ""
    if pub.split()[1] not in have:
        with open(path, "a") as f:
            f.write(("" if not have or have.endswith("\n") else "\n") + pub + "\n")
    os.chmod(path, 0o600)


def _remote_login_on():
    try:
        socket.create_connection(("127.0.0.1", 22), timeout=2).close()
        return True
    except OSError:
        return False


def join(argv):
    if argv and argv[0] in ("-h", "--help"):
        print("usage: hivemux-swarm join [MASTER[:PORT]]\n  on the Mac to add, while the master runs"
              "  hivemux swarm add ; without MASTER it looks for it on this network", file=sys.stderr)
        return 2
    if argv:
        host, _, port = argv[0].partition(":")
        targets = [(host, host, int(port or PORT))]
    else:
        print(t("looking"))
        targets = browse()
        if not targets:
            print(t("none"), file=sys.stderr)
            return 1
    if len(targets) > 1:
        for i, x in enumerate(targets, 1):
            print("  %d. %s" % (i, x[0]))
        a = _ask(t("which", len(targets)))
        if not a.isdigit() or not 1 <= int(a) <= len(targets):
            return 1
        targets = [targets[int(a) - 1]]
    _, host, port = targets[0]
    base = "http://%s:%d" % (host, port)
    try:
        hello = _call(base, "/join/hello")
        pub, sid = hello.get("pub", ""), hello.get("sid", "")
        if not KEY_RE.match(pub) or not re.match(r"^[\w-]+$", sid):
            raise ValueError("odd answer")
        nw = secrets.token_hex(16)
        nm = _call(base, "/join/%s/nonce" % sid, {"nonce": nw, "name": mac_name()}).get("nonce", "")
        if hashlib.sha256(nm.encode()).hexdigest() != hello.get("commit"):
            raise ValueError("the master's answer does not match what it promised")
    except (OSError, ValueError) as e:
        print(t("no_talk", host, e), file=sys.stderr)
        return 1
    code = code_of(pub, nw, nm)
    print(t("code", hello.get("name", host), code))
    if _ask(t("same_master")) not in ("y", "yes"):
        print(t("stopped"))
        return 1
    print(t("press_y"), flush=True)
    state = "asked"
    end = time.time() + 600
    while state == "asked" and time.time() < end:
        time.sleep(1)
        try:
            state = _call(base, "/join/%s/wait" % sid).get("state", "")
        except (OSError, ValueError):
            state = ""
    if state != "ok":
        print(t("no_yes"), file=sys.stderr)
        return 1
    _let_in(pub)
    print(t("let_in"))
    if not TEST_DIR:
        if not _remote_login_on():
            print("  " + t("remote_login"), flush=True)
            subprocess.run(["open", "x-apple.systempreferences:com.apple.Sharing-Settings.extension"])
            while not _remote_login_on():
                time.sleep(2)
        if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:
            subprocess.run(["xcode-select", "--install"], capture_output=True)
    user = os.environ.get("USER") or subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip()
    local = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True).stdout.strip()
    a = "%s@%s.local" % (user, local or socket.gethostname().split(".")[0])
    ip = ""
    for dev in ("en0", "en1"):
        ip = subprocess.run(["ipconfig", "getifaddr", dev], capture_output=True, text=True).stdout.strip()
        if ip:
            break
    try:
        _call(base, "/join/%s/done" % sid, {"a": a, "ip": ip})
    except (OSError, ValueError):
        print("  " + t("tell", a))
        return 1
    print(t("done"))
    return 0
