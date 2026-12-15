#!/usr/bin/env python3
"""Mac check-in for the n8n triage queue. Advisory only; fails open.

Every failure path exits 0 and does nothing: no n8n, no model server, low
battery, memory pressure, another run in progress. n8n owns the queue, leases
and validation; this client only claims, infers, pre-validates and submits.

  checkin.py                     # normal run (launchd)
  checkin.py --dry-run JOB.json  # infer on a local job file, print, no n8n
"""
import fcntl, json, os, re, socket, subprocess, sys, threading, time, urllib.request
from pathlib import Path

N8N = os.environ.get("TRIAGE_N8N_URL", "")  # triage webhook base URL
OLLAMA = os.environ.get("TRIAGE_OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("TRIAGE_MODEL", "qwen3.6:35b-a3b")
KEYCHAIN_SERVICE = "pr-triage-n8n"
MAX_JOBS, BUDGET_S, INFER_TIMEOUT_S, HEARTBEAT_S = 3, 25 * 60, 8 * 60, 5 * 60
MIN_BATTERY, MIN_FREE_MEM_PCT = 40, 25
LOG = Path.home() / "Library/Logs/pr-triage/checkin.log"
LOCK = Path.home() / "Library/Caches/pr-triage.lock"
# Raw replies of results not sent, for diagnosis. Local only; never sent.
REJECTED = LOG.parent / "rejected"
REJECTED_KEEP = 20

# Mirrors n8n's validateModelResult (fluxcd apps/tools/n8n/triage/rules.js).
# A result n8n would reject is not sent; a reason n8n would keep is not dropped.
VERDICTS = ("low", "review", "block")
BODY_KEYS = ("job_id", "lease_token", "head_sha", "model", "model_digest",
             "verdict", "confidence", "reasons", "summary")
OPTIONAL_KEYS = ("resolve",)  # sent only when present in the pre-validated result
REASON_CODE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_REASONS, CODE_MAX, EVIDENCE_MIN, EVIDENCE_MAX, SUMMARY_MAX = 3, 40, 12, 2000, 600
MAX_RESOLVE, RESOLVE_MAX, SUMMARY_MIN_CUT = 3, 200, 300
# Codes that name no finding: format placeholders echoed from the prompt, and
# bare rule ids. Sent as UNLABELLED; the reason and its evidence are kept.
PLACEHOLDER_CODE = re.compile(r"^(?:kebab-case|code|reason|rule|label|r(?:[1-9]|1[0-2]))?$")
UNLABELLED = "unlabelled"
DIGEST = re.compile(r"^[0-9a-f]{64}$")
# JavaScript's \s and String.prototype.trim() whitespace, which differs from
# Python's (no \x1c-\x1f or \x85; adds U+FEFF).
JS_WS = "\t\n\v\f\r \U000000a0\U00001680\U00002000-\U0000200a\U00002028\U00002029\U0000202f\U0000205f\U00003000\U0000feff"

SYSTEM = """You review one dependency-update PR for a home Kubernetes GitOps repo. Advisory only; a human merges.
Deterministic rule findings are included; do not contradict a rule marked blocked.
Reply with ONLY JSON: {"verdict":"low|review|block","confidence":0.0-1.0,
"reasons":[{"code":"<label>","evidence":"<exact quote copied from the payload>"}],"resolve":["<check or action>"],"summary":"<=500 chars"}
low = routine; safe to merge without reading release notes.
review = a human should read before merging (majors, breaking changes, migrations, API removals, storage/cluster components).
block = should not merge as-is (incompatible, will fail to start, data-format change).
Each code is a short kebab-case label naming the finding, e.g. patch-only-bugfixes, breaking-api-change, crd-change, needs-db-migration. A code must never be the word kebab-case or a rule id such as R1.
Give resolve only when the verdict is review or block: up to 3 short, concrete things a reviewer must check or do before merging, each at most 200 characters. For low, omit resolve or give [].
Keep the summary to at most 500 characters.
Evidence rules: give at most 3 reasons. Each evidence string must be ONE complete line or sentence copied character-for-character from the payload, keeping backticks, markdown and arrows exactly as written. Never shorten with '...', never paraphrase, never join lines. If unsure, choose review."""
# Not sent: Ollama's MLX runner rejects "format" (501). Kept as the shape n8n validates.
SCHEMA = {"type": "object", "required": ["verdict", "confidence", "reasons", "summary"],
          "properties": {"verdict": {"enum": ["low", "review", "block"]}, "confidence": {"type": "number"},
                         "reasons": {"type": "array", "items": {"type": "object", "required": ["code", "evidence"],
                                     "properties": {"code": {"type": "string"}, "evidence": {"type": "string"}}}},
                         "resolve": {"type": "array", "items": {"type": "string"}},
                         "summary": {"type": "string"}}}


def log(msg):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 5_000_000:
            LOG.write_text("")
        with LOG.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def http(method, url, body=None, token=None, timeout=10):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None, h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True, timeout=10).stdout


def preflight():
    batt = sh("pmset", "-g", "batt")
    if "Battery Power" in batt:
        m = re.search(r"(\d+)%", batt)
        if m and int(m.group(1)) < MIN_BATTERY:
            return "battery low", None
    tags = http("GET", OLLAMA + "/api/tags", timeout=3)
    model = next((m for m in tags.get("models", []) if m["name"] == MODEL), None)
    if not model:
        return "model not present locally", None
    if "cloud" in MODEL or model.get("remote_host") or model.get("remote_model"):
        return "refusing a cloud/remote model", None
    loaded = any(m["name"] == MODEL for m in http("GET", OLLAMA + "/api/ps", timeout=3).get("models", []))
    free = sh("sysctl", "-n", "kern.memorystatus_level").strip()
    if not loaded and free.isdigit() and int(free) < MIN_FREE_MEM_PCT:
        return "memory pressure (free %s%%)" % free, None
    digest = str(model.get("digest", "")).removeprefix("sha256:")
    if not DIGEST.match(digest):
        return "model digest is not 64 hex", None
    return None, digest


def extract_json(s):
    """Parse a JSON object from model text (fences/prose tolerated). None if absent."""
    s = re.sub(r"^```(?:json)?|```$", "", s.strip(), flags=re.M).strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    start = s.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(s)):
            depth += {"{": 1, "}": -1}.get(s[i], 0)
            if depth == 0:
                try:
                    return json.loads(s[start:i + 1])
                except ValueError:
                    break
        start = s.find("{", start + 1)
    return None


def infer_reply(payload_text):
    """(the model's reply text, extract_json of it: None when no JSON)."""
    body = {"model": MODEL, "stream": False, "think": False, "keep_alive": "10m",
            "options": {"temperature": 0, "num_ctx": 32768},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": payload_text}]}
    d = http("POST", OLLAMA + "/api/chat", body, timeout=INFER_TIMEOUT_S)
    text = d.get("message", {}).get("content", "")
    return text, extract_json(text)


def infer(payload_text):
    out = infer_reply(payload_text)[1]
    return out if isinstance(out, dict) else {}


def js_len(s):
    """String length as JavaScript counts it (UTF-16 code units)."""
    return len(s.encode("utf-16-le")) // 2


def js_slice(s, n):
    """The longest prefix of s no longer than n UTF-16 code units."""
    out, used = [], 0
    for ch in s:
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > n:
            break
        out.append(ch)
    return "".join(out)


def js_trim(s):
    """String.prototype.trim(), with JavaScript's whitespace set."""
    return re.sub("^[%s]+|[%s]+$" % (JS_WS, JS_WS), "", s)


def cut_words(s, n, suffix=""):
    """s cut to at most n UTF-16 code units at a word boundary, plus suffix.

    Only a single word longer than n is cut inside the word.
    """
    if js_len(s) <= n:
        return s
    room = n - js_len(suffix)
    head = js_slice(s, room)
    if not re.match("[%s]" % JS_WS, s[len(head):len(head) + 1]):
        m = re.search("^(.*)[%s]" % JS_WS, head, flags=re.S)
        head = m.group(1) if m and js_trim(m.group(1)) else head
    return js_trim(head) + suffix


def norm_md(s):
    """n8n's normMd: applied to both evidence and payload."""
    s = "" if s is None else str(s)
    s = re.sub("&#8203;|&#x200b;|\U0000200b", "", s, flags=re.I)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"[`*|>#]", " ", s)
    s = s.replace("\U00002192", "->")
    return re.sub("[%s]+" % JS_WS, " ", s).strip(" ").lower()


def norm_code(code):
    """A reason code in n8n's kebab-case form; UNLABELLED for a placeholder.

    The model often answers with rule IDs or prose ("R6 keyword hit"), which
    n8n would reject. Lower-case it, turn each run of other characters into
    one "-", trim "-" from both ends, then cut to CODE_MAX and trim again.
    What is left is UNLABELLED if it names nothing: empty (or not a string),
    a format placeholder such as "kebab-case", or a bare rule id ("r6").
    """
    code = code if isinstance(code, str) else ""
    code = re.sub(r"[^a-z0-9]+", "-", code.lower()).strip("-")
    code = code[:CODE_MAX].rstrip("-")
    return UNLABELLED if PLACEHOLDER_CODE.match(code) else code


def norm_resolve(items, verdict):
    """The resolve items n8n will show: trimmed non-empty strings, each cut
    at a word boundary to RESOLVE_MAX, at most MAX_RESOLVE; [] for "low"."""
    if verdict == "low" or not isinstance(items, list):
        return []
    items = [js_trim(i) for i in items if isinstance(i, str)]
    return [cut_words(i, RESOLVE_MAX) for i in items if i][:MAX_RESOLVE]


def trim_summary(s):
    """s within SUMMARY_MAX, never cut mid-word.

    Over the limit, cut after the last sentence end (". ", "! ", "? ") that
    fits, if one falls after SUMMARY_MIN_CUT; else at the last space, adding an ellipsis.
    """
    if js_len(s) <= SUMMARY_MAX:
        return s
    head = js_slice(s, SUMMARY_MAX + 1)  # one more, to see the space after a final "."
    ends = [m.end(1) for m in re.finditer("([.!?])(?=[%s])" % JS_WS, head)]
    ends = [e for e in ends if SUMMARY_MIN_CUT < js_len(head[:e]) <= SUMMARY_MAX]
    if ends:
        return head[:ends[-1]]
    return cut_words(s, SUMMARY_MAX, "\U00002026")


def reason_drop(r, hay):
    """Why n8n would drop this reason (one label per check), or None to keep it."""
    if not isinstance(r, dict):
        return "bad-type"
    code, ev = norm_code(r.get("code")), r.get("evidence")
    if not (code and js_len(code) <= CODE_MAX and REASON_CODE.match(code)):
        return "bad-code"
    if not isinstance(ev, str):
        return "bad-type"
    if js_len(ev) > EVIDENCE_MAX:
        return "too-long"
    if "..." in ev or "\U00002026" in ev:
        return "elided"
    n = norm_md(ev)
    if js_len(n) < EVIDENCE_MIN:
        return "too-short"
    if n not in hay:
        return "not-in-payload"
    return None


def keep_reason(r, hay):
    """True when n8n would keep this reason (with its code normalised)."""
    return reason_drop(r, hay) is None


def diag_confidence(out):
    """The reply's confidence as a finite float, for the log only; else None."""
    try:
        conf = float(out.get("confidence", 0))
    except Exception:
        return None
    return conf if conf == conf and conf not in (float("inf"), float("-inf")) else None


def count_drops(why, drops):
    """Record reason_drop labels in why: kept (capped) and dropped by label."""
    why["kept"] = min(drops.count(None), MAX_REASONS)
    for d in drops:
        if d:
            why["dropped"][d] = why["dropped"].get(d, 0) + 1


def prevalidate(out, payload_text):
    """The model's verdict fields as n8n will accept them, or None."""
    return judge(out, payload_text)[0]


def judge(out, payload_text):
    """(prevalidate's result, why). why is for diagnostics only.

    why["reply"] names the check that rejected the reply ("not-json" when
    extract_json found nothing, else "not-object", "bad-verdict",
    "no-reasons", "bad-confidence"), or is None when accepted. given/kept
    count the reasons; dropped counts each dropped reason by reason_drop's
    label. verdict and confidence are present only when they parsed. Never
    holds payload or reply text.
    """
    why = {"reply": None, "given": 0, "kept": 0, "dropped": {}}
    if not isinstance(out, dict):
        why["reply"] = "not-json" if out is None else "not-object"
        return None, why
    given = out.get("reasons")
    given = given if isinstance(given, list) else []
    why["given"] = len(given)
    if out.get("verdict") in VERDICTS:
        why["verdict"] = out["verdict"]
    conf = diag_confidence(out)
    if conf is not None:
        why["confidence"] = conf
    hay = norm_md(payload_text)
    # The checks below decide, in their original order; why only records
    # which one failed.
    if out.get("verdict") not in VERDICTS:
        why["reply"] = "bad-verdict"
        try:  # diagnostics only: the reasons were never checked here before
            count_drops(why, [reason_drop(r, hay) for r in given])
        except Exception:
            pass
        return None, why
    drops = [reason_drop(r, hay) for r in given]
    count_drops(why, drops)
    reasons = [{"code": norm_code(r.get("code")), "evidence": r["evidence"]}
               for r, d in zip(given, drops) if d is None][:MAX_REASONS]
    why["kept"] = len(reasons)
    if not reasons:
        why["reply"] = "no-reasons"
        return None, why
    try:
        conf = float(out.get("confidence", 0))
    except (TypeError, ValueError):
        why["reply"] = "bad-confidence"
        return None, why
    if conf != conf or conf in (float("inf"), float("-inf")):
        why["reply"] = "bad-confidence"
        return None, why
    summary = out.get("summary", "")
    v = {"verdict": out["verdict"], "confidence": max(0.0, min(1.0, conf)), "reasons": reasons,
         "summary": trim_summary(summary if isinstance(summary, str) else str(summary))}
    resolve = norm_resolve(out.get("resolve"), out["verdict"])
    if resolve:
        v["resolve"] = resolve
    unlabelled = sum(r["code"] == UNLABELLED for r in reasons)
    if unlabelled:
        log("%d reason code(s) named no finding; sent as %s" % (unlabelled, UNLABELLED))
    return v, why


def describe(why):
    """judge's why on one line: labels, counts, and verdict/confidence if parsed."""
    parts = [why["reply"] or "accepted", "reasons: %d kept / %d given" % (why["kept"], why["given"])]
    if why["dropped"]:
        drops = sorted(why["dropped"].items(), key=lambda kv: (-kv[1], kv[0]))
        parts.append("dropped: " + ", ".join("%s\u00d7%d" % kv for kv in drops))
    vc = (["verdict=%s" % why["verdict"]] if "verdict" in why else []) + (
        ["confidence=%g" % why["confidence"]] if "confidence" in why else [])
    if vc:
        parts.append(" ".join(vc))
    return "; ".join(parts)


_save_failed = False


def save_rejected(job, digest, attempt, text, why):
    """Keep a rejected reply under REJECTED, newest REJECTED_KEEP only. Never raises.

    Holds the model's reply text (which may quote the payload) and judge's
    why, with the job's id, PR, head SHA, model and digest; never the
    payload, the token or the lease. Directory 0700, files 0600.
    """
    global _save_failed
    try:
        REJECTED.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(str(REJECTED), 0o700)
        name = "%s-%d.json" % (re.sub(r"[^A-Za-z0-9_.-]", "_", str(job.get("id"))), attempt)
        rec = {"job_id": job.get("id"), "pr": job.get("pr"), "head_sha": job.get("head_sha"),
               "model": MODEL, "model_digest": digest, "attempt": attempt,
               "time": time.strftime("%Y-%m-%dT%H:%M:%S"), "why": why,
               "reply": text if isinstance(text, str) else str(text)}
        data = json.dumps(rec, indent=1, default=str)
        fd = os.open(str(REJECTED / name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(fd, 0o600)
            f.write(data)
        files = sorted(REJECTED.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        for old in files[REJECTED_KEEP:]:
            old.unlink()
    except Exception as e:
        if not _save_failed:
            _save_failed = True
            log("could not save a rejected reply: %s" % e)


def why_not(out, payload_text):
    """judge's why for a reply not used; diagnostics only, never raises."""
    try:
        return judge(out, payload_text)[1]
    except Exception:
        return {"reply": "unknown", "given": 0, "kept": 0, "dropped": {}}


def report_drop(job, digest, attempt, text, why, what):
    """Log why a reply was not used, and keep it locally. Never raises."""
    try:
        log("job %s pr %s: %s (%s)" % (job.get("id"), job.get("pr"), what, describe(why)))
    except Exception:
        pass
    save_rejected(job, digest, attempt, text, why)


def result_body(job, lease, digest, out):
    """The /result body: exactly BODY_KEYS, plus any OPTIONAL_KEYS out has."""
    body = {"job_id": job["id"], "lease_token": lease, "head_sha": job["head_sha"],
            "model": MODEL, "model_digest": digest}
    body.update(out)
    return {k: body[k] for k in BODY_KEYS + tuple(k for k in OPTIONAL_KEYS if k in out)}


def payload_text(job):
    p = job["payload"]
    return p if isinstance(p, str) else json.dumps(p, indent=1)


def heartbeat(token, lease, stop):
    while not stop.wait(HEARTBEAT_S):
        try:
            http("POST", N8N + "/heartbeat", {"lease_token": lease}, token, timeout=10)
        except Exception as e:
            log("heartbeat failed: %s" % e)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--dry-run":
        job = json.loads(Path(sys.argv[2]).read_text())
        txt = payload_text(job)
        v, why = judge(infer(txt), txt)
        if v is None:
            print("not submitted (%s)" % describe(why), file=sys.stderr)
        print(json.dumps(v, indent=1))
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lockf = LOCK.open("w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    if not N8N:
        return
    start = time.time()
    try:
        skip, digest = preflight()
    except Exception as e:
        log("skip: model server unreachable (%s)" % e)
        return
    if skip:
        log("skip: " + skip)
        return
    try:
        token = sh("security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w").strip()
        if not token:
            log("skip: no token in Keychain")
            return
        claim = http("POST", N8N + "/claim", {"device": socket.gethostname(), "max": MAX_JOBS}, token, timeout=8)
    except Exception as e:
        log("skip: n8n unreachable (%s)" % e)
        return
    jobs, lease = claim.get("jobs", []), claim.get("lease_token")
    if not jobs:
        return
    caff = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    stop = threading.Event()
    threading.Thread(target=heartbeat, args=(token, lease, stop), daemon=True).start()
    try:
        for job in jobs:
            if time.time() - start > BUDGET_S - INFER_TIMEOUT_S:
                log("budget spent; leaving %s to lease expiry" % job["id"])
                break
            txt = payload_text(job)
            t = time.time()
            attempt = 1
            try:
                text, raw = infer_reply(txt)
                if not (isinstance(raw, dict) and raw.get("verdict") in VERDICTS):
                    report_drop(job, digest, attempt, text, why_not(raw, txt), "attempt 1 not used; retrying")
                    attempt = 2
                    text, raw = infer_reply(txt)
                out, why = judge(raw, txt)
            except Exception as e:
                log("job %s inference failed: %s" % (job["id"], e))
                continue
            if out is None:
                report_drop(job, digest, attempt, text, why, "not submitted")
                continue
            try:
                res = http("POST", N8N + "/result", result_body(job, lease, digest, out), token, timeout=15)
                res = res if isinstance(res, dict) else {}
                log("job %s pr %s -> %s (%.0fs) accepted=%s reason=%s" % (
                    job["id"], job.get("pr"), out["verdict"], time.time() - t, res.get("accepted"), res.get("reason")))
            except Exception as e:
                log("job %s submit failed: %s" % (job["id"], e))
    finally:
        stop.set()
        caff.terminate()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("unexpected: %r" % e)
    sys.exit(0)
