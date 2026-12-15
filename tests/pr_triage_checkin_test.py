#!/usr/bin/env python3
"""Stdlib tests for the PR-triage check-in client's pre-validation.

The cases mirror n8n's validateModelResult tests, so the client neither sends
a result n8n would reject nor drops a reason n8n would keep.

  python3 tests/pr_triage_checkin_test.py
"""
import importlib.util
import json
import os
import stat
import tempfile
import time
import types
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "files/local-llm/pr_triage_checkin.py"
spec = importlib.util.spec_from_file_location("checkin", SRC)
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
LOGGED = []
c.log = LOGGED.append  # never write the real log from tests

LINE = "Tokens are now issued in the v2 format and might be longer."
PAYLOAD = (
    "TITLE: chore(deps): update example/app docker tag to v1.6.3\n"
    "DIFF:\n-        image: example/app:1.5.8\n+        image: example/app:1.6.3\n"
    "PR BODY (release notes, truncated):\n"
    "##### Breaking Changes\n"
    "- [#&#8203;12850](https://e.test/x) " + LINE + "\n"
    "- The `notes` field is **removed** from all models \U00002192 use `/api/note/`.\n"
    "- Data migration converts existing markdown notes to HTML.\n"
)


def out(**o):
    base = {"verdict": "review", "confidence": 0.8,
            "reasons": [{"code": "api-change", "evidence": LINE}], "summary": "API tokens change format."}
    base.update(o)
    return base


class NormMd(unittest.TestCase):
    def test_benchmark_cases(self):
        # n8n's fixtures/model/payload.json norm_md cases, plus model.test.js's own.
        cases = [
            ("`Foo` \U00002192 **bar** [link](http://x) &#X200B;ok", "foo -> bar link ok"),
            ("  Multi\n\nLine | table > quote # h  ", "multi line table quote h"),
            ("\U0000200bZero\U0000200cwidth", "zero\U0000200cwidth"),
            ("[#&#8203;12850](https://e.test/x) Tokens \U00002192 `v2`", "12850 tokens -> v2"),
            ("A\U0000200bB &#X200B;C", "ab c"),
            (None, ""),
        ]
        for raw, want in cases:
            self.assertEqual(c.norm_md(raw), want, repr(raw))

    def test_js_whitespace(self):
        # JS \s includes U+FEFF and not \x1c; Python's \s is the other way round.
        self.assertEqual(c.norm_md("a\U0000feff\U0000feffb"), "a b")
        self.assertEqual(c.norm_md("a\x1cb"), "a\x1cb")


class Prevalidate(unittest.TestCase):
    def test_verbatim_quote_kept(self):
        v = c.prevalidate(out(), PAYLOAD)
        self.assertEqual(v["reasons"], [{"code": "api-change", "evidence": LINE}])
        self.assertEqual(v["verdict"], "review")

    def test_markdown_only_difference_kept(self):
        plain = "#12850 Tokens are now issued in the v2 format and might be longer"
        self.assertNotIn(plain, PAYLOAD)
        self.assertIsNotNone(c.prevalidate(out(reasons=[{"code": "tokens", "evidence": plain}]), PAYLOAD))
        arrow = "The notes field is removed from all models \U00002192 use /api/note/"
        self.assertIsNotNone(c.prevalidate(out(reasons=[{"code": "notes", "evidence": arrow}]), PAYLOAD))
        # As in n8n, `>` is blanked before the arrow is rewritten, so a typed
        # "->" in evidence doesn't match a "\U00002192" in the payload.
        typed = "The notes field is removed from all models -> use /api/note/"
        self.assertIsNone(c.prevalidate(out(reasons=[{"code": "notes", "evidence": typed}]), PAYLOAD))

    def test_elided_dropped(self):
        for ev in ("Tokens are now issued ... longer", "Tokens are now issued in the v2 format\U00002026",
                   "Tokens are now issued in the v2 format and might be longer..."):
            self.assertIsNone(c.prevalidate(out(reasons=[{"code": "elided", "evidence": ev}]), PAYLOAD), ev)

    def test_too_short_dropped(self):
        self.assertIsNone(c.prevalidate(out(reasons=[{"code": "short", "evidence": "v2 format"}]), PAYLOAD))
        # 12 normalised characters is the minimum.
        self.assertIsNotNone(c.prevalidate(out(reasons=[{"code": "ok", "evidence": "now issued i"}]), PAYLOAD))
        self.assertIsNone(c.prevalidate(out(reasons=[{"code": "ok", "evidence": "now issued "}]), PAYLOAD))

    def test_not_found_dropped_and_others_kept(self):
        fake = {"code": "made-up", "evidence": "Drops support for PostgreSQL 15 entirely."}
        self.assertIsNone(c.prevalidate(out(reasons=[fake]), PAYLOAD))
        v = c.prevalidate(out(reasons=[fake, {"code": "api-change", "evidence": LINE}]), PAYLOAD)
        self.assertEqual([r["code"] for r in v["reasons"]], ["api-change"])

    def test_three_reason_cap(self):
        r = {"code": "api-change", "evidence": LINE}
        bad = {"code": "made-up", "evidence": "Drops support for PostgreSQL 15 entirely."}
        v = c.prevalidate(out(reasons=[bad, r, r, r, r]), PAYLOAD)
        self.assertEqual(len(v["reasons"]), 3)

    def test_code_normalised(self):
        cases = {
            "R6 keyword hit": "r6-keyword-hit",
            "values_key renamed!": "values-key-renamed",
            "API_change": "api-change",
            "--two--dash--": "two-dash",
            "api-change": "api-change",
        }
        for raw, want in cases.items():
            self.assertEqual(c.norm_code(raw), want, raw)
            v = c.prevalidate(out(reasons=[{"code": raw, "evidence": LINE}]), PAYLOAD)
            self.assertEqual(v["reasons"], [{"code": want, "evidence": LINE}], raw)

    def test_long_code_cut_without_trailing_dash(self):
        # 60 characters; normalised, the cut at 40 lands just after a "-".
        sixty = "A" * 39 + " " + "b" * 20
        self.assertEqual(len(sixty), 60)
        self.assertEqual(c.norm_code(sixty), "a" * 39)
        v = c.prevalidate(out(reasons=[{"code": sixty, "evidence": LINE}]), PAYLOAD)
        self.assertEqual(v["reasons"][0]["code"], "a" * 39)
        prose = "Breaking change: the notes API moved to /api/note/ (v537)"
        self.assertEqual(len(prose), 57)
        code = c.norm_code(prose)
        self.assertLessEqual(len(code), 40)
        self.assertFalse(code.endswith("-"))
        self.assertRegex(code, c.REASON_CODE)

    def test_placeholder_code_unlabelled_reason_kept(self):
        # Placeholders and bare rule ids name no finding; the reason and its
        # evidence are still sent, so n8n can verify the quote.
        for code in ("kebab-case", "Kebab Case", "code", "REASON", "rule", "<label>", "", "---", "!!", " ",
                     "R1", "r6", "R12", 42, None):
            self.assertEqual(c.norm_code(code), "unlabelled", repr(code))
            del LOGGED[:]
            v = c.prevalidate(out(reasons=[{"code": code, "evidence": LINE}]), PAYLOAD)
            self.assertEqual(v["reasons"], [{"code": "unlabelled", "evidence": LINE}], repr(code))
            self.assertEqual(LOGGED, ["1 reason code(s) named no finding; sent as unlabelled"], repr(code))
        reasons = [{"code": "kebab-case", "evidence": LINE}, {"code": "api-change", "evidence": LINE},
                   {"code": "R3", "evidence": LINE}]
        del LOGGED[:]
        v = c.prevalidate(out(reasons=reasons), PAYLOAD)
        self.assertEqual([r["code"] for r in v["reasons"]], ["unlabelled", "api-change", "unlabelled"])
        self.assertEqual(LOGGED, ["2 reason code(s) named no finding; sent as unlabelled"])

    def test_real_codes_unchanged(self):
        del LOGGED[:]
        for code in ("patch-only-bugfixes", "breaking-api-change", "crd-change", "needs-db-migration",
                     "r13", "r1-major-bump", "rules-changed", "code-signing", "kebab-case-names", "unlabelled"):
            self.assertEqual(c.norm_code(code), code)
        v = c.prevalidate(out(reasons=[{"code": "breaking-api-change", "evidence": LINE}]), PAYLOAD)
        self.assertEqual(v["reasons"], [{"code": "breaking-api-change", "evidence": LINE}])
        self.assertEqual(LOGGED, [])

    def test_bad_evidence_and_extra_reason_keys(self):
        self.assertIsNone(c.prevalidate(out(reasons=[{"code": "x", "evidence": 42}]), PAYLOAD))
        long_payload = PAYLOAD + "y" * 2100
        self.assertIsNone(c.prevalidate(out(reasons=[{"code": "x", "evidence": "y" * 2001}]), long_payload))
        self.assertIsNotNone(c.prevalidate(out(reasons=[{"code": "x", "evidence": "y" * 2000}]), long_payload))
        v = c.prevalidate(out(reasons=[{"code": "api-change", "evidence": LINE, "note": "x"}]), PAYLOAD)
        self.assertEqual(v["reasons"], [{"code": "api-change", "evidence": LINE}])

    def test_verdict_confidence_summary(self):
        self.assertIsNone(c.prevalidate(out(verdict="merge"), PAYLOAD))
        self.assertIsNone(c.prevalidate({}, PAYLOAD))
        self.assertEqual(c.prevalidate(out(confidence=1.2), PAYLOAD)["confidence"], 1.0)
        self.assertEqual(c.prevalidate(out(confidence=-0.1), PAYLOAD)["confidence"], 0.0)
        self.assertEqual(c.prevalidate(out(confidence="0.9"), PAYLOAD)["confidence"], 0.9)
        self.assertIsNone(c.prevalidate(out(confidence="high"), PAYLOAD))
        self.assertIsNone(c.prevalidate(out(confidence=float("nan")), PAYLOAD))
        self.assertEqual(c.prevalidate(out(summary="Short."), PAYLOAD)["summary"], "Short.")
        # A single word over the limit is the one case cut inside a word.
        s = c.prevalidate(out(summary="x" * 700), PAYLOAD)["summary"]
        self.assertEqual(s, "x" * 599 + "\U00002026")
        # At most 600 UTF-16 code units, as JavaScript counts: an astral character is two.
        s = c.prevalidate(out(summary="\U0001F600" * 400), PAYLOAD)["summary"]
        self.assertLessEqual(c.js_len(s), 600)
        self.assertTrue(s.endswith("\U00002026"))


def words(n, word="word"):
    """n words, space-separated, no sentence end."""
    return " ".join([word] * n)


class Summary(unittest.TestCase):
    def test_short_summary_untouched(self):
        for s in ("", "One sentence. Two", "x" * 600, words(120)):
            self.assertLessEqual(c.js_len(s), 600)
            self.assertEqual(c.trim_summary(s), s)

    def test_cut_at_last_sentence_end(self):
        first = "A" + words(70) + ". "          # sentence end near character 356
        second = "B" + words(40) + "! "         # ...and near 557
        s = first + second + "C" + words(40) + "? Done."
        self.assertGreater(len(s), 600)
        self.assertEqual(c.trim_summary(s), (first + second).rstrip())
        self.assertTrue(c.trim_summary(s).endswith("!"))

    def test_sentence_end_at_exactly_600(self):
        s = "y" * 599 + ". more text follows here"
        self.assertEqual(c.trim_summary(s), "y" * 599 + ".")
        s = "y" * 600 + ". more"  # the "." is character 601: too late
        self.assertEqual(c.trim_summary(s), "y" * 599 + "\U00002026")

    def test_no_sentence_end_after_300_falls_back_to_word(self):
        early = "Early sentence. " + words(150)  # only sentence end is at character 15
        t = c.trim_summary(early)
        self.assertLessEqual(c.js_len(t), 600)
        self.assertTrue(t.endswith("word\U00002026"), t[-12:])
        self.assertTrue(early.startswith(t[:-1]))
        self.assertIn(early[len(t) - 1], " ")  # cut fell on a space, not mid-word

    def test_never_mid_word(self):
        # The live failure: "...requires verifying the cu".
        s = "This update requires verifying the " + words(150, "customresourcedefinitions")
        t = c.trim_summary(s)
        self.assertLessEqual(c.js_len(t), 600)
        self.assertTrue(t.endswith("customresourcedefinitions\U00002026"), t[-30:])
        # The 600-unit limit falls inside a word, whatever the word length.
        for w in ("a", "ab", "abcdefg", "abcdefghijklmnopq"):
            s = words(400, w)
            t = c.trim_summary(s)
            self.assertLessEqual(c.js_len(t), 600, w)
            self.assertEqual(t[:-1], s[:len(t) - 1], w)
            self.assertIn(s[len(t) - 1], " ", w)
            self.assertTrue(t.endswith(w + "\U00002026"), w)


class Resolve(unittest.TestCase):
    def test_filtered_trimmed_capped(self):
        items = ["  Check the notes API callers.  ", "", "   ", 42, None, {"x": 1}, ["y"],
                 "Run the DB migration on a copy first", "Confirm backups", "A fourth item"]
        self.assertEqual(c.norm_resolve(items, "review"),
                         ["Check the notes API callers.", "Run the DB migration on a copy first", "Confirm backups"])
        self.assertEqual(c.norm_resolve(items, "block"), c.norm_resolve(items, "review"))

    def test_cap_at_200_on_word_boundary(self):
        long = words(60, "verify")  # 419 characters
        r = c.norm_resolve([long], "review")[0]
        self.assertLessEqual(len(r), 200)
        self.assertEqual(r, long[:len(r)])
        self.assertEqual(long[len(r)], " ")
        self.assertTrue(r.endswith("verify"))
        exact = "z" * 200
        self.assertEqual(c.norm_resolve([exact], "review"), [exact])
        self.assertEqual(c.norm_resolve(["  " + exact + "  "], "review"), [exact])
        self.assertEqual(c.norm_resolve(["z" * 250], "review"), ["z" * 200])  # one long word

    def test_omitted_for_low_or_empty(self):
        self.assertEqual(c.norm_resolve(["Check X"], "low"), [])
        for bad in (None, "Check X", {}, [], ["", " "], 3):
            self.assertEqual(c.norm_resolve(bad, "review"), [], repr(bad))


class ResultBody(unittest.TestCase):
    JOB = {"id": 7, "pr": 203, "head_sha": "a" * 40, "payload": PAYLOAD}

    def body(self, **o):
        return c.result_body(self.JOB, "f" * 64, "b" * 64, c.prevalidate(out(**o), PAYLOAD))

    def test_resolve_only_when_allowed(self):
        allowed = set(c.BODY_KEYS) | {"resolve"}
        b = self.body(resolve=["Check the notes API callers."])
        self.assertEqual(set(b), allowed)
        self.assertEqual(b["resolve"], ["Check the notes API callers."])
        self.assertEqual(self.body(verdict="block", resolve=["x y"])["resolve"], ["x y"])
        for o in ({"verdict": "low", "resolve": ["Check X"]}, {"resolve": []}, {"resolve": ["", "  "]},
                  {"resolve": "Check X"}, {}):
            b = self.body(**o)
            self.assertEqual(list(b), list(c.BODY_KEYS), repr(o))

    def test_no_unknown_keys(self):
        b = self.body(resolve=["a b"], extra=1, think="...", format="json", reasons_extra=[])
        self.assertTrue(set(b) <= set(c.BODY_KEYS) | set(c.OPTIONAL_KEYS))
        self.assertEqual(c.OPTIONAL_KEYS, ("resolve",))

    def test_exact_keys(self):
        job = {"id": 7, "pr": 203, "head_sha": "a" * 40, "payload": PAYLOAD}
        v = c.prevalidate(out(extra=True, think="..."), PAYLOAD)
        body = c.result_body(job, "f" * 64, "b" * 64, v)
        self.assertEqual(list(body), list(c.BODY_KEYS))
        self.assertEqual(set(body), {"job_id", "lease_token", "head_sha", "model", "model_digest",
                                     "verdict", "confidence", "reasons", "summary"})
        self.assertEqual(body["job_id"], 7)
        self.assertEqual(body["model_digest"], "b" * 64)


# The pre-validation as it was before judge() and reason_drop(), verbatim
# apart from the names: the oracle that accepted results are unchanged.
def ref_keep_reason(r, hay):
    if not isinstance(r, dict):
        return False
    code, ev = c.norm_code(r.get("code")), r.get("evidence")
    if not (code and c.js_len(code) <= c.CODE_MAX and c.REASON_CODE.match(code)):
        return False
    if not (isinstance(ev, str) and c.js_len(ev) <= c.EVIDENCE_MAX):
        return False
    if "..." in ev or "\U00002026" in ev:
        return False
    n = c.norm_md(ev)
    return c.js_len(n) >= c.EVIDENCE_MIN and n in hay


def ref_prevalidate(out, payload_text):
    if not isinstance(out, dict) or out.get("verdict") not in c.VERDICTS:
        return None
    hay = c.norm_md(payload_text)
    reasons = out.get("reasons")
    reasons = [{"code": c.norm_code(r.get("code")), "evidence": r["evidence"]}
               for r in (reasons if isinstance(reasons, list) else []) if ref_keep_reason(r, hay)][:c.MAX_REASONS]
    if not reasons:
        return None
    try:
        conf = float(out.get("confidence", 0))
    except (TypeError, ValueError):
        return None
    if conf != conf or conf in (float("inf"), float("-inf")):
        return None
    summary = out.get("summary", "")
    v = {"verdict": out["verdict"], "confidence": max(0.0, min(1.0, conf)), "reasons": reasons,
         "summary": c.trim_summary(summary if isinstance(summary, str) else str(summary))}
    resolve = c.norm_resolve(out.get("resolve"), out["verdict"])
    if resolve:
        v["resolve"] = resolve
    return v


FAKE = {"code": "made-up", "evidence": "Drops support for PostgreSQL 15 entirely."}
ARROW = "The notes field is removed from all models \U00002192 use /api/note/"
# The fixtures used across the tests above, accepted and rejected.
FIXTURES = [
    out(), out(verdict="low"), out(verdict="block", resolve=["x y"]), out(verdict="merge"), {}, None, [], "x",
    out(reasons=[{"code": "tokens", "evidence": "#12850 Tokens are now issued in the v2 format and might be longer"}]),
    out(reasons=[{"code": "notes", "evidence": ARROW}]),
    out(reasons=[{"code": "notes", "evidence": ARROW.replace("\U00002192", "->")}]),
    out(reasons=[{"code": "elided", "evidence": "Tokens are now issued ... longer"}]),
    out(reasons=[{"code": "short", "evidence": "v2 format"}]),
    out(reasons=[{"code": "ok", "evidence": "now issued i"}]),
    out(reasons=[FAKE]), out(reasons=[FAKE, {"code": "api-change", "evidence": LINE}]),
    out(reasons=[FAKE] + [{"code": "api-change", "evidence": LINE}] * 4),
    out(reasons=[{"code": "R6 keyword hit", "evidence": LINE}, {"code": "kebab-case", "evidence": LINE},
                 {"code": 42, "evidence": LINE}, {"code": "A" * 39 + " " + "b" * 20, "evidence": LINE}]),
    out(reasons=[{"code": "x", "evidence": 42}]), out(reasons=["str"]), out(reasons="nope"), out(reasons=[]),
    out(reasons=[{"code": "api-change", "evidence": LINE, "note": "x"}]),
    out(confidence=1.2), out(confidence=-0.1), out(confidence="0.9"), out(confidence="high"),
    out(confidence=float("nan")), out(confidence=None), out(summary="x" * 700), out(summary="\U0001F600" * 400),
    out(summary=42), out(resolve=["  Check the notes API callers.  ", "", 42, "Confirm backups", "A", "B"]),
    out(verdict="low", resolve=["Check X"]), out(extra=True, think="..."),
]


def why(o, payload=PAYLOAD):
    return c.judge(o, payload)[1]


class DropReasons(unittest.TestCase):
    def test_reply_level_labels(self):
        cases = [
            (c.extract_json("Looks fine to me."), "not-json"),
            (c.extract_json('```json\n["review"]\n```'), "not-object"),
            (out(verdict="merge"), "bad-verdict"),
            (out(reasons=[]), "no-reasons"),
            (out(reasons=[FAKE]), "no-reasons"),
            (out(confidence="high"), "bad-confidence"),
            (out(confidence=float("inf")), "bad-confidence"),
            (out(), None),
        ]
        for o, want in cases:
            self.assertEqual(why(o)["reply"], want, repr(o))

    def test_per_reason_labels(self):
        long_payload = PAYLOAD + "y" * 2100
        cases = [
            ("just a string", "bad-type"),
            ({"code": "x", "evidence": 42}, "bad-type"),
            ({"code": "x", "evidence": "y" * 2001}, "too-long"),
            ({"code": "x", "evidence": "Tokens are now issued ... longer"}, "elided"),
            ({"code": "x", "evidence": "Tokens are now issued in the v2 format\U00002026"}, "elided"),
            ({"code": "x", "evidence": "v2 format"}, "too-short"),
            (FAKE, "not-in-payload"),
        ]
        for r, want in cases:
            w = why(out(reasons=[r]), long_payload)
            self.assertEqual(w["dropped"], {want: 1}, repr(r))
            self.assertEqual((w["kept"], w["given"], w["reply"]), (0, 1, "no-reasons"), repr(r))
        # The code check can't fail after norm_code; its label, if it ever does.
        real = c.norm_code
        c.norm_code = lambda code: "Not Kebab"
        try:
            self.assertEqual(why(out())["dropped"], {"bad-code": 1})
        finally:
            c.norm_code = real

    def test_reason_drop_matches_keep_reason(self):
        hay = c.norm_md(PAYLOAD + "y" * 2100)
        for o in FIXTURES:
            for r in (o.get("reasons") if isinstance(o, dict) and isinstance(o.get("reasons"), list) else []):
                self.assertEqual(c.reason_drop(r, hay) is None, ref_keep_reason(r, hay), repr(r))

    def test_counts_and_parsed_fields(self):
        w = why(out(verdict="review", confidence=0.7, reasons=[FAKE, FAKE, {"code": "e", "evidence": "a ... b"}]))
        self.assertEqual(c.describe(w), "no-reasons; reasons: 0 kept / 3 given; "
                                        "dropped: not-in-payload×2, elided×1; verdict=review confidence=0.7")
        # verdict and confidence appear only when they parsed.
        w = why(out(verdict="merge", confidence="high", reasons=[FAKE, {"code": "a", "evidence": LINE}]))
        self.assertEqual(c.describe(w), "bad-verdict; reasons: 1 kept / 2 given; dropped: not-in-payload×1")
        self.assertEqual(c.describe(why(None)), "not-json; reasons: 0 kept / 0 given")
        w = why(out(reasons=[{"code": "a", "evidence": LINE}] * 5))
        self.assertEqual((w["reply"], w["kept"], w["given"]), (None, 3, 5))

    def test_accepted_results_byte_identical(self):
        job = {"id": 7, "pr": 203, "head_sha": "a" * 40, "payload": PAYLOAD}
        accepted = 0
        for payload in (PAYLOAD, PAYLOAD + "y" * 2100):
            for o in FIXTURES:
                want, got = ref_prevalidate(o, payload), c.prevalidate(o, payload)
                self.assertEqual(want is None, got is None, repr(o))
                if want is None:
                    continue
                accepted += 1
                sent = json.dumps(c.result_body(job, "f" * 64, "b" * 64, got)).encode()
                self.assertEqual(sent, json.dumps(c.result_body(job, "f" * 64, "b" * 64, want)).encode(), repr(o))
                self.assertTrue(set(json.loads(sent)) <= set(c.BODY_KEYS) | set(c.OPTIONAL_KEYS))
        self.assertGreater(accepted, 20)


class Rejected(unittest.TestCase):
    JOB = {"id": 37, "pr": 341, "head_sha": "c" * 40, "payload": PAYLOAD}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (c.REJECTED, c._save_failed)
        c.REJECTED = Path(self.tmp.name) / "rejected"
        c._save_failed = False

    def tearDown(self):
        c.REJECTED, c._save_failed = self.saved
        self.tmp.cleanup()

    def mode(self, p):
        return stat.S_IMODE(os.stat(str(p)).st_mode)

    def test_modes_and_content(self):
        c.REJECTED.mkdir(mode=0o755)
        os.chmod(str(c.REJECTED), 0o755)
        (c.REJECTED / "37-1.json").write_text("{}")
        os.chmod(str(c.REJECTED / "37-1.json"), 0o644)
        c.save_rejected(self.JOB, "b" * 64, 1, "not json", why(None))
        self.assertEqual(self.mode(c.REJECTED), 0o700)
        f = c.REJECTED / "37-1.json"
        self.assertEqual(self.mode(f), 0o600)
        rec = json.loads(f.read_text())
        self.assertEqual(rec["reply"], "not json")
        self.assertEqual(rec["why"]["reply"], "not-json")
        self.assertEqual((rec["job_id"], rec["pr"], rec["head_sha"], rec["model_digest"], rec["attempt"]),
                         (37, 341, "c" * 40, "b" * 64, 1))
        self.assertEqual(rec["model"], c.MODEL)
        self.assertNotIn("payload", rec)

    def test_capped_at_newest_20(self):
        c.REJECTED.mkdir(mode=0o700)
        now = time.time()
        for i in range(22):
            p = c.REJECTED / ("old%02d-1.json" % i)
            p.write_text("{}")
            os.utime(str(p), (now - 1000 + i, now - 1000 + i))
        c.save_rejected(self.JOB, "b" * 64, 2, "reply", why(None))
        names = sorted(p.name for p in c.REJECTED.glob("*.json"))
        self.assertEqual(len(names), 20)
        self.assertIn("37-2.json", names)
        self.assertNotIn("old00-1.json", names)
        self.assertNotIn("old02-1.json", names)
        self.assertIn("old03-1.json", names)

    def test_write_failure_logged_once_never_raises(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("")
        c.REJECTED = blocker / "rejected"
        del LOGGED[:]
        c.save_rejected(self.JOB, "b" * 64, 1, "reply", why(None))
        c.save_rejected(self.JOB, "b" * 64, 2, "reply", why(None))
        self.assertEqual(len(LOGGED), 1)
        self.assertTrue(LOGGED[0].startswith("could not save a rejected reply"))

    def test_unsafe_job_id_stays_in_directory(self):
        c.save_rejected({"id": "../../x/y"}, "b" * 64, 1, "reply", why(None))
        self.assertEqual([p.name for p in c.REJECTED.iterdir()], [".._.._x_y-1.json"])


class MainRun(unittest.TestCase):
    """A run of main() against stubs: what is logged, kept and sent."""
    PAYLOAD_MARK, TOKEN, LEASE = "PAYLOADMARK-q7x Widgets now render twice as fast.", "TOKENMARK-k3v", "LEASEMARK-p9w"

    def test_log_and_capture(self):
        payload = PAYLOAD + self.PAYLOAD_MARK + "\n"
        jobs = [{"id": 37, "pr": 341, "head_sha": "c" * 40, "payload": payload},
                {"id": 38, "pr": 342, "head_sha": "d" * 40, "payload": payload},
                {"id": 39, "pr": 343, "head_sha": "e" * 40, "payload": payload}]
        good = out(reasons=[{"code": "api-change", "evidence": LINE}])
        replies = [
            "Looks fine to me.",  # job 37, attempt 1: not JSON, so a retry
            json.dumps(out(confidence=0.7, reasons=[FAKE, dict(FAKE, code="b"), {"code": "e", "evidence": "a ... b"}])),
            json.dumps(good),  # job 38: accepted
            json.dumps(out(confidence="high")),  # job 39: rejected, no retry
        ]
        sent = []

        def http(method, url, body=None, token=None, timeout=10):
            self.assertEqual(token, self.TOKEN)
            if url.endswith("/claim"):
                return {"jobs": jobs, "lease_token": self.LEASE}
            if url.endswith("/result"):
                sent.append(body)
                return {"accepted": True, "reason": None}
            return {}

        tmp = tempfile.TemporaryDirectory()
        names = ("N8N", "LOCK", "REJECTED", "preflight", "sh", "http", "infer_reply", "subprocess", "_save_failed")
        saved = {n: getattr(c, n) for n in names}
        self.addCleanup(tmp.cleanup)
        rejected = Path(tmp.name) / "rejected"
        c.N8N, c.LOCK, c.REJECTED = "https://n8n.test/triage", Path(tmp.name) / "lock", rejected
        c.preflight = lambda: (None, "b" * 64)
        c.sh = lambda *a: self.TOKEN + "\n"
        c.http = http
        c.infer_reply = lambda txt: (lambda t: (t, c.extract_json(t)))(replies.pop(0))
        c.subprocess = types.SimpleNamespace(Popen=lambda *a, **k: types.SimpleNamespace(terminate=lambda: None))
        del LOGGED[:]
        try:
            c.main()
        finally:
            for n, v in saved.items():
                setattr(c, n, v)
        self.assertEqual(replies, [])
        self.assertEqual(LOGGED[0], "job 37 pr 341: attempt 1 not used; retrying (not-json; reasons: 0 kept / 0 given)")
        self.assertEqual(LOGGED[1], "job 37 pr 341: not submitted (no-reasons; reasons: 0 kept / 3 given; "
                                    "dropped: not-in-payload×2, elided×1; verdict=review confidence=0.7)")
        self.assertRegex(LOGGED[2], r"^job 38 pr 342 -> review \(\d+s\) accepted=True reason=None$")
        self.assertEqual(LOGGED[3], "job 39 pr 343: not submitted (bad-confidence; reasons: 1 kept / 1 given; "
                                    "verdict=review)")
        self.assertEqual(len(LOGGED), 4)
        for line in LOGGED:
            for secret in (self.TOKEN, self.LEASE, "PAYLOADMARK", "Widgets now", LINE[:20], "PostgreSQL"):
                self.assertNotIn(secret, line)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0], c.result_body(jobs[1], self.LEASE, "b" * 64, c.prevalidate(good, payload)))
        files = sorted(p.name for p in rejected.iterdir())
        self.assertEqual(files, ["37-1.json", "37-2.json", "39-1.json"])
        for name in files:
            text = (rejected / name).read_text()
            for secret in (self.TOKEN, self.LEASE, "PAYLOADMARK"):
                self.assertNotIn(secret, text, name)
        self.assertEqual(json.loads((rejected / "37-1.json").read_text())["reply"], "Looks fine to me.")


if __name__ == "__main__":
    unittest.main()
