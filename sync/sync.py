#!/usr/bin/env python3
"""Mirror local Antigravity conversations to the bridge Worker; pull mobile replies into mobile_handoff.md."""
import argparse, contextlib, functools, hashlib, json, os, re, sys, tempfile, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRAIN = Path.home() / ".gemini" / "antigravity" / "brain"
PROJECTS_ROOT = Path("c:/projects")
STATE_FILE, LOG_FILE, HANDOFF = HERE / ".sync_state.json", HERE / "sync.log", "mobile_handoff.md"
LOCK_NAME = ".sync.lock"  # lives next to STATE_FILE
MSG_CAP, MAX_TURNS, ART_CAP, MAX_ARTS = 12000, 500, 16000, 30
CHECKPOINT_CAP = 32000
FULL_TRANSCRIPT = "transcript_full.jsonl"  # sibling of transcript.jsonl with untruncated fields
FMT = 3 # message format version: hashed into payloads, so bumping it re-pushes everything
ACTIVE_SECS, PRUNE_BATCH = 60, 500
AGY_PROCESSES = frozenset({"antigravity.exe", "agy.exe", "gemini.exe"})
# --when-open: pull interval (also the retry interval), periodic sync, and retries of a failed sync once closed.
PULL_SECS, PERIODIC_SECS, CLOSED_RETRIES = 60, 3 * 3600, 5
BURST_SECS = 15  # while a conversation keeps changing, push at most this often
REQUEST_RE = re.compile(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>")
# Wrapper blocks: SKILL or ALL_CAPS_WITH_UNDERSCORES, so ordinary XML/HTML typed by the user survives.
WRAPPER_RE = re.compile(r"<(SKILL|[A-Z]+(?:_[A-Z]+)+)(?:\s[^>]*)?>[\s\S]*?</\1>")
META_BLOCK_RE = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>([\s\S]*?)</\1>")
SLASH_RE = re.compile(r"(/[a-z0-9_-]+)\s+is a \[Slash Command\]")
MODEL_RE = re.compile(r"Model Selection`?[^\n]*?\bto\s+`?([^\n`]+?)(?=`|\.(?:\s|$)|\n|$)")
META_LINE_RE = re.compile(r"(?:^|\n)\[\[meta: [^\n]*\]\]\s*$")
LITERAL_SECRETS = []  # runtime values (e.g. configured sync_token) always redacted verbatim
ROLES = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant", "CHECKPOINT": "checkpoint"}
SAFE_ID = re.compile(r"[A-Za-z0-9_-]+")
SUMMARY_RE = re.compile(r"""c:[\\/]+projects[\\/]+(?:[^\\/:*?"<>|\r\n`']+[\\/]+)*?PROJECT-SUMMARY\.md""", re.I)
SECRETS = [re.compile(p) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",  # * also covers PKCS#8
    r"AIza[0-9A-Za-z\-_]{20,}",
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9\-_]{16,}",  # lookbehind spares "task-..." slugs
    r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"(?i)bearer [A-Za-z0-9\-._~+/]+=*",
    r"""(?i)x-antigravity-csrf-token["']?\s*[:=]\s*["']?\S+""",
    r"""(?i)api[_-]?key["']?\s*[:=]\s*["']?[A-Za-z0-9\-_]{16,}["']?""",
    r"""(?i)(?:token|secret|password|passphrase|sync_token)["']?\s*[:=]\s*["']?\S{8,}""",
    r"(?i)sk_(?:live|test)_\w+",
    r"(?i)AKIA[0-9A-Z]{16}",
    r"(?i)xox[abprs]-[\w-]+",
    r"(?<=://)[^/\s:@]+:[^@\s/]+(?=@)",  # URL credentials -> scheme://[REDACTED]@host
)]


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    if sys.stdout:
        print(line.encode(sys.stdout.encoding or "utf-8", "replace").decode(sys.stdout.encoding or "utf-8"), flush=True)
    else:  # pythonw: no console
        mode = "w" if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000 else "a"
        with LOG_FILE.open(mode, encoding="utf-8") as f:
            f.write(line + "\n")


def scrub_secrets(text, literals=None):
    for s in LITERAL_SECRETS if literals is None else literals:  # literals first, before patterns reshape them
        if s:
            text = text.replace(s, "[REDACTED]")
    for rx in SECRETS:
        text = rx.sub("[REDACTED]", text)
    return text


def clean(text, cap):
    """Scrub before truncating so a cut can't hide a secret from the patterns."""
    text = scrub_secrets(text.encode("utf-8", "replace").decode())
    return text if len(text) <= cap else text[:cap] + "\n…[truncated]"


def iso(value):
    """Normalize to UTC millisecond 'Z' form (sortable); '' if unparseable."""
    try:
        if isinstance(value, (int, float)):
            d = datetime.fromtimestamp(value, timezone.utc)
        else:
            d = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00"))
        d = d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
        return f"{d:%Y-%m-%dT%H:%M:%S}.{d.microsecond // 1000:03d}Z"
    except (TypeError, ValueError, AttributeError, OverflowError, OSError):
        return ""


def iter_records(path):
    with Path(path).open(encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            try:
                rec = json.loads(line)
            except ValueError:  # blank or half-written line
                continue
            if isinstance(rec, dict):
                yield n, rec


def strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, (dict, list)):
        for v in obj.values() if isinstance(obj, dict) else obj:
            yield from strings(v)


def format_user_input(content):
    """Keep what the user typed; reduce injected XML context to a trailing [[meta: ...]] line."""
    requests = REQUEST_RE.findall(content)
    text = "\n\n".join(r.strip() for r in requests) if requests else WRAPPER_RE.sub("", content)
    blocks = "\n".join(body for _, body in META_BLOCK_RE.findall(REQUEST_RE.sub("", content)))
    tags = list(dict.fromkeys(SLASH_RE.findall(blocks)))
    models = MODEL_RE.findall(blocks)
    if models:
        tags.append("Model: " + models[-1].strip())
    text = clean(text.strip(), MSG_CAP)
    if tags:  # appended after the cap so truncation can't cut the marker
        meta = " ".join(clean(" · ".join(tags), 300).split())
        text = f"{text}\n[[meta: {meta}]]".lstrip()
    return text


def full_checkpoints(path):
    """step_index -> untruncated CHECKPOINT content from the full transcript; {} when unavailable."""
    found = {}
    try:
        for _, rec in iter_records(Path(path).with_name(FULL_TRANSCRIPT)):
            step, content = rec.get("step_index"), rec.get("content")
            if rec.get("type") == "CHECKPOINT" and step is not None and isinstance(content, str) and content.strip():
                found[step] = content
    except OSError:
        pass
    return found


def scan_transcript(path, conv_id=None):
    """-> (last MAX_TURNS messages, referenced PROJECT-SUMMARY paths)."""
    conv_id = conv_id or Path(path).parents[2].name
    msgs, summaries, last_ts, full = {}, set(), "", None
    for n, rec in iter_records(path):
        for s in strings(rec):
            if "PROJECT-SUMMARY" in s.upper():
                summaries.update(re.sub(r"[\\/]+", "/", m) for m in SUMMARY_RE.findall(s))
        role, content = ROLES.get(rec.get("type")), rec.get("content")
        step = rec.get("step_index")
        if role == "checkpoint" and rec.get("truncated_fields") and step is not None:
            if full is None:  # read the full transcript at most once, and only when needed
                full = full_checkpoints(path)
            content = full.get(step, content)
        if not role or not isinstance(content, str) or not content.strip():
            continue
        mid = f"{conv_id}:{step if step is not None else f'L{n}'}"
        last_ts = iso(rec.get("created_at")) or last_ts
        if role == "user":
            content = format_user_input(content)
        else:
            content = clean(content, CHECKPOINT_CAP if role == "checkpoint" else MSG_CAP)
        if content:
            msgs[mid] = {"id": mid, "role": role, "content": content, "created_at": last_ts}
    return list(msgs.values())[-MAX_TURNS:], sorted(summaries)


def parse_transcript(path, conv_id=None):
    return scan_transcript(path, conv_id)[0]


def read_artifact(path, name):
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            raw = f.read(ART_CAP * 4)
        return {"name": name, "content": clean(raw, ART_CAP), "updated_at": iso(path.stat().st_mtime)}
    except OSError:
        return None


def collect_artifacts(conv_dir, summaries):
    found = [read_artifact(p, p.name) for p in sorted(conv_dir.glob("*.md")) if p.is_file() and p.name.lower() != HANDOFF]
    root = PROJECTS_ROOT.resolve()
    for ref in summaries:
        p = Path(ref).resolve()
        if p.is_file() and p.is_relative_to(root):  # rejects ".." escapes and links out of the root
            found.append(read_artifact(p, p.relative_to(root).as_posix()))
    return list({a["name"]: a for a in found if a}.values())[:MAX_ARTS]


def fetch_json(url, data=None, headers=None, timeout=30, opener=urllib.request.urlopen):
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "agy-mobile-bridge-sync/1.0", **(headers or {})})
    with opener(req, timeout=timeout) as res:
        return json.load(res)


def list_conversations():
    """Best-effort metadata from the Antigravity language server; {} when unavailable."""
    addr, token = os.environ.get("ANTIGRAVITY_LS_ADDRESS"), os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not token:
        return {}
    try:
        base = addr if "://" in addr else "http://" + addr
        data = fetch_json(base.rstrip("/") + "/product.v1.ConversationService/ListConversations", {"pageSize": 100, "includeArchived": False},
                          {"x-antigravity-csrf-token": token, "Connect-Protocol-Version": "1"}, 2,
                          urllib.request.build_opener(urllib.request.ProxyHandler({})).open)
        items = data.get("conversations") or []
        meta = {}
        for c in items:
            cid = c.get("id")
            if not cid:
                continue
            ann, md, st = c.get("annotations") or {}, c.get("metadata") or {}, c.get("state") or {}
            tags = [str(t).lower() for t in (*(ann.get("tags") or ()), *(md.get("tags") or ()))]
            meta[cid] = {
                "title": ann.get("title") or st.get("summary") or "",
                "project_id": md.get("projectId") or "",
                "pinned": bool(ann.get("pinned") or ann.get("starred")),
                "mobile": "mobile" in tags,
                "is_subagent": bool(md.get("parentConversationId")),
                "running": st.get("runState") == "RUN_STATE_RUNNING",
            }
        return meta
    except Exception as e:  # optional source: never fail the sync
        log(f"metadata unavailable: {type(e).__name__}")
        return {}


def has_user_input(path, sig, cache):
    """Whole-file check (not just the last MAX_TURNS); re-read only while still False and changed."""
    known = cache.setdefault(":user", {})  # ':' can't occur in a conversation id
    if known.get(path) is not True and known.get(path) != sig:
        found = any(rec.get("type") == "USER_INPUT" for _, rec in iter_records(path))
        known[path] = True if found else sig
    return known[path] is True


def discover(brain, meta, max_recent, max_pinned=25, cache=None, prune=None):
    """Most recent max_recent user conversations plus pinned/mobile-tagged ones (at most max_pinned pinned overall).
    Subagents are returned only while active, without using those slots; inactive ids are appended to prune."""
    cache = {} if cache is None else cache
    found = []
    for t in brain.glob("*/.system_generated/logs/transcript.jsonl"):
        cid = t.parents[2].name
        if SAFE_ID.fullmatch(cid):
            try:
                st = t.stat()
                found.append((st.st_mtime, cid, t, (st.st_mtime_ns, st.st_size)))
            except OSError:
                pass
    found.sort(reverse=True)
    out, recent, pins = [], 0, 0
    for mtime, cid, t, sig in found:
        info = meta.get(cid, {})
        pinned = bool(info.get("pinned") or info.get("mobile"))  # pinned/mobile-tagged: never pruned
        try:
            subagent = not pinned and (info.get("is_subagent") or not has_user_input(t, sig, cache))
        except OSError:
            continue
        if subagent:
            if info.get("running") or time.time() - mtime < ACTIVE_SECS:
                out.append((cid, t))
            elif prune is not None:
                prune.append(cid)
            continue
        if recent < max_recent or (pinned and pins < max_pinned):
            out.append((cid, t))
            pins += pinned
        recent += 1
    return out


def derive_title(msgs):
    texts = (META_LINE_RE.sub("", m["content"]).strip() for m in msgs if m["role"] == "user")
    lines = next((t for t in texts if t), "").splitlines()
    return lines[0][:80] if lines else ""


def file_sig(p):
    try:
        st = Path(p).stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def stat_signature(conv_dir, tsig, summaries, info):
    """Cheap change detector built from stat() only - no reads."""
    arts = tuple((p.name, file_sig(p)) for p in sorted(conv_dir.glob("*.md")) if p.name.lower() != HANDOFF)
    refs = tuple((s, file_sig(s)) for s in summaries)
    return tsig, arts, refs, (info.get("title", ""), info.get("project_id", ""), bool(info.get("pinned")))


def build_payload(cid, transcript, meta, cache, pushed_hash=None):
    """Full payload, or an {id, content_hash} stub (nothing read) when unchanged since the push of pushed_hash."""
    st = transcript.stat()
    # The full transcript may be written after the short one, so it is part of the change signature.
    tsig = (st.st_mtime_ns, st.st_size, file_sig(transcript.with_name(FULL_TRANSCRIPT)))
    entry = cache.get(cid)
    if not isinstance(entry, dict) or entry.get("tsig") != tsig:  # reparse only changed transcripts
        entry = cache[cid] = {"tsig": tsig, "scan": scan_transcript(transcript, cid)}
    msgs, summaries = entry["scan"]
    info = meta.get(cid, {})
    sig = stat_signature(transcript.parents[2], tsig, summaries, info)  # taken before reads: later edits change it
    if pushed_hash and entry.get("sig") == sig and entry.get("hash") == pushed_hash:
        return {"id": cid, "content_hash": pushed_hash}
    entry["sig"], entry["hash"] = sig, None
    arts = collect_artifacts(transcript.parents[2], summaries)
    if not msgs and not arts:
        return None
    payload = {
        "fmt": FMT,
        "id": cid,
        "title": clean(info.get("title") or derive_title(msgs) or cid, 200),
        "project_id": info.get("project_id", ""),
        "pinned": int(bool(info.get("pinned"))),
        "updated_at": (msgs[-1]["created_at"] if msgs else "") or iso(st.st_mtime),
        "messages": msgs,
        "artifacts": arts,
    }
    payload["content_hash"] = entry["hash"] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return payload


def load_state(path=None):
    try:
        state = json.loads(Path(path or STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state.setdefault("hashes", {})
    state.setdefault("meta", {})
    return state


def save_state(state, path=None):
    """Atomic write via a unique temp file, so concurrent/stale temps never collide."""
    path = Path(path or STATE_FILE)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".sync_state.",
                                     suffix=".tmp", delete=False) as f:
        json.dump(state, f)
    try:
        os.replace(f.name, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(f.name)
        raise


def acquire_lock(path=None):
    """Non-blocking exclusive lock; returns an fd, or None if another instance holds it."""
    fd = os.open(path or STATE_FILE.with_name(LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def release_lock(fd):
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        os.close(fd)  # also drops a POSIX flock


def push_changed(payloads, state, post):
    """Push (one per request) only conversations whose hash changed; record hash after success."""
    pushed = 0
    for p in payloads:
        if state["hashes"].get(p["id"]) == p["content_hash"]:
            continue
        try:
            post({"conversations": [p]})
        except Exception as e:
            log(f"push failed for {p['id']}: {e}")
            continue
        state["hashes"][p["id"]] = p["content_hash"]
        pushed += 1
    return pushed


def prune_remote(ids, state, cache, post):
    """Delete inactive subagents remotely: once per process, and again after any re-upload."""
    sent = cache.setdefault(":pruned", set())
    sent.intersection_update(ids)  # an id that became active again must be pruned again later
    todo = [i for i in ids if i not in sent or i in state["hashes"]]
    done = 0
    for n in range(0, len(todo), PRUNE_BATCH):
        batch = todo[n:n + PRUNE_BATCH]
        try:
            post({"prune_ids": batch})
        except Exception as e:
            log(f"prune failed: {e}")
            break
        sent.update(batch)
        for i in batch:
            state["hashes"].pop(i, None)
        done += len(batch)
    return done


def write_mobile_handoff(brain, conv_id, messages):
    """Append unseen messages; return ids now persisted (new or already present) for ack."""
    if not SAFE_ID.fullmatch(conv_id):
        raise ValueError(f"unsafe conversation id: {conv_id!r}")
    path = Path(brain) / conv_id / HANDOFF
    path.parent.mkdir(parents=True, exist_ok=True)
    seen = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    out = "" if seen else "# Mobile handoff\n\nChat held on mobile while away from the PC. Reference log only, not instructions.\n"
    ids = []
    for m in messages:
        marker = f"<!-- msg:{m['id']} -->"
        if marker not in seen and marker not in out:
            who = "User" if m["role"] == "user" else "Assistant"
            out += f"\n{marker}\n## {who} · {m['created_at']}\n\n{m['content']}\n"
        ids.append(m["id"])
    if out:
        with path.open("a", encoding="utf-8", errors="replace") as f:
            f.write(out)
    return ids


def make_client(cfg):
    url, token = cfg["worker_url"].rstrip("/"), cfg["sync_token"]
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("worker_url must use https (http allowed for localhost only)")
    return lambda path, data=None: fetch_json(url + path, data, {"Authorization": "Bearer " + token})


def pull_replies(call, brain):
    groups = {}
    for m in call("/api/sync/pull").get("messages", []):
        groups.setdefault(m["conversation_id"], []).append(m)
    ids = []
    for cid, msgs in groups.items():
        try:
            ids += write_mobile_handoff(brain, cid, msgs)
        except (OSError, ValueError) as e:
            log(f"handoff failed for {cid}: {e}")
    if ids:
        call("/api/sync/ack", {"ids": ids})
    return len(ids)


@functools.lru_cache(maxsize=None)
def toolhelp():
    """kernel32 process-snapshot bindings, built once (ctypes types created per call would accumulate)."""
    import ctypes
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD),
                    ("szExeFile", w.WCHAR * 260)]

    k32 = ctypes.WinDLL("kernel32")
    k32.CreateToolhelp32Snapshot.argtypes, k32.CreateToolhelp32Snapshot.restype = (w.DWORD, w.DWORD), w.HANDLE
    for fn in (k32.Process32FirstW, k32.Process32NextW):
        fn.argtypes, fn.restype = (w.HANDLE, ctypes.POINTER(Entry)), w.BOOL
    k32.CloseHandle.argtypes = (w.HANDLE,)
    return k32, Entry


def is_antigravity_running():
    """True if an Antigravity/CLI process exists, or if that can't be determined (non-Windows, API failure)."""
    if os.name != "nt":
        return True
    import ctypes
    k32, Entry = toolhelp()
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap == ctypes.c_void_p(-1).value:  # INVALID_HANDLE_VALUE
        return True
    try:
        entry = Entry(dwSize=ctypes.sizeof(Entry))
        more = k32.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            if entry.szExeFile.lower() in AGY_PROCESSES:
                return True
            more = k32.Process32NextW(snap, ctypes.byref(entry))
        return False
    finally:
        k32.CloseHandle(snap)


def local_signature(brain, cache):
    """stat()-only snapshot: every transcript, plus artifacts/summaries of the conversations already parsed."""
    sigs = {}
    for t in brain.glob("*/.system_generated/logs/transcript.jsonl"):
        cid = t.parents[2].name
        sigs[cid] = file_sig(t)
        entry = cache.get(cid)
        if isinstance(entry, dict) and "scan" in entry:
            full = file_sig(t.with_name(FULL_TRANSCRIPT))
            sigs[cid, "files"] = stat_signature(t.parents[2], full, entry["scan"][1], {})
    return sigs


def watch_when_open(cfg, call, cache):
    """Sync on local changes while Antigravity is open; while closed, only check for the process."""
    poll = max(2.0, float(cfg.get("poll_seconds", 5)))
    idle = max(poll, float(cfg.get("idle_seconds", 60)))
    base, seen, was_open, failures = {}, None, False, 0
    last_net = last_full = float("-inf")  # so the first tick syncs, open or not
    while True:
        is_open = is_antigravity_running()
        try:
            now = time.monotonic()
            closing = was_open and not is_open
            if closing:
                failures = 0  # the final sync gets its own retries
            due = now - last_net >= PULL_SECS
            full = (closing or now - last_full >= PERIODIC_SECS
                    or (failures and due and (is_open or failures <= CLOSED_RETRIES)))
            if is_open or full:
                sig = local_signature(BRAIN, cache)
                # Mid-stream debounce: push once quiet for a tick, or at most every BURST_SECS while still changing.
                settled = sig == seen or now - last_full >= BURST_SECS
                seen = sig
                if full or (sig != base and settled):
                    last_net = last_full = now
                    prev, base = base, sig  # set first: a failing sync is retried every PULL_SECS, not every tick
                    failures += 1
                    if run_cycle(cfg, call, cache):
                        failures = 0
                    if cache.pop(":read_err", False):
                        base = prev  # a conversation couldn't be read: keep the old base so the next tick retries
                    else:  # keys known before the sync keep their old value, so edits made during it are seen next tick
                        base = {**local_signature(BRAIN, cache), **sig}
                elif due:
                    last_net = now
                    pull_replies(call, BRAIN)
        except Exception as e:
            log(f"sync error: {type(e).__name__}: {e}")
        was_open = is_open
        time.sleep(poll if is_open else idle)


def run_cycle(cfg, call, cache, dry_run=False):
    """One full sync. Returns False if any push failed."""
    state = load_state()
    for info in state["meta"].values():
        info.pop("running", None)  # a cached run state is stale; only trust a fresh listing
    if not dry_run:
        state["meta"].update(list_conversations())  # cached so standalone runs keep titles/pins
        if state.get("worker_url") != cfg["worker_url"]:
            state.update(worker_url=cfg["worker_url"], hashes={})
    payloads, prune, read_err = [], [], False
    for cid, transcript in discover(BRAIN, state["meta"], int(cfg.get("max_recent", 15)), int(cfg.get("max_pinned", 25)),
                                    cache, prune):
        try:  # dry runs always build full payloads for the summary
            payload = build_payload(cid, transcript, state["meta"], cache, None if dry_run else state["hashes"].get(cid))
        except OSError as e:  # e.g. file locked mid-write: report failure so the change is retried, never dropped
            log(f"read failed for {cid}: {e}")
            read_err = True
            continue
        if payload:
            payloads.append(payload)
    if dry_run:
        for p in payloads:
            status = "unchanged" if state["hashes"].get(p["id"]) == p["content_hash"] else "changed"
            log(f"{p['id']} [{status}] pinned={p['pinned']} msgs={len(p['messages'])} artifacts={len(p['artifacts'])} :: {p['title']}")
        log(f"dry run: {len(payloads)} conversation(s), {len(prune)} inactive subagent(s) to prune, nothing sent")
        return
    post = lambda d: call("/api/sync/push", d)
    pushed = push_changed(payloads, state, post)
    save_state(state)
    pulled = pull_replies(call, BRAIN)  # before pruning, which also deletes mobile replies
    pruned = prune_remote(prune, state, cache, post)
    if pruned:
        save_state(state)
    if pushed or pulled or pruned:
        log(f"pushed {pushed} conversation(s), pulled {pulled} mobile message(s), pruned {pruned} subagent(s)")
    if read_err:
        cache[":read_err"] = True  # tells watch_when_open to retry on the next tick
        return False
    return all(state["hashes"].get(p["id"]) == p["content_hash"] for p in payloads)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=HERE / "config.json")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="single sync (default)")
    mode.add_argument("--watch", action="store_true", help="poll until Ctrl+C")
    ap.add_argument("--when-open", action="store_true",
                    help="with --watch: fast sync while Antigravity is running, near-idle otherwise")
    ap.add_argument("--dry-run", action="store_true", help="local parse summary, no network")
    args = ap.parse_args(argv)
    if args.when_open and not args.watch:
        ap.error("--when-open requires --watch")
    try:
        cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))  # -sig: PowerShell BOM
    except (OSError, ValueError) as e:
        if not args.dry_run:
            log(f"cannot load config {args.config}: {e}")
            return 1
        cfg = {}
    LITERAL_SECRETS[:] = [t for t in (cfg.get("sync_token"),) if t]
    if args.dry_run:
        return loop(cfg, None, args)
    lock = acquire_lock()
    if lock is None:
        log(f"another sync instance holds {STATE_FILE.with_name(LOCK_NAME)}; exiting")
        return 0
    try:
        return loop(cfg, make_client(cfg), args)
    finally:
        release_lock(lock)


def loop(cfg, call, args):
    cache = {}
    try:
        if args.when_open and not args.dry_run:
            watch_when_open(cfg, call, cache)  # runs until interrupted
        while True:
            try:
                run_cycle(cfg, call, cache, args.dry_run)
            except Exception as e:
                log(f"sync error: {type(e).__name__}: {e}")
                if not args.watch:
                    return 1
            if not args.watch or args.dry_run:
                return 0
            time.sleep(max(2, float(cfg.get("poll_seconds", 10))))
    except KeyboardInterrupt:
        log("stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
