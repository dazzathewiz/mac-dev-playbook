#!/usr/bin/env python3
"""Stdlib tests for the PR-triage check-in client's pre-validation.

The cases mirror n8n's validateModelResult tests, so the client neither sends
a result n8n would reject nor drops a reason n8n would keep.

  python3 tests/pr_triage_checkin_test.py
"""
import importlib.util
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


if __name__ == "__main__":
    unittest.main()
