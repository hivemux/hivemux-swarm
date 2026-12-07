"""Adding a worker without typing an address: the one line to paste, `join` found over Bonjour, and AirDrop.
주소를 치지 않고 일꾼 추가: 붙여 넣을 한 줄, Bonjour 로 찾는 `join`, AirDrop.

join, step by step (the master is `add` waiting, the worker is `join`):
  1. worker GET  /join/hello         master's public key, a session id, and sha256 of the master's nonce
  2. worker POST /join/SID/nonce     the worker's nonce; the master answers with its nonce
     Both show the same 6 digits made from (key, both nonces). The master committed to its nonce before seeing the
     worker's, so nobody in the middle can steer the digits; matching digits mean both talk to each other.
  3. both users press y; the worker polls /join/SID/wait until the master said yes
  4. the worker lets the key in, waits for Remote Login, POST /join/SID/done with where it is (like the line) and
     the secret its nonce is the sha256 of: only that worker can finish, and only the first finish counts
It runs nothing fetched from the network. / 네트워크에서 받은 코드는 실행하지 않는다.
"""
import hashlib, http.server, json, os, queue, re, secrets, shutil, socket, subprocess, sys, tempfile, threading, time
import urllib.parse, urllib.request

import swarm_common as C
import swarm_i18n as I
from swarm_i18n import _

SERVICE = "_hivemux-swarm._tcp"
PORT = int(os.environ.get("HIVEMUX_SWARM_PAIR_PORT") or 47821)  # tried first, so `join IP` needs no port
BREW = "brew install hivemux/tap/hivemux-swarm"
KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]+( [\w.@+-]*)?$")
# Tests: authorized_keys elsewhere, no Remote Login wait, no xcode-select / 시험: 다른 authorized_keys, 기다림 없음
TEST_DIR = os.environ.get("HIVEMUX_SWARM_TEST_JOIN_DIR")


def code_of(pub, nw, nm):
    n = int(hashlib.sha256(("%s\n%s\n%s" % (pub, nw, nm)).encode()).hexdigest(), 16) % 10 ** 6
    return "%03d %03d" % (n // 1000, n % 1000)


def mac_name():
    r = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True)
    return r.stdout.strip() or socket.gethostname()


def key_line(pub):
    """Shell that lets our key in on its own line: a file whose last line has no newline gets one first, and a key
    already there (on a line not commented out, maybe after options the user added, such as from="...") is not
    added again. / 우리 키를 한 줄로 넣는 셸: 마지막 줄에 줄바꿈이 없으면 먼저 넣고, 이미 있으면 (주석이 아닌 줄에,
    사용자가 붙인 from="..." 같은 옵션 뒤에라도) 다시 넣지 않는다."""
    f = "~/.ssh/authorized_keys"
    body = " ".join(pub.split()[:2])
    return ("mkdir -p ~/.ssh && chmod 700 ~/.ssh && { grep -v '^[[:space:]]*#' %s 2>/dev/null | grep -qF '%s' || "
            "{ [ -s %s ] && [ -n \"$(tail -c 1 %s)\" ] && echo >> %s; echo '%s' >> %s; }; } && chmod 600 %s"
            % (f, body, f, f, f, pub, f, f))


def has_key(text, pub):
    """True when authorized_keys text lets pub in already: its type and body on a line not commented out, maybe
    after options. / authorized_keys 에 pub 이 이미 있으면 True: 주석이 아닌 줄에 종류와 본문이 (옵션 뒤에라도)."""
    kind, body = pub.split()[:2]
    for ln in text.splitlines():
        if ln.strip().startswith("#"):
            continue
        if re.search(r"(^|\s)%s %s(\s|$)" % (re.escape(kind), re.escape(body)), ln):
            return True
    return False


def as_me(text, me):
    """text with `hivemux swarm` as the master calls it: the worker cannot know whether hivemux is there.
    `hivemux swarm` 을 마스터가 부르는 이름으로: 일꾼은 그쪽에 hivemux 가 있는지 알 수 없다."""
    return text.replace("hivemux swarm", me if me in ("hivemux swarm", "hivemux-swarm") else "hivemux-swarm")


def pair_line(pub, url, me="hivemux swarm"):
    """The one line to paste on the new worker: lets our key in, waits for Remote Login, tells us where it is.
    새 일꾼에 붙여 넣을 한 줄: 키 등록, 원격 로그인 대기, 주소 알림."""
    words = ("Turn on Remote Login in the window that opens", "Done.", "Tell the master: hivemux swarm add %s")
    q = lambda lg, w: as_me(I.table(lg).get(w, w), me).replace("%s", "").replace("'", "'\\''")  # noqa: E731
    pick = ("L=$(defaults read -g AppleLanguages 2>/dev/null | sed -n '2s/[^a-zA-Z]*\\([a-zA-Z]*\\).*/\\1/p'); "
            "R='%s'; D='%s'; X='%s'; " % tuple(q("en", w) for w in words)
            + "".join("[ \"$L\" = %s ] && R='%s' && D='%s' && X='%s'; " % ((lg,) + tuple(q(lg, w) for w in words))
                      for lg in I.available() if lg != "en"))
    return (pick + key_line(pub) + " && "
            "{ nc -z -G 2 127.0.0.1 22 2>/dev/null || { echo \"$R\"; open x-apple.systempreferences:com.apple.Sharing-Settings.extension; "
            "until nc -z -G 2 127.0.0.1 22 2>/dev/null; do sleep 2; done; }; } && "
            "{ xcode-select -p >/dev/null 2>&1 || xcode-select --install 2>/dev/null; true; } && "
            "A=\"$(whoami)@$(scutil --get LocalHostName).local\" && "
            "curl -fsS -m 5 --data-urlencode \"a=$A\" --data-urlencode \"ip=$(ipconfig getifaddr en0 || "
            "ipconfig getifaddr en1)\" %s >/dev/null && echo \"$D\" || echo \"$X$A\"" % url)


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
                    return self.reply(200, {"v": 1, "name": mac_name(), "pub": pub, "sid": sid, "me": me,
                                            "commit": hashlib.sha256(nm.encode()).hexdigest()})
                if len(parts) == 3 and parts[0] == "join" and parts[2] == "wait" and parts[1] in sessions:
                    return self.reply(200, {"state": sessions[parts[1]]["state"]})
            self.reply(404)

        def do_POST(self):
            parts = self.path.strip("/").split("/")
            if parts == [token]:
                with lock:
                    if got:   # the first answer counts, not a later one / 처음 답만 센다
                        return self.reply(409)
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
                if parts[2] == "done" and s["state"] == "ok" and not got:
                    # the session id went over the network in clear; the secret behind the nonce did not, until now
                    # 세션 id 는 평문으로 오갔다. nonce 뒤의 비밀은 지금 처음 보낸다
                    f = self.form()
                    if "key" in f:
                        if hashlib.sha256(f.pop("key").encode()).hexdigest() != s.get("nw"):
                            return self.reply(403)
                    elif self.client_address[0] != s.get("peer"):
                        # an older `join` sends no key: then only the computer that matched the digits finishes
                        # 옛 `join` 은 key 를 보내지 않는다: 그러면 숫자를 맞춘 컴퓨터만 끝낼 수 있다
                        return self.reply(403)
                    s["state"] = "done"
                    got.update(f, peer=self.client_address[0])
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
        print(_("  ✗ this Mac has no network address"), file=sys.stderr)
        srv.server_close()
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://%s:%d/%s" % (ips[0], port, token)
    line = pair_line(pub, url, me)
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
    print(_("On the Mac to add, open Terminal and do one of these:") + "\n")
    print(_("  A. paste this one line:") + "\n")
    print(line + "\n")
    print(_("  B. install swarm there and join:") + "\n")
    print("     %s\n     %s\n" % (BREW, join))
    if port == PORT:
        print(_("     (not found there? another network range: %s)", "%s %s" % (join, ips[0])) + "\n")
    if use_airdrop:
        d = tempfile.mkdtemp(prefix="hivemux-swarm-")
        path = os.path.join(d, _("hivemux-swarm join.txt"))
        with open(path, "w") as f:
            f.write(_("Add this Mac to hivemux swarm on %s: open Terminal and paste the line below.\n\n%s\n\nOr:\n  %s\n  %s\n", mac_name(), line, BREW, join))
        p = airdrop(path)
        if p:
            kids.append(p)
            print(_("(AirDrop window opened: pick the Mac)"))
        else:
            print(_("  ✗ AirDrop did not open; the file is %s", path), file=sys.stderr)
    elif not TEST_DIR:
        try:
            subprocess.run(["pbcopy"], input=line, text=True, timeout=5)
            print(_("(line copied to the clipboard)"))
        except (OSError, subprocess.SubprocessError):
            pass
    if not use_airdrop:
        print(_("(a Mac on another Apple account? send it with AirDrop: %s add --airdrop)", me))
    print(_("waiting ... (Ctrl-C to stop)"), flush=True)
    end = time.time() + wait
    try:
        while not done.is_set() and time.time() < end:
            try:
                sid = asks.get(timeout=0.5)
            except queue.Empty:
                continue
            with lock:
                s = dict(sessions[sid])
            print(_("\n  %s (%s) wants to join. Code: %s", s["who"], s["peer"], code_of(pub, s["nw"], s["nm"])))
            try:
                yes = input(_("  Same digits on that Mac? [y/N] ")).strip().lower() in ("y", "yes")
            except EOFError:
                yes = False
            with lock:
                sessions[sid]["state"] = "ok" if yes else "no"
            print(_("  waiting for that Mac ...") if yes else _("  refused"), flush=True)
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
        print(_("  ✗ nothing came back in %d min", wait // 60), file=sys.stderr)
        return None
    user = got.get("a", "").split("@")[0]
    if not re.match(r"^[A-Za-z0-9._-]+$", user):
        return None
    cands = [got["a"]] if re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$", got.get("a", "")) else []
    for ip in (got.get("ip"), got.get("peer")):
        if ip and re.match(r"^[0-9.]+$", ip) and user + "@" + ip not in cands:
            cands.append(user + "@" + ip)
    print(_("  ✓ %s answered", cands[0] if cands else "?"))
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
    if not has_key(have, pub):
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
        print(as_me(_("usage: hivemux-swarm join [MASTER[:PORT]]\n  on the Mac to add, while the master runs"
                      "  hivemux swarm add ; without MASTER it looks for it on this network"), "hivemux-swarm"),
              file=sys.stderr)
        return 2
    if argv:
        host, _sep, port = argv[0].partition(":")
        targets = [(host, host, int(port or PORT))]
    else:
        print(_("looking for a master on this network ..."))
        targets = browse()
        if not targets:
            print(as_me(_("  ✗ none found. On the master run  hivemux swarm add  and try again; if it still is not "
                          "found,\n    give its address:  hivemux-swarm join 192.168.x.x"), "hivemux-swarm"),
                  file=sys.stderr)
            return 1
    if len(targets) > 1:
        for i, x in enumerate(targets, 1):
            print("  %d. %s" % (i, x[0]))
        a = _ask(_("which one? [1-%d] ", len(targets)))
        if not a.isdigit() or not 1 <= int(a) <= len(targets):
            return 1
        targets = [targets[int(a) - 1]]
    _name, host, port = targets[0]
    base = "http://%s:%d" % (host, port)
    try:
        hello = _call(base, "/join/hello")
        pub, sid = hello.get("pub", ""), hello.get("sid", "")
        if not KEY_RE.match(pub) or not re.match(r"^[\w-]+$", sid):
            raise ValueError(_("odd answer"))
        key = secrets.token_hex(16)
        nw = hashlib.sha256(key.encode()).hexdigest()   # the master learns the key only when we finish / 끝낼 때 알린다
        nm = _call(base, "/join/%s/nonce" % sid, {"nonce": nw, "name": mac_name()}).get("nonce", "")
        if hashlib.sha256(nm.encode()).hexdigest() != hello.get("commit"):
            raise ValueError(_("the master's answer does not match what it promised"))
    except (OSError, ValueError) as e:
        print(_("  ✗ cannot talk to %s: %s", host, e), file=sys.stderr)
        return 1
    code = code_of(pub, nw, nm)
    print(_("\n  master: %s\n  Code: %s\n", hello.get("name", host), code))
    if _ask(_("  Does the master show the same digits? [y/N] ")) not in ("y", "yes"):
        print(_("  stopped"))
        return 1
    print(_("  press y on the master too ..."), flush=True)
    state = "asked"
    end = time.time() + 600
    while state == "asked" and time.time() < end:
        time.sleep(1)
        try:
            state = _call(base, "/join/%s/wait" % sid).get("state", "")
        except (OSError, ValueError):
            state = ""
    if state != "ok":
        print(_("  ✗ the master did not say yes"), file=sys.stderr)
        return 1
    _let_in(pub)
    print(_("  ✓ the master may log in here now"))
    if not TEST_DIR:
        if not _remote_login_on():
            print("  " + _("Turn on Remote Login in the window that opens"), flush=True)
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
        _call(base, "/join/%s/done" % sid, {"a": a, "ip": ip, "key": key})
    except (OSError, ValueError):
        print("  " + as_me(_("Tell the master: hivemux swarm add %s", a), hello.get("me")))
        return 1
    print(_("  Done. The master sets up the rest."))
    return 0
