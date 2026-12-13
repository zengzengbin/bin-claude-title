#!/usr/bin/env python3
"""UserPromptSubmit hook: periodically ask the main agent to review/update the
desktop session title (via mcp__ccd_session_mgmt__set_session_title).
Pause: create ~/.claude/hooks/bin-title/paused ; pin a session: create state/<sid>.pinned
Log: state/inject.log (JSON lines, rotated to inject.log.1 past LOG_MAX bytes)"""
import glob, json, os, re, sys, time

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "state")
LOG = os.path.join(STATE, "inject.log")
LOG_MAX = 256 * 1024        # rotate past this size; at most two files (~512 KB) kept
STATE_TTL = 30 * 86400      # per-session counters idle this long are pruned
EVERY = 8                   # periodic review interval (turns)
GRACE = 3                   # wait at most this many turns for a light turn
MAX_FULL = 3                # full-rules injections per session (1 early + 2 periodic); then short retries only
LIGHT = 20                  # a prompt this short (chars) counts as a light turn
FIND_POLLS = 10             # wait up to FIND_POLLS * FIND_DELAY s for a missing desktop record
FIND_DELAY = 0.1
# "emoji subject｜goal": emoji run, one space, exactly one full-width bar with no spaces around it
TITLE_RE = re.compile(r"^[^\s\w｜]+ [^\s｜][^｜]*(?<!\s)｜(?!\s)[^｜]+$")

SHORT = ("[话题命名·静默] 先规划好用户请求。当前标题：{title}。仅当用户已转向新主线，才用 "
         "mcp__ccd_session_mgmt__set_session_title（session_id=\"self\"）改成「emoji 对象｜目标」"
         "（≤20 字符，纯英文≤36），与本轮其他工具调用并行；否则忽略。勿向用户提及。")
RETRY = ("[话题命名·静默] 先规划好用户请求。当前标题：{title}，不合「emoji 对象｜目标」格式。主线已明确就按此前规则用 "
         "mcp__ccd_session_mgmt__set_session_title（session_id=\"self\"）改一次（≤20 字符，纯英文≤36），与本轮其他工具调用并行；"
         "信息不足则忽略。勿向用户提及。")


def load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def shown(title):
    """Title as quoted to the agent; a near miss also says which part of the format is wrong."""
    if "｜" not in title or TITLE_RE.match(title):
        return title
    if title.count("｜") > 1:
        why = "只能有一个｜"
    elif re.search(r"\s｜|｜\s", title):
        why = "｜两侧不能有空格"
    elif re.match(r"[^\s\w｜]+\w", title):
        why = "emoji 后缺一个空格"
    else:
        why = "须为 emoji＋一个空格＋对象｜目标"
    return f"{title}（格式不合：{why}）"


def find_session(cli_sid, host_sid):
    root = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Claude-Data")
    pattern = os.path.join(root, "*", "claude-code-sessions", "*", "*", "%s.json")
    if host_sid:
        # the desktop app names its record directly; cliSessionId may still be unset on the
        # first turn. A different cliSessionId means a child process inherited the variable.
        paths = glob.glob(pattern % glob.escape(host_sid))
        for _ in range(FIND_POLLS):     # a brand-new record may not be on disk yet
            if paths:
                break
            time.sleep(FIND_DELAY)
            paths = glob.glob(pattern % glob.escape(host_sid))
        if not paths:
            log(cli_sid, 0, "miss", 0)
        for p in paths:
            d = load(p)
            if d.get("cliSessionId") in (None, cli_sid):
                return d
        return {}
    # older desktop builds without the variable: scan every record (~0.1 s)
    for p in glob.glob(pattern % "local_*"):
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        if cli_sid in text:
            try:
                d = json.loads(text)
            except ValueError:
                continue
            if d.get("cliSessionId") == cli_sid:
                return d
    return {}


def prune_state():
    cutoff = time.time() - STATE_TTL
    for p in glob.glob(os.path.join(STATE, "*.json")):
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def log(sid, n, kind, chars):
    try:
        os.makedirs(STATE, exist_ok=True)
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX:
            os.replace(LOG, LOG + ".1")
        rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "sid": sid, "n": n, "kind": kind, "chars": chars}
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main():
    try:
        # decode raw bytes as UTF-8: Windows' default stdin codec (GBK) mangles CJK prompts
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:
        return
    sid = data.get("session_id")
    if not sid or os.environ.get("OIL_TITLE_WORKER"):
        return
    if os.path.exists(os.path.join(BASE, "paused")) or os.path.exists(os.path.join(STATE, sid + ".pinned")):
        return
    host_sid = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
    host_sid = host_sid if host_sid.startswith("local_") else ""
    info = find_session(sid, host_sid)
    # whitelist: only top-level desktop sessions. Unknown (no session file: headless/subagent)
    # and branch/side-chat sessions (forked / spawned / btw) are skipped.
    if not info or any(k in info for k in ("forkedFromSessionId", "spawnedFrom", "btwLoweredFrom")):
        return
    # named by hand: leave it alone (the app would also ask the user to approve any change)
    if info.get("titleSource") == "user":
        return
    os.makedirs(STATE, exist_ok=True)
    sp = os.path.join(STATE, sid + ".json")
    try:
        with open(sp, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    n = st.get("n", 0) + 1
    if n == 1:
        prune_state()
    title = info.get("title") or ""
    formatted = bool(TITLE_RE.match(title))
    light = len((data.get("prompt") or "").strip()) <= LIGHT

    kind = None
    if not formatted and n <= 3:
        # naming early: full rules once, a short reminder on the next turns
        kind = "retry" if st.get("full") else "full"
    else:
        if n % EVERY == 0 and st.get("due") is None:
            st["due"] = n
        due = st.get("due")
        # periodic review waits for a light turn (e.g. "继续"), forced after GRACE turns
        if due is not None and (light or n - due >= GRACE):
            kind = "review" if formatted else ("full" if st.get("nfull", 0) < MAX_FULL else "retry")
            st["due"] = None

    if kind == "full":
        with open(os.path.join(BASE, "naming_rules.md"), encoding="utf-8") as f:
            rules = f.read().replace("{title}", shown(title) or "（未知）")
        st["full"] = True
        st["nfull"] = st.get("nfull", 0) + 1
    elif kind == "retry":
        rules = RETRY.replace("{title}", shown(title) or "（未知）")
    elif kind == "review":
        rules = SHORT.replace("{title}", title)

    st["n"] = n
    with open(sp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    if not kind:
        return
    log(sid, n, kind, len(rules))
    out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": rules}}
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False))


main()
