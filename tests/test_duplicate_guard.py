"""Duplicate guard: the same message text is never spoken twice in a row.

The daemon remembers when each message text was last ACTUALLY PLAYED (a hash
of the whitespace-normalized text -> play time). An unconfirmed duplicate
inside the window is answered `already_spoken` at once — no synthesis, no
playback, no card, no short notice. Exercises the real _handle/_serve_voice
of voice/daemon.py with the shared fake voice stack of test_no_overlap.py:

  D1 duplicate blocked: second call plays nothing, answers already_spoken
  D2 window passed => the message plays again
  D3 confirmed=true bypasses the guard (user-initiated playback always plays)
  D4 dry runs (play=false) neither record nor block
  D5 notice_only never records the full text as heard
  D6 a duplicate arriving while busy is answered already_spoken — no card
  D7 the text is whitespace-normalized before hashing
  D8 tools.speak passes the already_spoken payload through untouched
  D9 dedup_ttl_seconds=0 disables the guard
  D10 only a REAL play records: a failed playback leaves the text unspoken
  D11 the size cap holds (DEDUP_MAX_ENTRIES)
"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "tests"))

from test_no_overlap import _McpCase   # shared fake voice stack


class DuplicateGuardTest(_McpCase):
    # ---------------------------------------------------------------- D1
    def test_duplicate_is_blocked_and_plays_nothing(self):
        rec = self.fake_voice()
        first = self.daemon._serve_voice(self.speak_req("Same message"))
        self.assertEqual(first["status"], "ok")
        self.assertTrue(first["played"])

        second = self.daemon._serve_voice(self.speak_req("Same message"))
        self.assertEqual(second["status"], "already_spoken")
        self.assertFalse(second["played"])
        self.assertFalse(second["notification_only"])
        self.assertGreaterEqual(second["spoken_seconds_ago"], 0)
        self.assertEqual(second["dedup_ttl_seconds"], 600)
        self.assertIn("Do NOT call speak again", second["next_step"])
        self.assertEqual(rec["generated"], ["Same message"])   # one synthesis
        self.assertEqual(len(rec["played"]), 1)                # one playback
        # The turn is fully drained after the blocked reply.
        self.assertEqual(self.daemon._INFLIGHT["n"], 0)
        self.assertFalse(self.daemon._TURN.locked())

    def test_different_text_still_plays(self):
        rec = self.fake_voice()
        self.assertEqual(self.daemon._serve_voice(
            self.speak_req("First message"))["status"], "ok")
        self.assertEqual(self.daemon._serve_voice(
            self.speak_req("Second message"))["status"], "ok")
        self.assertEqual(len(rec["played"]), 2)

    # ---------------------------------------------------------------- D2
    def test_after_the_window_the_message_plays_again(self):
        rec = self.fake_voice()
        self.assertEqual(self.daemon._serve_voice(
            self.speak_req("Old message"))["status"], "ok")
        # The window has passed: backdate the record.
        key = self.daemon._text_key("Old message")
        with self.daemon._RECENT_LOCK:
            self.daemon._RECENT[key] = time.time() - 601
        reply = self.daemon._serve_voice(self.speak_req("Old message"))
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply["played"])
        self.assertEqual(len(rec["played"]), 2)

    # ---------------------------------------------------------------- D3
    def test_confirmed_bypasses_the_guard_and_records(self):
        rec = self.fake_voice()
        self.assertEqual(self.daemon._serve_voice(
            self.speak_req("Heard once"))["status"], "ok")
        # The agent resends it, the user asked to hear it again: confirmed.
        reply = self.daemon._serve_voice(
            self.speak_req("Heard once", confirmed=True))
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply["played"])
        self.assertEqual(len(rec["played"]), 2)
        # And the confirmed play refreshed the record: a plain duplicate
        # right after is still blocked.
        again = self.daemon._serve_voice(self.speak_req("Heard once"))
        self.assertEqual(again["status"], "already_spoken")

    # ---------------------------------------------------------------- D4
    def test_dry_run_neither_records_nor_blocks(self):
        rec = self.fake_voice()
        dry = self.daemon._serve_voice(self.speak_req("Never heard", play=False))
        self.assertEqual(dry["status"], "ok")
        self.assertFalse(dry["played"])                        # dry never plays
        # A dry run generates audio but speaks nothing: the text is NOT
        # recorded, so a later real speak plays it.
        reply = self.daemon._serve_voice(self.speak_req("Never heard"))
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply["played"])
        self.assertEqual(rec["generated"],
                         ["Never heard", "Never heard"])
        self.assertEqual(len(rec["played"]), 1)

    # ---------------------------------------------------------------- D5
    def test_notice_only_never_records_the_full_text(self):
        rec = self.fake_voice()
        with mock.patch.object(self.core, "get_language", return_value="pt-br"), \
             mock.patch.object(self.core, "user_greeting", return_value=""):
            notice = self.daemon._serve_voice(
                self.speak_req("Parked message", notice_only=True))
        self.assertEqual(notice["status"], "awaiting_confirmation")
        # Only the short notice was generated — the full text was never
        # synthesized, and it is NOT recorded as heard.
        self.assertEqual(len(rec["generated"]), 1)
        self.assertNotIn("Parked message", rec["generated"])
        reply = self.daemon._serve_voice(self.speak_req("Parked message"))
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply["played"])

    # ---------------------------------------------------------------- D6
    def test_duplicate_arriving_while_busy_is_blocked_without_a_card(self):
        """The first message was already HEARD (played and recorded); its
        duplicate arrives while ANOTHER message is in flight: answered
        already_spoken at once — no park, no card. (A duplicate that arrives
        while the FIRST copy is still being generated is not a duplicate
        yet: it parks like any other message.)"""
        rec = {"generated": [], "played": []}
        entered, release = threading.Event(), threading.Event()

        def generate(text, cfg):
            rec["generated"].append(text)
            if text == "Second message":
                entered.set()
                if not release.wait(10):
                    raise AssertionError("fake generate never released")
            return (f"/tmp/fake_{len(rec['generated'])}.wav", 22050, 1.0,
                    "kokoro fake")

        def play_file(path):
            rec["played"].append(str(path))
            return True

        with mock.patch.object(self.core, "generate", new=generate), \
             mock.patch.object(self.core, "play_file", new=play_file):
            first = self.daemon._serve_voice(self.speak_req("First message"))
            self.assertEqual(first["status"], "ok")     # heard, then recorded

            busy = threading.Thread(
                target=self.daemon._serve_voice,
                args=(self.speak_req("Second message"),), daemon=True)
            busy.start()
            self.assertTrue(entered.wait(5))    # another message is in flight

            replies: list = []
            dup = threading.Thread(
                target=lambda: replies.append(self.daemon._serve_voice(
                    self.speak_req("First message", card=True,
                                   context="Agente X"))),
                daemon=True)
            dup.start()
            dup.join(5)
            self.assertFalse(dup.is_alive(), "the duplicate answers at once")
            release.set()
            busy.join(10)

        self.assertEqual(len(replies), 1)
        reply = replies[0]
        self.assertEqual(reply["status"], "already_spoken")
        self.assertNotIn("card", reply)          # NO card for a duplicate
        self.assertEqual(rec["generated"], ["First message", "Second message"])
        self.assertEqual(len(rec["played"]), 2)
        self.assertEqual(self.daemon._INFLIGHT["n"], 0)

    # ---------------------------------------------------------------- D7
    def test_whitespace_is_normalized_before_hashing(self):
        rec = self.fake_voice()
        self.assertEqual(self.daemon._serve_voice(
            self.speak_req("One   text,\nwith spacing"))["status"], "ok")
        reply = self.daemon._serve_voice(
            self.speak_req("One text, with spacing"))
        self.assertEqual(reply["status"], "already_spoken")
        self.assertEqual(len(rec["played"]), 1)

    # ---------------------------------------------------------------- D8
    def test_tools_speak_passes_already_spoken_through(self):
        rec = self.fake_voice()
        self.daemon._serve_voice(self.speak_req("Already heard"))
        with mock.patch.object(self.tools.notify_bridge, "available",
                               return_value=True), \
             mock.patch.object(self.tools, "_daemon_request",
                               side_effect=self.daemon._serve_voice), \
             mock.patch.object(self.tools.notify_bridge, "show_card",
                               side_effect=AssertionError("no card for a "
                                                          "duplicate")), \
             mock.patch.object(self.tools.engine, "speak",
                               side_effect=AssertionError("no engine fallback")):
            result = self.tools.speak("Already heard", play=True,
                                      context="Agente X")
        self.assertEqual(result["status"], "already_spoken")
        self.assertFalse(result["played"])
        self.assertIn("Do NOT call speak again", result["next_step"])
        self.assertEqual(len(rec["played"]), 1)

    # ---------------------------------------------------------------- D9
    def test_ttl_zero_disables_the_guard(self):
        rec = self.fake_voice()
        req = self.speak_req("Same message",
                             config={"play": True, "voice": None,
                                     "speed": 1.0, "dedup_ttl_seconds": 0})
        self.assertEqual(self.daemon._serve_voice(req)["status"], "ok")
        reply = self.daemon._serve_voice(req)
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply["played"])
        self.assertEqual(len(rec["played"]), 2)

    # ---------------------------------------------------------------- D10
    def test_only_a_real_play_records(self):
        rec = self.fake_voice()

        def play_file(path):
            rec["played"].append(str(path))
            return False                        # the playback FAILED

        with mock.patch.object(self.core, "play_file", new=play_file):
            failed = self.daemon._serve_voice(self.speak_req("Silent message"))
        self.assertEqual(failed["status"], "ok")
        self.assertFalse(failed["played"])
        # Nothing was heard: the guard did not record, the retry plays.
        reply = self.daemon._serve_voice(self.speak_req("Silent message"))
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply["played"])
        self.assertEqual(len(rec["played"]), 2)

    # ---------------------------------------------------------------- D11
    def test_size_cap_holds(self):
        rec = self.fake_voice()
        for i in range(self.daemon.DEDUP_MAX_ENTRIES + 50):
            self.assertEqual(self.daemon._serve_voice(
                self.speak_req(f"message {i}"))["status"], "ok")
        with self.daemon._RECENT_LOCK:
            self.assertLessEqual(len(self.daemon._RECENT),
                                 self.daemon.DEDUP_MAX_ENTRIES)
        self.assertEqual(len(rec["played"]),
                         self.daemon.DEDUP_MAX_ENTRIES + 50)

    # ------------------------------------------------- the guard and parking
    def test_park_branch_still_precedes_for_a_new_message(self):
        """A NEW message while busy is still parked with a card (the kept
        behavior) — the guard only ever short-circuits duplicates."""
        entered, release = threading.Event(), threading.Event()
        self.fake_voice(entered=entered, release=release)
        first = threading.Thread(
            target=self.daemon._serve_voice,
            args=(self.speak_req("First message"),), daemon=True)
        first.start()
        self.assertTrue(entered.wait(5))

        replies: list = []
        parked = threading.Thread(
            target=lambda: replies.append(self.daemon._serve_voice(
                self.speak_req("New message", card=True))),
            daemon=True)
        parked.start()
        parked.join(5)
        release.set()
        first.join(10)

        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["status"], "awaiting_confirmation")
        self.assertTrue(replies[0]["card"])


if __name__ == "__main__":
    unittest.main()
