"""Topic rules (2026-11-30): no size-only topics, no duplicates of live / removed / drafted posts, no reused slugs,
3 scheduled draft runs a week. These rules only make the engine stricter; the locked cost and content rules are
tested in test_engine.py and test_homerivet.py."""

import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

from engine import sitecontent, state, writer
from engine import topics as topic_queue
from engine.cli import run_draft
from engine.config import ROOT, load_site
from engine.topics import SIMILAR_AT, similarity, size_only_reason
from tests.test_engine import OK_REVIEW, FakeGitHub, FakeLLM, FakeTelegram, make_post

DEVRIVET = load_site("devrivet")
HOMERIVET = load_site("homerivet")


def setUpModule():
    # Hermetic: never read a real site checkout in vendor/; tests pass content or a temporary checkout.
    global _OLD_VENDOR
    _OLD_VENDOR = sitecontent.VENDOR_DIR
    sitecontent.VENDOR_DIR = Path(tempfile.mkdtemp())


def tearDownModule():
    sitecontent.VENDOR_DIR = _OLD_VENDOR


def write_checkout(vendor: Path, repo: str, posts: dict[str, str], redirects: str = "") -> None:
    blog = vendor / repo / "content" / "blog"
    blog.mkdir(parents=True)
    for slug, title in posts.items():
        (blog / f"{slug}.json").write_text(json.dumps({"slug": slug, "title": title}), encoding="utf-8")
    if redirects:
        (vendor / repo / "public").mkdir()
        (vendor / repo / "public" / "_redirects").write_text(redirects, encoding="utf-8")


class SizeOnlyTopicTests(unittest.TestCase):
    CAUGHT = [
        "How Much Paint for a 14x16 Room",
        "How Much Concrete for a 10x10x4 Slab?",
        "Paint a 12 x 12 x 8 Room",
        "How many square feet is 24x24",
        "How Much Paint for a 14x16 Room with 9 ft Ceilings?",
        "How Many Boxes of Tile for a 4x6 Entryway?",
        "How Many Bags of Mulch for a 15x12 Bed?",
        "How Much Gravel for a 2 Inch Base Under a 12x16 Patio?",
        "How Many Deck Boards for a 14x20 Deck with 1/4 Inch Gaps?",
        "How many boxes of 12x24 tile for a 10x10 floor?",  # product size passes, the floor size does not
        "How much concrete for a 12 x 12 slab",
        "Concrete for a 12' x 16' patio",
        "Gravel for a 10 ft by 20 ft pad",
        "Mulch for a 10×20 bed",
        "How much mulch do I need for 100 square feet?",
        "How Many Packages of Rigid Foam for R-10 on 400 sq ft?",
        "How much blown-in insulation for a 1,000 sq ft attic?",
    ]
    PASSES = [
        "How Much Insulation to Reach R-38",
        "How much attic insulation do I need to reach R-38?",
        "60 lb vs 80 lb Concrete Bags: Which Should You Buy?",
        "How many boxes of 12x24 tile do I need?",
        "How many 2x6 deck boards per square foot?",
        "How to cut 4x8 sheets of rigid foam",
        "How many 12x12 tiles for a bathroom?",
        "How Many Wallpaper Rolls for a Room with a 22 in Pattern Repeat?",
        "How Many Boxes of Vinyl Plank for a Diagonal Layout?",
        "How to Calculate Square Footage of a Triangle-Shaped Garden Bed",
        "How much paint do I need for one coat vs two coats?",
        "How many tons is a cubic yard of gravel?",
        "Cron Every 5 Minutes: */5 * * * *",
        "Cron Expression for Every Monday (0 9 * * 1) and Weekly Schedules",
        "Base64 encoding explained: why it makes data about 33% bigger",
        "SHA-256 vs SHA-1",
        "UUID v4 vs UUID v7",
    ]

    def test_size_titles_are_caught(self):
        for title in self.CAUGHT:
            with self.subTest(title):
                self.assertIsNotNone(size_only_reason(title))

    def test_other_titles_pass(self):
        for title in self.PASSES:
            with self.subTest(title):
                self.assertIsNone(size_only_reason(title))

    def test_keyword_counts_too(self):
        self.assertIn("keyword", size_only_reason("Paint for a bedroom", "how much paint for a 12x12 room"))
        self.assertIsNone(size_only_reason("Tile overage", "how many boxes of 12x24 tile do i need"))


class SimilarityTests(unittest.TestCase):
    def test_threshold_is_locked(self):
        self.assertEqual(SIMILAR_AT, 0.7)

    def test_number_variants_and_rewordings_are_duplicates(self):
        self.assertGreaterEqual(similarity("Cron Expression for Every 5 Minutes", "Cron Every 5 Minutes: */5 * * * *"), SIMILAR_AT)
        self.assertGreaterEqual(similarity("Cron every 10 minutes", "Cron Every 5 Minutes: */5 * * * *"), SIMILAR_AT)
        self.assertGreaterEqual(similarity("Cron every 10 minutes",
                                           "Cron Every 5 Minutes: */5 * * * * and Other Minute Intervals"), SIMILAR_AT)
        self.assertGreaterEqual(similarity("How many deck boards for a 10x10 deck?",
                                           "How many deck boards do I need for a 12x16 deck?"), SIMILAR_AT)

    def test_different_words_are_not_caught(self):
        # Accepted miss: same subject, different words.
        self.assertLess(similarity("Base64 Encode Unicode in JavaScript", "Fix btoa Invalid Character Error"), SIMILAR_AT)

    def test_new_angle_on_a_covered_subject_is_not_a_duplicate(self):
        # Queued HomeRivet topics (2026-11-30) that ask a different question than a live post.
        self.assertLess(similarity("How Many Wallpaper Rolls for a Room with a 22 in Pattern Repeat?",
                                   "How many rolls of wallpaper do I need for a 10x12 room?"), SIMILAR_AT)
        self.assertLess(similarity("how to calculate square footage of a triangle",
                                   "how to calculate square footage of a room"), SIMILAR_AT)

    def test_real_distinct_posts_are_not_duplicates(self):
        # The closest pairs among the live posts on both sites (2026-11-30) must stay below the threshold.
        pairs = [
            ("Cron Expression for Every Day at Midnight (0 0 * * *)", "Cron Expression for First Day of the Month: 0 0 1 * *"),
            ("Cron Every 2 Hours: 0 */2 * * * and Other Hourly Schedules",
             "Cron Every 5 Minutes: */5 * * * * and Other Minute Intervals"),
            ("Cron Expression for Every Monday (0 9 * * 1) and Weekly Schedules",
             "Cron Expression for Weekdays Only (Monday to Friday)"),
            ("How Much Insulation Do I Need for Walls? R-Value and Packages",
             "How Much Insulation to Reach R-38? Thickness and Packages"),
            ("Cubic Yards to Tons: How Much Gravel Weighs Per Cubic Yard", "How Much Gravel for a Driveway? 12x50 Example in Tons"),
        ]
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertLess(similarity(a, b), SIMILAR_AT)


class SiteContentTests(unittest.TestCase):
    def test_parse_redirects(self):
        text = ("# comment\n\n/blog/cron-every-5-minutes /blog/cron-every-5-minutes-and-other-minute-intervals 301\n"
                "/blog/cron-every-5-minutes/ /blog/x 301\n/blog/how-much-mulch-for-10x20-bed /mulch-calculator 301\n"
                "/old-page /new-page 301\n/blog /blog 200\n")
        self.assertEqual(sitecontent.parse_redirects(text), {"cron-every-5-minutes", "how-much-mulch-for-10x20-bed"})

    def test_reads_posts_and_removed_slugs_from_checkout(self):
        vendor = Path(tempfile.mkdtemp())
        write_checkout(vendor, "devrivet", {"cron-every-monday": "Cron Expression for Every Monday"},
                       "/blog/cron-every-5-minutes /blog/cron-every-monday 301\n")
        (vendor / "devrivet" / "content" / "blog" / "broken.json").write_text("{", encoding="utf-8")
        with redirect_stdout(StringIO()) as out:
            content = sitecontent.load(DEVRIVET, vendor)
        self.assertTrue(content.read)
        self.assertEqual(content.posts, {"cron-every-monday": "Cron Expression for Every Monday", "broken": "broken"})
        self.assertEqual(content.removed, {"cron-every-5-minutes"})
        self.assertEqual(content.blocked_slugs(), {"cron-every-monday", "broken", "cron-every-5-minutes"})
        self.assertIn("cron every 5 minutes", content.known_texts())
        self.assertIn("broken.json", out.getvalue())  # a broken file only warns

    def test_missing_checkout_only_warns(self):
        with redirect_stdout(StringIO()) as out:
            content = sitecontent.load(DEVRIVET, Path(tempfile.mkdtemp()))
        self.assertFalse(content.read)
        self.assertEqual(content.blocked_slugs(), set())
        self.assertIn("::warning", out.getvalue())

    def test_unexpected_error_only_warns(self):
        from unittest import mock

        with mock.patch.object(sitecontent, "_load", side_effect=PermissionError("denied")), \
                redirect_stdout(StringIO()) as out:
            content = sitecontent.load(DEVRIVET)
        self.assertFalse(content.read)
        self.assertIn("denied", out.getvalue())

    def test_checkout_folder_is_the_repo_name(self):
        self.assertEqual(sitecontent.checkout_dir(HOMERIVET).name, "homerivettools")
        self.assertEqual(sitecontent.checkout_dir(DEVRIVET).name, "devrivet")


class QueueFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_size_topics_are_skipped_not_deleted_and_recorded(self):
        auto = [{"title": "How Much Paint for a 14x16 Room?", "keyword": "paint 14x16 room", "related_tool": "paint-calculator",
                 "calculations": [{"calculator": "paint-calculator", "input": {"lengthFt": 14, "widthFt": 16}}]},
                {"title": "How Much Insulation to Reach R-49?", "keyword": "insulation r49", "related_tool": "insulation-calculator",
                 "calculations": [{"calculator": "insulation-calculator", "input": {}}]}]
        topic_queue.save_auto("homerivet", auto, self.tmp)
        left, skipped = topic_queue.classify(HOMERIVET, self.tmp)
        titles = [t.title for t in left]
        self.assertIn("How Much Insulation to Reach R-49?", titles)
        self.assertNotIn("How Much Paint for a 14x16 Room?", titles)
        self.assertIn("How Much Paint for a 14x16 Room?", [t.title for t, _ in skipped])
        self.assertNotIn("How many square feet is 12x60?", titles)  # hand-written topics too
        self.assertEqual(topic_queue.load_auto("homerivet", self.tmp), auto)  # nothing deleted
        with redirect_stdout(StringIO()) as out:
            topic_queue.log_skipped(HOMERIVET, skipped, self.tmp)
        self.assertIn("주제 건너뜀", out.getvalue())
        recorded = json.loads((self.tmp / "skipped" / "homerivet.json").read_text(encoding="utf-8"))
        self.assertIn({"title": "How Much Paint for a 14x16 Room?", "reason": "size-only topic (title is about '14x16')"},
                      recorded)

    def test_duplicates_of_live_removed_and_drafted_posts_are_skipped(self):
        first, second, third = DEVRIVET.topics[0], DEVRIVET.topics[1], DEVRIVET.topics[2]
        content = sitecontent.SiteContent(posts={"x": first.title}, removed=frozenset({re.sub(r"\W+", "-", second.keyword)}),
                                          read=True)
        state.save_draft({"id": "p1", "site": "devrivet", "status": "pending", "created": "2026-01-01T00:00:00Z",
                          "topic": {"title": "other", "keyword": "other"}, "post": {"slug": "s", "title": third.title},
                          "review": {}}, self.tmp)
        left, skipped = topic_queue.classify(DEVRIVET, self.tmp, content)
        self.assertEqual([t.title for t, _ in skipped][:3], [first.title, second.title, third.title])
        self.assertTrue(all(r.startswith("duplicate of") for _, r in skipped[:3]))
        self.assertEqual(left[0].title, DEVRIVET.topics[3].title)
        # A rejected draft does not block its topic.
        state.save_draft({**state.load_draft("p1", self.tmp), "status": "rejected"}, self.tmp)
        self.assertIn(third.title, [t.title for t in topic_queue.remaining(DEVRIVET, self.tmp)])

    def test_proposals_drop_size_and_duplicate_topics(self):
        proposals = [
            {"title": "Cron Expression for Every 10 Minutes", "keyword": "cron every 10 minutes", "related_tool": "cron-generator",
             "notes": "", "title_ko": "10분마다"},
            {"title": "Cron expression for the last day of the month", "keyword": "cron last day of month",
             "related_tool": "cron-generator", "notes": "", "title_ko": "말일"},
            {"title": "Cron Expression for the Last Day of a Month", "keyword": "cron expression last day month",
             "related_tool": "cron-generator", "notes": "", "title_ko": "말일 (같은 묶음 안 중복)"},
        ]
        llm = FakeLLM([], [], topics=[proposals])
        with redirect_stdout(StringIO()) as out:
            fresh = topic_queue.propose(DEVRIVET, ["cron every 5 minutes"], transport=llm)
        self.assertEqual([t["title"] for t in fresh], ["Cron expression for the last day of the month"])
        self.assertIn("제안 주제 버림", out.getvalue())
        prompt = llm.calls[0][1]["messages"][0]["content"]
        self.assertIn("only changes a number", prompt)
        self.assertNotIn("for every <interval>", prompt)

    def test_homerivet_prompt_forbids_sizes(self):
        from tests.test_homerivet import FakeCalculator
        from engine import calculator

        old, calculator.runner = calculator.runner, FakeCalculator()
        self.addCleanup(setattr, calculator, "runner", old)
        llm = FakeLLM([], [], topics=[[]])
        topic_queue.propose(HOMERIVET, [], transport=llm)
        prompt = llm.calls[0][1]["messages"][0]["content"]
        self.assertIn("Never make a topic about a room or area size", prompt)
        self.assertNotIn("12x12 ft bedroom", prompt)

    def test_refill_counts_only_usable_topics_and_sees_site_titles(self):
        # Every hand-written topic duplicates a live post: the queue is low, so new topics are proposed,
        # and the live titles are listed as "do not repeat".
        content = sitecontent.SiteContent(posts={f"p{i}": t.title for i, t in enumerate(DEVRIVET.topics)},
                                          removed=frozenset({"cron-every-5-minutes"}), read=True)
        llm = FakeLLM([], [], topics=[[]])
        topic_queue.refill_if_low(DEVRIVET, self.tmp, transport=llm, content=content)
        prompt = llm.calls[0][1]["messages"][0]["content"]
        self.assertIn("- cron every 5 minutes", prompt)


class SlugReuseTests(unittest.TestCase):
    def test_removed_slug_is_rewritten(self):
        llm = FakeLLM([make_post(slug="cron-every-5-minutes"), make_post(slug="cron-every-monday-weekly")], [OK_REVIEW])
        post, _ = writer.draft(DEVRIVET, DEVRIVET.topics[1], {}, transport=llm, blocked_slugs={"cron-every-5-minutes"})
        self.assertEqual(post["slug"], "cron-every-monday-weekly")
        retry = llm.calls[1][1]["messages"][0]["content"]
        self.assertIn("slug 'cron-every-5-minutes' was already used on the site", retry)

    def test_draft_run_uses_site_checkout(self):
        from engine import sitecontent as sc

        vendor = Path(tempfile.mkdtemp())
        write_checkout(vendor, "devrivet", {"cron-every-day-at-midnight": DEVRIVET.topics[0].title},
                       "/blog/old-removed-post /blog/cron-every-day-at-midnight 301\n")
        old, sc.VENDOR_DIR = sc.VENDOR_DIR, vendor
        self.addCleanup(setattr, sc, "VENDOR_DIR", old)
        tmp = Path(tempfile.mkdtemp())
        # The first draft reuses a slug removed on the site: the writer must pick another one.
        llm = FakeLLM([make_post(slug="old-removed-post"), {**make_post(slug="cron-weekly-schedule"), "title": DEVRIVET.topics[1].title}],
                      [OK_REVIEW])
        with redirect_stdout(StringIO()):
            failures = run_draft(["devrivet"], state_dir=tmp, telegram=FakeTelegram(), llm_transport=llm,
                                 github_transport=FakeGitHub())
        self.assertEqual(failures, 0)
        d = state.all_drafts(tmp)[0]
        self.assertEqual(d["topic"]["title"], DEVRIVET.topics[1].title)  # topic 0 duplicates a live post
        self.assertEqual(d["post"]["slug"], "cron-weekly-schedule")
        skipped = json.loads((tmp / "skipped" / "devrivet.json").read_text(encoding="utf-8"))
        self.assertEqual(skipped[0]["title"], DEVRIVET.topics[0].title)


class ScheduleTests(unittest.TestCase):
    def test_draft_runs_mon_wed_fri_0847_kst(self):
        text = (ROOT / ".github" / "workflows" / "draft.yml").read_text(encoding="utf-8")
        crons = re.findall(r'cron:\s*"([^"]+)"', text)
        self.assertEqual(crons, ["47 23 * * 0,2,4"])
        minute, hour, _, _, days = crons[0].split()
        kst = set()
        for day in days.split(","):
            # 2026-11-29 is a Sunday (cron day 0); KST = UTC + 9 h.
            utc = datetime(2026, 11, 29, int(hour), int(minute)) + timedelta(days=int(day))
            local = utc + timedelta(hours=9)
            kst.add((local.strftime("%a"), local.strftime("%H:%M")))
        self.assertEqual(kst, {("Mon", "08:47"), ("Wed", "08:47"), ("Fri", "08:47")})

    def test_devrivet_checkout_is_best_effort(self):
        text = (ROOT / ".github" / "workflows" / "draft.yml").read_text(encoding="utf-8")
        block = text.split("repository: byeongjin44-lgtm/devrivet")[0].rsplit("- uses:", 1)[1]
        self.assertIn("continue-on-error: true", block)
        self.assertIn("path: vendor/devrivet", text)


if __name__ == "__main__":
    unittest.main()
