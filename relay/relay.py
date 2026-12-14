#!/usr/bin/env python3
"""Antigravity Plan relay: run queued mobile chat turns through the local `agy` CLI. Stateless, stdlib only."""
import argparse, json, os, re, shutil, socket, subprocess, sys, tempfile, time, traceback, urllib.error, urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK_FILE = HERE / ".relay.lock"
INFO_SECS, INFO_RETRY_SECS, ACTIVE_WINDOW, MAX_BACKOFF = 900, 60, 300, 30
# Keeps a worst-case job (turn + grace + usage + completion) inside the Worker's claim window; cleanup runs after completion.
# CLAIM_SLACK is reserved from the claim window the Worker sends (claim_ttl_ms); USAGE_BUDGET is the share after which
# the post-turn usage refresh is skipped.
KILL_GRACE, CLEAN_SECS, JOB_USAGE_SECS, CLAIM_SLACK, MIN_TURN_SECS, USAGE_BUDGET = 8, 15, 5, 35, 15, 0.75
MAX_MODELS, USAGE_CAP = 64, 500
ROLES, LOG_FILE, LOG_CAP = ("cloud", "pc"), HERE / "relay.log", 1_000_000
LOG_STREAM = [None]  # --log: open relay.log that stdout and stderr point at
STANDBY = {"cloud_online": "cloud relay is online", "pc_disabled": "PC fallback is set to Never in the app",
           "cloud_unhealthy": "this cloud relay is marked failing; the PC fallback takes jobs until agy recovers"}
SAFE_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAFE_CONV = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
TOKEN_ENV = ("AGY_RELAY_TOKEN", "AGY_SYNC_TOKEN")  # never passed on to agy
LITERAL_SECRETS = []  # runtime values (e.g. configured token) always redacted verbatim
SECRETS = [re.compile(p) for p in (  # same list as sync/sync.py; copied so relay/ stands alone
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
    """Never raises: a locked log file or a full disk must not stop the poll loop."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        out = sys.stdout
        if out is None:  # pythonw without --log: no console
            mode = "w" if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_CAP else "a"
            with LOG_FILE.open(mode, encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
            return
        if out is LOG_STREAM[0] and out.tell() > LOG_CAP:  # --log: rotate in place
            out.seek(0)
            out.truncate()
        enc = getattr(out, "encoding", None) or "utf-8"
        print(line.encode(enc, "replace").decode(enc), file=out, flush=True)
    except (OSError, ValueError):  # ValueError: stream already closed
        pass


def default_role(os_name=None):
    return "pc" if (os_name or os.name) == "nt" else "cloud"


def scrub_secrets(text):
    for s in LITERAL_SECRETS:  # literals first, before patterns reshape them
        if s:
            text = text.replace(s, "[REDACTED]")
    for rx in SECRETS:
        text = rx.sub("[REDACTED]", text)
    return text


def concise(text, cap=300):
    """Scrubbed, single-line tail of an error message (scrub before cutting)."""
    return " ".join(scrub_secrets(str(text)).split())[-cap:]


def acquire_lock(path=None):
    """Non-blocking exclusive lock; returns an fd, or None if another instance holds it."""
    fd = os.open(path or LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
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


def load_config(path=None, env=None, role=None):
    env = os.environ if env is None else env
    found = Path(path) if path else next((p for p in (HERE / "config.json", HERE.parent / "sync" / "config.json") if p.is_file()), None)
    try:
        cfg = json.loads(found.read_text(encoding="utf-8-sig")) if found else {}
    except (OSError, ValueError) as e:
        raise SystemExit(f"cannot load config {found}: {e}")
    url = str(env.get("AGY_BRIDGE_URL") or cfg.get("worker_url") or "").rstrip("/")
    token = str(env.get("AGY_RELAY_TOKEN") or env.get("AGY_SYNC_TOKEN") or cfg.get("relay_token") or cfg.get("sync_token") or "")
    parsed = urllib.parse.urlparse(url)
    if not parsed.hostname or parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")):
        raise SystemExit("worker_url must use https (http allowed for localhost only)")
    if not token:
        raise SystemExit("no token: set relay_token or sync_token in the config, or AGY_RELAY_TOKEN")
    agy = env.get("AGY_BIN") or cfg.get("agy_bin") or "agy"
    role = role or env.get("AGY_RELAY_ROLE") or cfg.get("role") or default_role()
    if role not in ROLES:
        raise SystemExit("role must be cloud or pc")
    return {"worker_url": url, "token": token, "agy_bin": shutil.which(agy) or agy, "role": role,
            "host": str(env.get("AGY_RELAY_HOST") or cfg.get("host") or socket.gethostname())[:80]}


def run_agy(agy_bin, args, timeout, **kw):
    if "input" not in kw:
        kw["stdin"] = subprocess.DEVNULL  # never wait on an interactive prompt
    return subprocess.run([agy_bin, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          shell=False, env={k: v for k, v in os.environ.items() if k not in TOKEN_ENV},
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kw)  # no console flashes under pyw


def parse_models(text):
    """`<slug>\\t<display name>` lines -> [{id, name}], deduplicated."""
    found = {}
    for line in text.splitlines():
        slug, tab, name = line.partition("\t")
        slug = slug.strip()
        if tab and SAFE_MODEL.fullmatch(slug) and slug.lower() not in ("id", "slug", "model"):
            found.setdefault(slug, {"id": slug, "name": name.split("\t")[0].strip()[:100] or slug})
    return list(found.values())[:MAX_MODELS]


def list_agy_models(agy_bin):
    res = run_agy(agy_bin, ["models"], 30)
    if res.returncode:
        raise RuntimeError(f"agy models failed: {concise(res.stderr or res.stdout)}")
    return parse_models(res.stdout)


def parse_usage(text):
    """Tab-separated quota rows -> 'Group: 41% wk / 39% 5h | ...'; percentages are shown as agy reports them."""
    groups, group = {}, ""
    for line in text.splitlines():
        cells = [c.strip() for c in line.split("\t")]
        if len(cells) < 2:
            continue
        group = cells[0] or group  # a blank first cell continues the previous group
        rest = " ".join(cells[1:])
        percents = re.findall(r"\d+(?:\.\d+)?%", rest)
        if not group or not percents:
            continue
        weekly = re.search(r"(?i)week|\bwk\b|\b7[\s-]?d", rest)
        hourly = re.search(r"(?i)\b5[\s-]?h|five[\s-]?hour", rest)
        windows = groups.setdefault(group, {})
        if weekly and not hourly:
            windows["wk"] = percents[0]
        elif hourly and not weekly:
            windows["5h"] = percents[0]
        else:  # one row per group: weekly column, then 5-hour column
            windows.update(zip(("wk", "5h"), percents))
    return " | ".join(f"{name}: " + " / ".join(f"{w[k]} {k}" for k in ("wk", "5h") if k in w)
                      for name, w in groups.items())[:USAGE_CAP]


def get_agy_usage(agy_bin, timeout=30):
    """'' when unavailable: usage is informational and never fails a job."""
    try:
        res = run_agy(agy_bin, ["usage"], timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return "" if res.returncode else scrub_secrets(parse_usage(res.stdout))


def format_prompt(system, turns):
    said = [(t.get("role"), "\n\n".join(t.get("texts") or [])) for t in turns]
    latest = said.pop()[1] if said and said[-1][0] == "user" else ""
    parts = [system.strip()]
    if said:
        parts.append("=== Conversation so far ===")
        parts += [f"[{'User' if role == 'user' else 'Assistant'}]\n{text}" for role, text in said]
    parts += ["=== Latest user message ===", latest,
              "Reply to the latest user message in plain text. This chat is read-only: do not invoke any tools, "
              "run shell commands, or read, write, or search files."]
    return "\n\n".join(parts)


def parse_events(stdout):
    """NDJSON -> (conversation id or '', result event or {})."""
    conv_id, result = "", {}
    for line in stdout.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("event") or rec.get("type")
        nested = rec.get(kind) if isinstance(kind, str) else None
        data = {**rec, **(nested if isinstance(nested, dict) else {})}
        if kind == "init":
            conv_id = str(data.get("conversation_id") or data.get("conv_id") or data.get("conversationId") or "")
        elif kind == "result":
            result = data
    return conv_id, result


def clean_conversation(agy_bin, conv_id):
    """Deletes an ephemeral agy chat so they do not pile up on disk; never raises."""
    if isinstance(conv_id, str) and SAFE_CONV.fullmatch(conv_id):
        try:
            run_agy(agy_bin, ["conversations", "clean", "--yes", conv_id], CLEAN_SECS)
        except (OSError, subprocess.SubprocessError):
            pass


def run_agy_turn(agy_bin, model, prompt, timeout_secs=180, defer_clean=False):
    """One headless turn in an empty directory -> {reply, error, duration, usage}; secrets scrubbed.
    defer_clean=True skips cleanup and adds conv_id, so the caller can clean_conversation() after reporting."""
    if not isinstance(model, str) or not SAFE_MODEL.fullmatch(model):
        raise ValueError(f"invalid model id: {model!r}")
    args = ["--model", model, "--disable-slash-commands",
            "--settings", json.dumps({"toolPermission": "strict", "allowNonWorkspaceAccess": False}),
            "--input-format", "stream-json", "--output-format", "stream-json", "--print-timeout", f"{timeout_secs}s"]
    out = {"reply": "", "error": "", "duration": None, "usage": None}
    conv_id = ""
    with tempfile.TemporaryDirectory(prefix="agy-relay-") as cwd:
        try:
            res = run_agy(agy_bin, args, timeout_secs + KILL_GRACE, cwd=cwd,
                          input=json.dumps({"event": "user", "message": {"content": prompt}}) + "\n")
            conv_id, result = parse_events(res.stdout)
            reply, err = str(result.get("response") or "").strip(), result.get("error")
            err = err.get("message") if isinstance(err, dict) else err
            out.update(duration=result.get("duration_seconds"), usage=result.get("usage"))
            if res.returncode or result.get("status") != "SUCCESS" or not reply:
                why = err or res.stderr.strip() or f"exit {res.returncode}, status {result.get('status') or 'missing'}"
                what = "agy returned an empty response" if result.get("status") == "SUCCESS" and not reply else "agy failed"
                out["error"] = f"{what}: {concise(why, 240)}"
            else:
                out["reply"] = scrub_secrets(reply)
        except subprocess.TimeoutExpired as e:
            partial = e.stdout or ""
            conv_id = parse_events(partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial)[0]
            out["error"] = f"agy timed out after {timeout_secs}s"
        except OSError as e:
            out["error"] = f"cannot run agy: {concise(e)}"
        except BaseException:
            clean_conversation(agy_bin, conv_id)  # nobody else will see conv_id
            raise
    if defer_clean:
        out["conv_id"] = conv_id
    else:
        clean_conversation(agy_bin, conv_id)
    return out


def make_client(cfg):
    def call(path, data):
        req = urllib.request.Request(cfg["worker_url"] + path, data=json.dumps(data).encode(), headers={
            "Content-Type": "application/json", "User-Agent": "agy-mobile-relay/1.0", "Authorization": "Bearer " + cfg["token"]})
        with urllib.request.urlopen(req, timeout=30) as res:
            return json.load(res)
    return call


class Relay:
    def __init__(self, cfg, call, idle_poll=5, active_poll=2, heartbeat=120, timeout=180, clock=time.monotonic, sleep=time.sleep):
        self.cfg, self.call, self.clock, self.sleep = cfg, call, clock, sleep
        self.idle_poll, self.active_poll, self.heartbeat, self.timeout = idle_poll, active_poll, heartbeat, timeout
        self.models, self.usage, self.sent, self.failures, self.standby = [], "", None, 0, None
        self.info_due = self.beat_at = self.job_at = float("-inf")
        # health: probe result waiting for the next heartbeat. Failures are sent when they change; every
        # successful probe is sent, so the Worker retries a relay it benched for failed jobs once per INFO_SECS.
        self.health, self.probed = None, None

    def refresh_info(self):
        if self.clock() < self.info_due:
            return
        wait = INFO_SECS
        try:
            self.models = list_agy_models(self.cfg["agy_bin"])
            health = {"healthy": True} if self.models else {"healthy": False, "health_error": "agy listed no models"}
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            log(f"model listing failed: {concise(e)}")
            health = {"healthy": False, "health_error": concise(e, 180)}
        if health["healthy"] or health != self.probed:
            self.health = health
        self.probed = health
        if not self.models or not health["healthy"]:
            wait = INFO_RETRY_SECS
        self.usage = get_agy_usage(self.cfg["agy_bin"]) or self.usage
        self.info_due = self.clock() + wait

    def snapshot(self):
        return json.dumps(self.models), self.usage

    def poll(self, check=False):
        """One poll: full heartbeat when due or changed, otherwise only the role (no D1 writes)."""
        now, snap, data = self.clock(), self.snapshot(), {"role": self.cfg["role"]}
        health = self.health
        beat = snap != self.sent or now - self.beat_at >= self.heartbeat or bool(health)
        if beat:
            data.update(heartbeat=True, host=self.cfg["host"], **(health or {}))
            if self.models:  # an empty listing is a failure: keep what the Worker already has
                data["models"] = self.models
            if self.usage:
                data["usage"] = self.usage
        res = self.call("/api/relay/poll", {**data, "check": True} if check else data)
        if beat:
            self.sent, self.beat_at = snap, now
            if self.health is health:
                self.health = None
        standby = res.get("standby")
        if not check and standby != self.standby:  # log changes only
            log(f"standby: {STANDBY.get(standby, standby)}" if standby else "standby ended; taking jobs")
            self.standby = standby
        return res.get("job")

    def run_job(self, job):
        """Run the turn, report it, then clean up the agy chat (cleanup never delays the reply)."""
        held = {}
        try:
            self._run_and_complete(job, held)
        finally:
            clean_conversation(self.cfg["agy_bin"], held.get("conv_id"))

    def _run_and_complete(self, job, held):
        model, started, ttl = job.get("model"), self.clock(), job.get("claim_ttl_ms")
        budget = ttl / 1000 if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0 else None
        timeout = min(self.timeout, max(MIN_TURN_SECS, int(budget) - CLAIM_SLACK)) if budget else self.timeout
        log(f"job {job.get('id')} on {model} (timeout {timeout}s)")
        try:
            result = run_agy_turn(self.cfg["agy_bin"], model, format_prompt(job.get("system") or "", job.get("turns") or []),
                                  timeout, defer_clean=True)
            held["conv_id"] = result.pop("conv_id", "")
        except Exception as e:  # always answer the job, so the phone is not left waiting
            result = {"reply": "", "error": concise(f"{type(e).__name__}: {e}"), "duration": None}
        if budget is None or self.clock() - started < USAGE_BUDGET * budget:  # near the deadline, the next refresh picks it up
            self.usage = get_agy_usage(self.cfg["agy_bin"], JOB_USAGE_SECS) or self.usage
        body = {"id": job.get("id"), "role": self.cfg["role"]}
        if result["error"]:
            body["error"] = result["error"]
            log(result["error"])
        else:
            took = result.get("duration")
            label = "PC" if self.cfg["role"] == "pc" else "Cloud"
            body.update(reply=result["reply"], meta=f"Antigravity Plan ({label}) · {model}" +(f" · {took:.0f}s" if isinstance(took, (int, float)) else ""))
        if self.usage:
            body["usage"] = self.usage
        for attempt in range(3):  # completion is idempotent on the Worker
            try:
                self.call("/api/relay/complete", body)
                self.sent = self.snapshot()
                break
            except (OSError, ValueError) as e:
                log(f"complete failed: {concise(e)}")
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    break
                if attempt < 2:
                    self.sleep(2 ** attempt)

    def cycle(self):
        self.refresh_info()
        job = self.poll()
        if job:
            self.run_job(job)
            self.job_at = self.clock()
        return bool(job)

    def step(self):
        """cycle() that survives errors; returns False on failure."""
        try:
            self.cycle()
        except Exception as e:
            self.failures += 1
            log(f"poll failed: {type(e).__name__}: {concise(e)}")
            return False
        self.failures = 0
        return True

    def delay(self):
        if self.failures:
            return min(MAX_BACKOFF, self.idle_poll * 2 ** min(self.failures - 1, 10))
        if self.standby:
            return self.idle_poll
        return self.active_poll if self.clock() - self.job_at < ACTIVE_WINDOW else self.idle_poll


def check(relay):
    """Diagnose sign-in, models, usage, and Worker access without claiming a job."""
    agy = relay.cfg["agy_bin"]

    def models():
        found = list_agy_models(agy)
        if not found:
            raise RuntimeError("no models listed")
        return ", ".join(m["id"] for m in found)

    def login():
        res = run_agy(agy, ["login", "--status"], 30)
        if res.returncode:
            raise RuntimeError(concise(res.stderr or res.stdout) or "not signed in")
        return "signed in"

    def worker():
        relay.call("/api/relay/poll", {"check": True, "role": relay.cfg["role"]})
        return "reachable, token accepted"

    ok = True
    for name, probe in (("agy login", login), ("agy models", models), ("agy usage", lambda: get_agy_usage(agy) or "unavailable"), ("worker", worker)):
        try:
            log(f"OK   {name}: {probe()}")
        except Exception as e:
            ok = False
            log(f"FAIL {name}: {concise(e)}")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="one poll+job cycle, then exit")
    mode.add_argument("--check", action="store_true", help="test agy and Worker connectivity, then exit")
    ap.add_argument("--role", choices=ROLES, help="cloud = primary, pc = fallback (default: pc on Windows, else cloud)")
    ap.add_argument("--log", action="store_true", help="write to relay.log instead of the console")
    ap.add_argument("--idle-poll", type=float, default=5)
    ap.add_argument("--active-poll", type=float, default=2)
    ap.add_argument("--heartbeat", type=float, default=120)
    ap.add_argument("--timeout", type=int, default=180)
    args = ap.parse_args(argv)
    if args.log:  # hidden task: stdout, stderr and tracebacks all go to relay.log (rotated by log())
        try:
            LOG_STREAM[0] = LOG_FILE.open("a", encoding="utf-8", errors="replace")
        except OSError:
            LOG_STREAM[0] = None  # log() then appends per line, and gives up quietly if that fails too
        sys.stdout = sys.stderr = LOG_STREAM[0]
    try:
        cfg = load_config(args.config, role=args.role)
    except SystemExit as e:
        if args.log or not sys.stdout:
            log(f"startup failed: {e}")
        raise
    LITERAL_SECRETS[:] = [cfg["token"]]
    relay = Relay(cfg, make_client(cfg), args.idle_poll, args.active_poll, args.heartbeat, args.timeout)
    if args.check:
        return check(relay)
    lock = acquire_lock()
    if lock is None:  # the 10-minute restart trigger hits this constantly; keep relay.log quiet
        if not args.log:
            log(f"another relay instance holds {LOCK_FILE}; exiting")
        return 0
    try:
        if args.once:
            return 0 if relay.step() else 1
        log(f"{cfg['role']} relay started for {cfg['worker_url']}")
        while True:
            relay.step()
            time.sleep(relay.delay())
    except KeyboardInterrupt:
        log("stopped")
        return 0
    finally:
        release_lock(lock)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # record fatal errors before exit (SystemExit/KeyboardInterrupt pass through)
        log(traceback.format_exc())
        raise
