"""What people read, in their Mac's language. The English text in the code is the key; share/lang/XX.json maps it
to language XX. A missing file or a missing line falls back to English, so a new language is one new file.
사람이 읽는 문구를 그 Mac 의 언어로. 코드의 영어 문장이 키이고, share/lang/XX.json 이 그것을 언어 XX 로 옮긴다.
파일이나 줄이 없으면 영어로 나오므로, 새 언어는 파일 하나를 더하면 된다.

    from swarm_i18n import _
    print(_("%d jobs running") % n)        # or _("%d jobs running", n)

Which language: HIVEMUX_SWARM_LANG (en, ko, ja, zh, de, fr, es), else hivemux's (HIVEMUX_LANG), else the first of the Mac's preferred languages, else LANG.
"""
import glob, json, os, re, subprocess

LANG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "share", "lang")
_code = None
_table = None


def available():
    return sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(LANG_DIR, "*.json")))


def mac_language():
    """Two letters for the Mac's first preferred language, or ''. / Mac 의 첫 번째 언어 두 글자"""
    # hivemux asks its extensions with its own screen language (HIVEMUX_LANG): the one the person chose there wins over the Mac's
    # hivemux 는 확장에게 자기 화면 언어 (HIVEMUX_LANG) 로 묻는다: 거기서 사람이 고른 언어가 Mac 의 것보다 앞선다
    v = os.environ.get("HIVEMUX_SWARM_LANG", "") or os.environ.get("HIVEMUX_LANG", "")
    if not v:
        try:
            r = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True,
                               timeout=5)
            lines = r.stdout.splitlines()
            m = re.match(r"\W*([A-Za-z]+)", lines[1] if len(lines) > 1 else "")
            v = m.group(1) if m else ""
        except (OSError, subprocess.SubprocessError):
            v = ""
    v = v or os.environ.get("LC_ALL") or os.environ.get("LANG") or ""
    return v.lower()[:2]


def code():
    global _code
    if _code is None:
        v = mac_language()
        _code = v if v in available() else "en"
    return _code


def table(lang=None):
    """The whole map for one language ({} for English). / 한 언어의 표 전체 (영어는 {})"""
    global _table
    lang = lang or code()
    if lang == "en":
        return {}
    if lang == code() and _table is not None:
        return _table
    try:
        with open(os.path.join(LANG_DIR, lang + ".json"), encoding="utf-8") as f:
            t = {k: v for k, v in json.load(f).items() if isinstance(v, str) and v and not k.startswith("_")}
    except (OSError, ValueError):
        t = {}
    if lang == code():
        _table = t
    return t


def all_tables():
    """Every language's map, for the agent we send to workers. / 일꾼에 보내는 에이전트에 넣을 모든 언어의 표"""
    return {lg: table(lg) for lg in available() if lg != "en"}


class Said(str):
    """Text in this Mac's language that keeps its English (.en), for logs and --json, which must not change with the
    language. 이 Mac 의 언어로 된 문구. 언어에 따라 바뀌면 안 되는 로그와 --json 에 쓸 영어 (.en) 를 함께 갖는다."""
    en = None


def _(text, *args):
    s = table().get(text, text)
    english = text % tuple(en(a) for a in args) if args else text   # what goes in keeps its English too / 넣은 것도 영어로
    if args:
        try:
            s = s % args
        except (TypeError, ValueError):  # a broken translation must not break the command / 번역이 틀려도 명령은 돈다
            s = english
    out = Said(s)
    out.en = english
    return out


def en(x):
    """The English of a text from _(), or of an error made with one; anything else as it is.
    _() 가 준 문구나 그것으로 만든 오류의 영어. 나머지는 그대로."""
    if isinstance(x, BaseException) and len(x.args) == 1:
        x = x.args[0]
    return getattr(x, "en", None) or x
