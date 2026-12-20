import ctypes
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import desktop


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def perf_counter(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class TextDiffTests(unittest.TestCase):
    def test_diff_preserves_order_and_excess_duplicates(self):
        self.assertEqual(desktop._diff_texts(["a", "b", "a"], ["a", "b", "a", "c", "a"]), ["c", "a"])
        self.assertEqual(desktop._diff_texts(["a", "b"], ["b", "a"]), [])

    def test_late_previous_text_is_filtered_before_and_after_echo(self):
        baseline = ["old prompt", "old reply"]
        stale = "late previous reply"
        sent = "new prompt"
        self.assertEqual(desktop._evaluate_wait_sample(baseline, baseline + [stale], sent, None), ([], None))
        candidates, prefix = desktop._evaluate_wait_sample(
            baseline, baseline + [stale, "You: new  prompt", sent, "current reply"], sent, None
        )
        self.assertEqual(candidates, ["current reply"])
        self.assertEqual(prefix, [stale, "You: new  prompt"])
        self.assertEqual(
            desktop._evaluate_wait_sample(baseline, [stale, "current reply"], sent, prefix),
            (["current reply"], prefix),
        )

    def test_identical_prompt_must_appear_again_in_a_new_turn(self):
        baseline = ["repeat this", "first reply"]
        self.assertEqual(desktop._evaluate_wait_sample(baseline, baseline, "repeat this", None), ([], None))
        self.assertEqual(
            desktop._evaluate_wait_sample(baseline, baseline + ["repeat this", "second reply"], "repeat this", None),
            (["second reply"], ["repeat this"]),
        )


class WaitTextTests(unittest.TestCase):
    def setUp(self):
        self.worker = desktop.UiaWorker()
        self.addCleanup(self.worker.shutdown)
        self.collect = self.enterContext(patch.object(self.worker, "_collect_texts"))
        self.resolve = self.enterContext(patch.object(
            desktop, "resolve_window", return_value={"handle": 20, "title": "Chat"}
        ))

    def test_wait_reasons_and_prompt_filtering(self):
        baseline = ["repeat", "previous reply"]
        stale = baseline + ["late fragment"]
        echoed = stale + ["repeat"]
        reply = echoed + ["current reply"]
        cases = [
            ("settled", [stale, stale, echoed, reply, reply, reply], True, ["current reply"]),
            ("timeout_waiting_sent", [stale] * 6, False, []),
            ("timeout_waiting_reply", [echoed] * 6, True, []),
            ("timeout_unsettled", [echoed + [str(i)] for i in range(6)], True, ["5"]),
        ]
        for reason, samples, confirmed, new_texts in cases:
            with self.subTest(reason=reason), patch.object(desktop, "time", FakeClock()):
                self.collect.reset_mock(side_effect=True)
                self.collect.side_effect = samples
                result = self.worker.wait_text(
                    query="Chat", baseline=baseline, expect_sent="repeat", tail=0,
                    timeout=0.75, poll_interval=0.125, settle_seconds=0.25, min_len=2,
                )
                self.assertEqual(result["reason"], reason)
                self.assertIs(result["settled"], reason == "settled")
                self.assertIs(result["echo_confirmed"], confirmed)
                self.assertEqual(result["new_texts"], new_texts)
                self.assertEqual(result["tail"], samples[-1])
                self.assertEqual(self.collect.call_count, 6)
                self.collect.assert_called_with(hwnd=20, min_len=2)
                self.resolve.assert_called_with(handle=0, query="Chat")

    def test_explicit_baseline_is_compared_with_matching_tail_scope(self):
        self.collect.return_value = ["older history", "last reply", "new text"]
        for tail, baseline, expected_tail in (
            (0, ["older history", "last reply"], self.collect.return_value),
            (2, ["last reply"], ["last reply", "new text"]),
        ):
            with self.subTest(tail=tail), patch.object(desktop, "time", FakeClock()):
                result = self.worker.wait_text(handle=20, baseline=baseline, tail=tail, settle_seconds=0)
                self.assertEqual(result["reason"], "settled")
                self.assertTrue(result["echo_confirmed"])
                self.assertEqual(result["new_texts"], ["new text"])
                self.assertEqual(result["tail"], expected_tail)

    def test_read_completes_while_wait_is_between_polls(self):
        sleeping = Event()
        resume = Event()
        clock = FakeClock()

        def sleep(seconds):
            sleeping.set()
            if not resume.wait(3):
                raise TimeoutError("test did not release the polling thread")
            clock.sleep(seconds)

        self.collect.side_effect = [["old"], ["snapshot"], ["old", "reply"]]
        test_time = SimpleNamespace(perf_counter=clock.perf_counter, sleep=sleep)
        with patch.object(desktop, "time", test_time), ThreadPoolExecutor(max_workers=2) as callers:
            waiter = callers.submit(
                self.worker.wait_text, handle=20, baseline=["old"], timeout=5, settle_seconds=0,
            )
            try:
                self.assertTrue(sleeping.wait(3), "wait_text never reached its polling sleep")
                reader = callers.submit(self.worker.read_text, handle=20)
                self.assertEqual(reader.result(timeout=2)["texts"], ["snapshot"])
                self.assertFalse(waiter.done())
            finally:
                resume.set()
            self.assertEqual(waiter.result(timeout=3)["new_texts"], ["reply"])


class InputTests(unittest.TestCase):
    def setUp(self):
        self.user32 = self.enterContext(patch.object(desktop, "user32"))
        self.kernel32 = self.enterContext(patch.object(desktop, "kernel32"))
        self.focus = self.enterContext(patch.object(desktop, "_force_foreground", return_value=True))
        self.resolve = self.enterContext(patch.object(
            desktop, "resolve_window", return_value={"handle": 20, "title": "Editor"}
        ))
        self.enterContext(patch.object(desktop, "time", FakeClock()))
        self.user32.GetForegroundWindow.return_value = 20

    def test_invalid_input_is_rejected_before_resolving_or_focusing(self):
        cases = [
            (desktop.type_text, {"text": "x", "mode": "invalid"}, "mode"),
            (desktop.type_text, {"text": "x", "handle": -1}, "handle"),
            (desktop.type_text, {"text": "x", "paste_delay": float("nan")}, "paste_delay"),
            (desktop.type_text, {"text": "x", "paste_delay": -0.1}, "paste_delay"),
            (desktop.type_text, {"text": "x", "replace": "yes"}, "replace"),
            (desktop.type_text, {"text": "x", "name": 123}, "name"),
            (desktop.send_hotkey, {"keys": "ctrl+invalid"}, "Unsupported key"),
            (desktop.send_hotkey, {"keys": "enter", "handle": True}, "handle"),
        ]
        for function, kwargs, error in cases:
            with self.subTest(function=function.__name__, kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, error):
                    function(**({"handle": 20} | kwargs))
        self.resolve.assert_not_called()
        self.focus.assert_not_called()
        self.assertEqual(self.user32.mock_calls, [])

    def test_partial_and_zero_input_stop_before_enter(self):
        for queued in (1, 0):
            with self.subTest(queued=queued):
                self.user32.SendInput.reset_mock()
                self.user32.SendInput.return_value = queued
                with self.assertRaisesRegex(RuntimeError, f"SendInput queued {queued}/2"):
                    desktop.type_text("x", handle=20, mode="unicode", press_enter=True)
                self.user32.SendInput.assert_called_once()
                count, inputs, _ = self.user32.SendInput.call_args.args
                self.assertEqual(count, 2)
                self.assertEqual([event.ki.wScan for event in inputs[:count]], [ord("x")] * 2)
                self.assertEqual([event.ki.wVk for event in inputs[:count]], [0, 0])

    def test_hotkey_reports_zero_sendinput(self):
        self.user32.SendInput.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "SendInput queued 0/4"):
            desktop.send_hotkey("ctrl+n", handle=20)
        self.user32.SendInput.assert_called_once()

    def test_clipboard_restore_preserves_concurrent_copy(self):
        owner = 30
        self.user32.CreateWindowExW.return_value = owner
        self.user32.GetClipboardOwner.return_value = owner
        self.user32.GetClipboardSequenceNumber.side_effect = [41, 42]
        self.user32.SendInput.side_effect = lambda count, *_: count
        self.kernel32.GlobalAlloc.return_value = 50
        buffer = ctypes.create_string_buffer(128)
        self.kernel32.GlobalLock.return_value = ctypes.addressof(buffer)
        with patch.object(desktop, "_read_open_clipboard", return_value="previous copy"):
            result = desktop.type_text("paste me", handle=20, mode="paste")
        self.assertFalse(result["clipboard_restored"])
        self.user32.EmptyClipboard.assert_called_once()
        self.user32.SetClipboardData.assert_called_once_with(desktop.CF_UNICODETEXT, 50)
        self.assertEqual(self.user32.GetClipboardSequenceNumber.call_count, 2)
        self.kernel32.GlobalAlloc.assert_called_once()
        self.kernel32.GlobalFree.assert_not_called()  # The system owns the published allocation.
        self.user32.DestroyWindow.assert_called_once_with(owner)

    def test_auto_uses_unicode_for_image_files_and_rich_clipboards(self):
        for formats, backup in (
            ([8], None),  # CF_DIB
            ([15], None),  # CF_HDROP
            ([desktop.CF_UNICODETEXT, 2], "label"),  # CF_BITMAP plus text
            ([desktop.CF_UNICODETEXT, 0xC001], "plain version"),  # Registered HTML/RTF format
            ([desktop.CF_UNICODETEXT], None),  # A text backup could not be read.
        ):
            with self.subTest(formats=formats), patch.object(desktop, "_read_open_clipboard", return_value=backup):
                self.user32.EnumClipboardFormats.side_effect = [*formats, 0]
                self.user32.SendInput.side_effect = lambda n, *_: n
                self.user32.SendInput.reset_mock()
                result = desktop.type_text("图片", handle=20, mode="auto")
                self.assertEqual(result["mode_used"], "unicode")
                count, inputs, _ = self.user32.SendInput.call_args.args
                self.assertEqual([event.ki.wScan for event in inputs[:count:2]], list(map(ord, "图片")))
                self.user32.EmptyClipboard.assert_not_called()
                self.user32.SetClipboardData.assert_not_called()

    def test_paste_for_plain_auto_explicit_and_multiline_input(self):
        for mode, text, formats, backup in (
            ("auto", "文字", [], None),
            ("auto", "文字", [13, 1, 7, 16], "old"),
            ("paste", "文字", [8], None),
            ("auto", "line\nline", [8], None),
        ):
            with (
                self.subTest(mode=mode, text=text, formats=formats),
                patch.object(desktop, "_read_open_clipboard", return_value=backup),
                patch.object(desktop, "_write_open_clipboard", return_value=True) as write,
            ):
                self.user32.EnumClipboardFormats.side_effect = [*formats, 0]
                self.user32.GetClipboardSequenceNumber.return_value = 41
                self.user32.GetClipboardOwner.return_value = self.user32.CreateWindowExW.return_value
                self.user32.SendInput.side_effect = lambda n, *_: n
                result = desktop.type_text(text, handle=20, mode=mode)
                self.assertEqual(result["mode_used"], "paste")
                self.assertEqual(write.call_args_list[0].args, (desktop._clipboard_bytes(text),))
                if backup is not None:
                    self.assertTrue(result["clipboard_restored"])
                    write.assert_called_with(desktop._clipboard_bytes(backup))

    def test_replace_sends_ctrl_a_and_uia_mode_stays_headless(self):
        self.user32.SendInput.side_effect = lambda count, *_: count
        result = desktop.type_text("fresh", handle=20, mode="unicode", replace=True)
        self.assertTrue(result["replace"])
        self.assertEqual(self.user32.SendInput.call_count, 2)
        clear_count, clear_inputs, _ = self.user32.SendInput.call_args_list[0].args
        self.assertEqual(clear_count, 4)
        self.assertEqual([clear_inputs[i].ki.wVk for i in range(4)], [0x11, ord("A"), ord("A"), 0x11])

        self.focus.reset_mock()
        self.user32.SendInput.reset_mock()
        with patch.object(
            desktop.uia_worker,
            "set_text_value",
            return_value={
                "action": "set_value",
                "handle": 20,
                "title_before": "Editor",
                "title_after": "Editor",
                "control": {"type": "Document", "name": "文本编辑器", "id": ""},
                "changed": True,
            },
        ) as set_val:
            res_uia = desktop.type_text("headless", handle=20, mode="uia")
        set_val.assert_called_once_with(
            handle=20, query="", text="headless", name="", automation_id="", control_type="", focus_after=False,
        )
        self.focus.assert_not_called()
        self.user32.SendInput.assert_not_called()
        self.assertEqual(res_uia["mode_used"], "uia")
        self.assertTrue(res_uia["headless"])
        self.assertIsNone(res_uia["clipboard_restored"])


class RunSequenceTests(unittest.TestCase):
    def setUp(self):
        self.foreground = 10
        self.clock = FakeClock()
        self.user32 = self.enterContext(patch.object(desktop, "user32"))
        self.user32.GetForegroundWindow.side_effect = lambda: self.foreground
        self.enterContext(patch.object(desktop, "time", self.clock))
        self.enterContext(patch.object(desktop, "_get_window_title", return_value="Window"))
        self.focus = self.enterContext(patch.object(desktop, "_force_foreground", side_effect=self.set_foreground))
        self.resolve = self.enterContext(patch.object(desktop, "resolve_window", side_effect=self.resolve_window))
        self.uia = self.enterContext(patch.object(desktop, "uia_worker", new=Mock(spec=desktop.UiaWorker)))
        self.uia.read_text.side_effect = lambda **kw: {"handle": kw["handle"], "texts": ["baseline"]}
        self.uia.wait_text.side_effect = lambda **kw: {"handle": kw["handle"], "tail": ["sample"], "settled": True}

    def set_foreground(self, handle):
        self.foreground = handle
        return True

    @staticmethod
    def resolve_window(handle=0, query=""):
        return {"handle": handle or {"outer": 20, "other": 30}[query], "title": "Window"}

    def test_all_steps_validate_before_step_zero(self):
        cases = [
            ({"op": "type_text", "text": "x", "press_enter": "false"}, "press_enter"),
            ({"op": "type_text", "text": "x", "paste_delay": -1}, "paste_delay"),
            ({"op": "type_text", "text": "x", "paste_delay": float("nan")}, "paste_delay"),
            ({"op": "unknown"}, "Unknown sequence op"),
            ({"op": "wait", "seconds": float("nan")}, "seconds"),
        ]
        for step, message in cases:
            with self.subTest(step=step), self.assertRaisesRegex(ValueError, rf"Step 1 .*{message}"):
                desktop.run_sequence([{"op": "focus"}, step], handle=20, restore_focus=True)
        self.resolve.assert_not_called()
        self.assertEqual(self.user32.mock_calls, [])
        self.focus.assert_not_called()

    def test_step_selectors_override_outer_selectors(self):
        for outer, selector, expected in (
            ({"handle": 20}, {"query": "other"}, (0, "other")),
            ({"query": "outer"}, {"handle": 40}, (40, "")),
        ):
            with self.subTest(outer=outer, selector=selector):
                self.uia.inspect_ui.reset_mock()
                result = desktop.run_sequence([{"op": "inspect_ui", **selector}], **outer)
                self.assertTrue(result["ok"])
                kwargs = self.uia.inspect_ui.call_args.kwargs
                self.assertEqual((kwargs["handle"], kwargs["query"]), expected)

    def test_missing_launch_window_blocks_implicit_window_actions(self):
        for op, args in (("type_text", {"text": "private"}), ("hotkey", {"keys": "enter"}), ("focus", {})):
            with (
                self.subTest(op=op),
                patch.object(desktop, "launch_app", return_value={"window": None}),
                patch.object(desktop, "type_text") as send,
                patch.object(desktop, "send_hotkey") as hotkey,
            ):
                result = desktop.run_sequence([{"op": "launch", "app": "Chat"}, {"op": op, **args}])
                self.assertFalse(result["ok"])
                self.assertIsNone(result["results"][0]["result"]["window"])
                self.assertIn("Launch did not attach", result["results"][1]["error"])
                send.assert_not_called()
                hotkey.assert_not_called()
                self.focus.assert_not_called()

    def test_missing_launch_window_allows_explicit_targets_and_relaunch(self):
        launch = {"op": "launch", "app": "Chat"}
        send_step = {"op": "type_text", "text": "private"}
        for outer, steps, expected_handle in (
            ({"query": "outer"}, [launch, send_step], 20),
            ({}, [launch, {**send_step, "handle": 30}], 30),
            ({}, [launch, {"op": "launch", "app": "Retry"}, send_step], 40),
        ):
            with (
                self.subTest(outer=outer, steps=steps),
                patch.object(desktop, "launch_app", side_effect=[{"window": None}, {"window": {"handle": 40}}]),
                patch.object(desktop, "type_text") as send,
            ):
                result = desktop.run_sequence(steps, **outer)
                self.assertTrue(result["ok"], result)
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["handle"], expected_handle)

    def test_instant_echo_and_reply_use_pre_submit_baseline(self):
        worker = desktop.UiaWorker()
        self.addCleanup(worker.shutdown)
        visible = ["previous reply"]
        samples = []

        def collect(hwnd, min_len):
            samples.append((hwnd, min_len, list(visible)))
            return list(visible)

        def submit(**kwargs):
            visible.extend([kwargs["text"], "instant reply"])
            return {"handle": kwargs["handle"]}

        with (
            patch.object(desktop, "uia_worker", worker),
            patch.object(worker, "_collect_texts", side_effect=collect),
            patch.object(desktop, "type_text", side_effect=submit) as send,
        ):
            result = desktop.run_sequence([
                {"op": "type_text", "text": "prompt", "press_enter": True, "paste_delay": 0.75},
                {"op": "wait_text", "query": "outer", "tail": 3, "min_len": 2,
                 "settle_seconds": 0, "require_settled": True},
            ], handle=20)
        self.assertTrue(result["ok"], result)
        self.assertEqual(samples, [(20, 2, ["previous reply"]), (20, 2, visible)])
        self.assertEqual(send.call_args.kwargs["paste_delay"], 0.75)
        waited = result["results"][1]["result"]
        self.assertTrue(waited["echo_confirmed"])
        self.assertEqual(waited["new_texts"], ["instant reply"])

    def test_submit_reuses_compatible_read_and_honors_explicit_baseline(self):
        for wait, reads, baseline in (
            ({}, 1, ["baseline"]),
            ({"tail": 3}, 2, ["baseline"]),
            ({"tail": 3, "baseline": []}, 1, []),
            ({"tail": 3, "baseline": None}, 1, None),
        ):
            with self.subTest(wait=wait), patch.object(desktop, "type_text", return_value={"handle": 20}):
                self.uia.read_text.reset_mock()
                result = desktop.run_sequence([
                    {"op": "read_text"},
                    {"op": "type_text", "text": "prompt", "press_enter": True},
                    {"op": "read_text", "handle": 30},
                    {"op": "wait_text", **wait},
                ], handle=20)
                self.assertTrue(result["ok"], result)
                self.assertEqual(self.uia.read_text.call_count, reads + 1)  # Includes the read on window 30.
                self.assertEqual(self.uia.wait_text.call_args.kwargs["baseline"], baseline)

    def test_focus_is_restored_before_each_passive_operation(self):
        for op in ("wait_text", "read_text", "inspect_ui", "wait"):
            with self.subTest(op=op):
                self.focus.reset_mock()
                observed = []

                def observe(*args, **kwargs):
                    observed.append(self.foreground)
                    return {"handle": 20, "tail": [], "texts": [], "settled": True}

                target, method = (self.clock, "sleep") if op == "wait" else (self.uia, op)
                with patch.object(target, method, side_effect=observe):
                    result = desktop.run_sequence([{"op": "focus"}, {"op": op}], handle=20, restore_focus=True)
                self.assertTrue(result["ok"])
                self.assertEqual(observed, [10])
                self.assertEqual([call.args[0] for call in self.focus.call_args_list], [20, 10])

    def test_focus_is_left_on_third_window_after_user_switch(self):
        def user_switch(handle, operation):
            self.foreground = 30
            return True

        self.user32.ShowWindow.side_effect = user_switch
        result = desktop.run_sequence(
            [{"op": "focus"}, {"op": "minimize", "handle": 40}, {"op": "read_text"}],
            handle=20, restore_focus=True,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(self.foreground, 30)
        self.focus.assert_called_once_with(20)

    def test_baseline_is_bound_to_handle_tail_and_min_len(self):
        for overrides, expected in (
            ({}, ["baseline"]),
            ({"handle": 30}, None),
            ({"tail": 2}, None),
            ({"min_len": 2}, None),
            ({"baseline": None}, None),
        ):
            with self.subTest(overrides=overrides):
                result = desktop.run_sequence(
                    [{"op": "read_text", "tail": 0}, {"op": "wait_text", "tail": 0, **overrides}], handle=20,
                )
                self.assertTrue(result["ok"])
                self.assertEqual(self.uia.wait_text.call_args.kwargs["baseline"], expected)

    def test_prompt_handoff_is_once_per_submission_and_can_be_disabled(self):
        for first_wait, expected in (
            ({}, "prompt"),
            ({"expect_sent": ""}, ""),
            ({"expect_sent": "explicit"}, "explicit"),
        ):
            with self.subTest(first_wait=first_wait), patch.object(desktop, "type_text", return_value={"handle": 20}):
                self.uia.wait_text.reset_mock()
                result = desktop.run_sequence([
                    {"op": "type_text", "text": "prompt", "press_enter": True},
                    {"op": "wait_text", "handle": 30},
                    {"op": "wait_text", **first_wait},
                    {"op": "wait_text"},
                ], handle=20)
                self.assertTrue(result["ok"])
                self.assertEqual(
                    [call.kwargs["expect_sent"] for call in self.uia.wait_text.call_args_list], ["", expected, ""]
                )

    def test_require_settled_fails_step_and_stops_sequence(self):
        with patch.object(self.uia, "wait_text", return_value={"handle": 20, "tail": [], "settled": False}):
            result = desktop.run_sequence(
                [{"op": "wait_text", "require_settled": True}, {"op": "wait"}], handle=20,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["steps_executed"], 1)
        self.assertFalse(result["results"][0]["ok"])
        self.assertFalse(result["results"][0]["result"]["settled"])

    def test_wait_reports_elapsed_time_instead_of_requested_duration(self):
        def oversleep(seconds):
            self.clock.now += seconds + 0.125

        with patch.object(self.clock, "sleep", side_effect=oversleep) as sleep:
            result = desktop.run_sequence([{"op": "wait", "seconds": 100}])
        sleep.assert_called_once_with(15.0)
        self.assertEqual(result["results"][0]["result"]["waited"], 15.125)


class LaunchAppTests(unittest.TestCase):
    def test_start_menu_ignores_unrelated_popup_and_background_returns_focus_without_minimizing(self):
        popup = {"handle": 11, "title": "Reminder", "process": "Calendar", "active": True, "minimized": False}
        chat = {"handle": 20, "title": "Team Chat", "process": "Client", "active": True, "minimized": False}
        app = {"Name": "Team Chat", "AppID": "Chat!App"}
        for before, later, expected in (([], [popup], None), ([], [popup, chat], chat),
                                        ([chat], [chat, popup], chat)):
            snapshots = [before, [*before, popup]]
            with (
                self.subTest(before=before, later=later),
                patch.object(desktop.os.path, "exists", return_value=False),
                patch.object(desktop, "_resolve_executable", return_value=None),
                patch.object(desktop, "list_windows", side_effect=lambda: snapshots.pop(0) if snapshots else later),
                patch.object(desktop, "time", FakeClock()) as clock,
                patch.object(desktop.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(app))),
                patch.object(desktop.subprocess, "Popen"),
                patch.object(desktop, "user32") as api,
                patch.object(desktop, "_force_foreground", return_value=True) as restore_fg,
            ):
                api.GetForegroundWindow.return_value = 99
                api.IsWindow.return_value = True
                api.IsIconic.return_value = False
                result = desktop.launch_app("Chat", wait_timeout=1, background=True)
                api.ShowWindow.assert_not_called()
                if expected is None:
                    self.assertIsNone(result["window"])
                    restore_fg.assert_not_called()
                    self.assertGreaterEqual(clock.now, 1)
                else:
                    self.assertEqual(result["window"]["handle"], chat["handle"])
                    self.assertFalse(result["window"]["active"])
                    self.assertFalse(result["window"]["minimized"])
                    self.assertTrue(result["focus_returned"])
                    restore_fg.assert_called_once_with(99)
                    if before:
                        self.assertGreaterEqual(clock.now, 0.5)

        # If the user actively switched to a third window during launch, do not hijack focus back.
        with (
            patch.object(desktop.os.path, "exists", return_value=False),
            patch.object(desktop, "_resolve_executable", return_value=None),
            patch.object(desktop, "list_windows", side_effect=[[], [chat]]),
            patch.object(desktop, "time", FakeClock()),
            patch.object(desktop.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(app))),
            patch.object(desktop.subprocess, "Popen"),
            patch.object(desktop, "user32") as api,
            patch.object(desktop, "_force_foreground", return_value=True) as restore_fg,
        ):
            api.GetForegroundWindow.side_effect = [99, 30]
            api.IsWindow.return_value = True
            api.IsIconic.return_value = False
            res_third = desktop.launch_app("Chat", wait_timeout=1, background=True)
            self.assertFalse(res_third["focus_returned"])
            restore_fg.assert_not_called()

    def test_start_menu_queries_and_launches_chinese_app_using_utf8(self):
        app = "计算器"
        window = {"handle": 20, "title": app, "process": "CalculatorApp"}
        output = "\ufeff" + json.dumps({"Name": app, "AppID": "Calculator!App"}, ensure_ascii=False)

        def run(*args, **kwargs):
            return SimpleNamespace(returncode=0, stdout=output.encode("utf-8").decode(kwargs["encoding"]))

        with (
            patch.object(desktop.os.path, "exists", return_value=False),
            patch.object(desktop, "_resolve_executable", return_value=None),
            patch.object(desktop, "list_windows", side_effect=[[], [window]]),
            patch.object(desktop, "time", FakeClock()),
            patch.object(desktop.subprocess, "run", side_effect=run) as run_ps,
            patch.object(desktop.subprocess, "Popen") as popen,
        ):
            result = desktop.launch_app(app)
        self.assertEqual(result, {"requested": app, "launched": app, "window": window})
        self.assertEqual(run_ps.call_args.kwargs["encoding"], "utf-8")
        self.assertIn("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8", run_ps.call_args.args[0][-1])
        popen.assert_called_once_with(
            ["explorer.exe", "shell:AppsFolder\\Calculator!App"],
            close_fds=True, creationflags=desktop.subprocess.CREATE_NO_WINDOW,
        )

    def test_launch_short_command_with_args_uri_scheme_msc_and_stub(self):
        win_np = {"handle": 31, "pid": 777, "process": "Notepad", "title": "无标题 - Notepad", "active": False, "minimized": False}
        with (
            patch.object(desktop.os.path, "exists", return_value=False),
            patch.object(desktop.shutil, "which", side_effect=lambda name: r"C:\Windows\System32\notepad.exe" if name == "notepad" else None),
            patch.object(desktop, "list_windows", side_effect=[[], [win_np]]),
            patch.object(desktop, "time", FakeClock()),
            patch.object(desktop.subprocess, "Popen", return_value=SimpleNamespace(pid=777)) as popen,
        ):
            res = desktop.launch_app("notepad", background=True, args='--user-data-dir="C:\\My Dir" --flag \'val 1\'')
        self.assertEqual(res["launched"], "notepad")
        self.assertEqual(res["window"]["handle"], 31)
        self.assertEqual(popen.call_args.args[0], [r"C:\Windows\System32\notepad.exe", r"--user-data-dir=C:\My Dir", "--flag", "val 1"])
        self.assertEqual(popen.call_args.kwargs["startupinfo"].wShowWindow, desktop.SW_SHOWNOACTIVATE)

        # URI schemes both without (ms-settings:) and with slashes (obsidian://)
        win_cfg = {"handle": 42, "pid": 888, "process": "ApplicationFrameHost", "title": "设置", "active": True, "minimized": False}
        win_obs = {"handle": 43, "pid": 889, "process": "Obsidian", "title": "Vault - Obsidian", "active": True, "minimized": False}
        for uri, win in (("ms-settings:about", win_cfg), ("obsidian://open?vault=Notes", win_obs)):
            with (
                self.subTest(uri=uri),
                patch.object(desktop.os.path, "exists", return_value=False),
                patch.object(desktop.os, "startfile", create=True) as startfile,
                patch.object(desktop, "list_windows", side_effect=[[], [win]]),
                patch.object(desktop, "time", FakeClock()),
            ):
                res_uri = desktop.launch_app(uri)
            startfile.assert_called_once_with(uri)
            self.assertEqual(res_uri["window"], win)

        # .msc files open via ShellExecute (os.startfile) instead of Popen WinError 193
        win_mmc = {"handle": 44, "pid": 890, "process": "mmc", "title": "服务", "active": True, "minimized": False}
        with (
            patch.object(desktop.os.path, "exists", return_value=False),
            patch.object(desktop, "_resolve_executable", return_value=r"C:\Windows\System32\services.msc"),
            patch.object(desktop.os, "startfile", create=True) as startfile,
            patch.object(desktop.subprocess, "Popen") as popen,
            patch.object(desktop, "list_windows", side_effect=[[], [win_mmc]]),
            patch.object(desktop, "time", FakeClock()),
        ):
            res_msc = desktop.launch_app("services")
        startfile.assert_called_once_with(r"C:\Windows\System32\services.msc")
        popen.assert_not_called()
        self.assertEqual(res_msc["launched"], "services")

        # Win11 stub process (calc.exe -> CalculatorApp) matches new window via _EXE_WINDOW_HINTS
        win_calc = {"handle": 45, "pid": 999, "process": "CalculatorApp", "title": "计算器", "active": True, "minimized": False}
        with (
            patch.object(desktop.os.path, "exists", return_value=False),
            patch.object(desktop, "_resolve_executable", return_value=r"C:\Windows\System32\calc.exe"),
            patch.object(desktop.subprocess, "Popen", return_value=SimpleNamespace(pid=111)),
            patch.object(desktop, "list_windows", side_effect=[[], [win_calc]]),
            patch.object(desktop, "time", FakeClock()),
        ):
            res_calc = desktop.launch_app("calc")
        self.assertEqual(res_calc["window"], win_calc)

        with (
            patch.object(desktop.os.path, "exists", return_value=False),
            patch.object(desktop, "_resolve_executable", return_value=None),
            patch.object(desktop, "list_windows", return_value=[]),
            patch.object(desktop.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="[]")),
        ):
            with self.assertRaises(desktop.CodedRuntimeError) as ctx:
                desktop.launch_app("totally-missing-app")
        self.assertEqual(ctx.exception.code, "APP_NOT_FOUND")


class ReadTextAndSurfaceTests(unittest.TestCase):
    def test_collect_texts_includes_standalone_document_and_excludes_container_and_wait_polling(self):
        worker = desktop.UiaWorker()
        self.addCleanup(worker.shutdown)

        class FakeEl:
            def __init__(self, ctype, name, val=None, text_range=None, children=None):
                self.CachedControlType = ctype
                self.CachedName = name
                self.CurrentControlType = ctype
                self._val = val
                self._text_range = text_range
                self.children = children or []

            def GetCachedPropertyValue(self, prop_id):
                return self._val if prop_id == desktop.UIA_VALUE_VALUE_PROPERTY_ID else None

            def GetCurrentPattern(self, pat_id):
                if pat_id == desktop.UIA_TEXT_PATTERN_ID and self._text_range is not None:
                    return SimpleNamespace(
                        QueryInterface=lambda _: SimpleNamespace(
                            DocumentRange=SimpleNamespace(GetText=lambda _limit: self._text_range)
                        )
                    )
                return None

        # Browser container Document holds child Text nodes and URL ValueValue -> must NOT duplicate into texts
        child_msg = FakeEl(desktop.UIA_TEXT_CONTROL_TYPE_ID, "assistant reply")
        container_doc = FakeEl(desktop.UIA_DOCUMENT_CONTROL_TYPE_ID, "RootWebArea", val="https://chat.example", text_range="prompt assistant reply", children=[child_msg])
        items = [
            FakeEl(desktop.UIA_DOCUMENT_CONTROL_TYPE_ID, "文本编辑器", val="line1\r\nline2"),
            container_doc,
            child_msg,
            FakeEl(desktop.UIA_TEXT_CONTROL_TYPE_ID, "状态栏"),
            FakeEl(desktop.UIA_EDIT_CONTROL_TYPE_ID, "地址栏", val="", text_range="example.com"),
        ]
        fake_arr = SimpleNamespace(Length=len(items), GetElement=lambda idx: items[idx])
        fake_root = SimpleNamespace(FindAllBuildCache=lambda *_: fake_arr)
        fake_uia = Mock()
        fake_uia.ElementFromHandle.return_value = fake_root
        fake_walker = SimpleNamespace(
            GetFirstChildElement=lambda el: el.children[0] if getattr(el, "children", None) else None,
            GetNextSiblingElement=lambda el: None,
        )
        with (
            patch.object(worker, "_ensure_ready"),
            patch.object(worker, "_uia", fake_uia),
            patch.object(worker, "_walker", fake_walker),
            patch.object(worker, "_uia_mod", Mock()),
            patch.object(desktop, "resolve_window", return_value={"handle": 55, "title": "Notepad"}),
        ):
            res = worker.read_text(handle=55)
            self.assertEqual(res["texts"], ["line1\nline2", "assistant reply", "状态栏", "example.com"])
            self.assertEqual(
                res["sources"],
                [
                    {"type": "Document", "name": "文本编辑器", "text": "line1\nline2"},
                    {"type": "Edit", "name": "地址栏", "text": "example.com"},
                ],
            )
            self.assertEqual(worker._last_sources, {})
            self.assertFalse(worker._collect_inputs_mode)

            # Sample mode (used by wait_text) queries Text only, leaving _last_sources untouched.
            fake_uia.CreatePropertyCondition.reset_mock()
            fake_uia.CreateOrCondition.reset_mock()
            worker._sample_texts_impl(55, 1)
            self.assertEqual(fake_uia.CreatePropertyCondition.call_count, 1)
            fake_uia.CreateOrCondition.assert_not_called()
            self.assertEqual(worker._last_sources, {})

    def test_chromium_empty_read_wakes_and_adds_hint(self):
        worker = desktop.UiaWorker()
        self.addCleanup(worker.shutdown)
        with (
            patch.object(desktop, "resolve_window", return_value={"handle": 77, "title": "ChatGPT"}),
            patch.object(worker, "_collect_texts", return_value=[]),
            patch.object(desktop, "_get_window_class", return_value="Chrome_WidgetWin_1"),
            patch.object(desktop, "time", FakeClock()),
            patch.object(desktop, "user32") as api,
        ):
            api.FindWindowExW.return_value = 0
            api.SendMessageTimeoutW.return_value = 0
            res = worker.read_text(handle=77)
        api.SendMessageTimeoutW.assert_called_once()
        self.assertEqual(res["count"], 0)
        self.assertIn("--force-renderer-accessibility", res["hint"])

    def test_inspect_ui_skeleton_and_system_surface_resolution(self):
        worker = desktop.UiaWorker()
        self.addCleanup(worker.shutdown)
        leaf = {"type": "MenuItem", "name": "Leaf", "id": "", "enabled": True, "rect": [0, 0, 10, 10]}
        child_pane = {"type": "Pane", "name": "Body", "id": "body", "enabled": True, "rect": [0, 0, 100, 100], "children": [leaf]}
        root = {"type": "Window", "name": "App", "id": "", "enabled": True, "rect": [0, 0, 200, 200], "children": [child_pane]}
        fake_walker = SimpleNamespace(
            GetFirstChildElement=lambda el: el.get("children", [None])[0] if el.get("children") else None,
            GetNextSiblingElement=lambda el: None,
        )
        fake_uia = Mock()
        fake_uia.ElementFromHandle.return_value = root
        with (
            patch.object(worker, "_ensure_ready"),
            patch.object(worker, "_uia", fake_uia),
            patch.object(worker, "_walker", fake_walker),
            patch.object(worker, "_node_info", side_effect=lambda el: {k: v for k, v in el.items() if k != "children"}),
            patch.object(desktop, "resolve_window", return_value={"handle": 66, "title": "App"}),
        ):
            res = worker.inspect_ui(handle=66, max_depth=1, skeleton=True)
        self.assertTrue(res["skeleton"])
        self.assertIn("[..]", res["tree"])
        self.assertNotIn("Leaf", res["tree"])

        # run_sequence inspect_ui(skeleton=True) defaults max_depth to 2 rather than 5
        with patch.object(desktop, "resolve_window", return_value={"handle": 66, "title": "App"}), patch.object(
            desktop, "uia_worker", new=Mock(spec=desktop.UiaWorker)
        ) as mock_uia:
            mock_uia.inspect_ui.return_value = {"handle": 66, "tree": ""}
            desktop.run_sequence([{"op": "inspect_ui", "skeleton": True}], handle=66)
        self.assertEqual(mock_uia.inspect_ui.call_args.kwargs["max_depth"], 2)

        for cls_name, expected_surface, kw in (
            ("Shell_TrayWnd", "taskbar", {"query": "taskbar"}),
            ("TopLevelWindowForOverflowXamlIsland", "system_tray", {"include_system": True}),
        ):
            with self.subTest(cls_name=cls_name), patch.object(desktop, "user32") as api, patch.object(
                desktop, "_is_cloaked", return_value=False
            ), patch.object(desktop, "_get_process_name", return_value="explorer"):
                def fake_enum(cb, lparam):
                    cb(999, 0)
                    return True

                api.EnumWindows.side_effect = fake_enum
                api.IsWindowVisible.return_value = True
                api.IsIconic.return_value = False
                api.GetWindowTextLengthW.return_value = 0
                api.GetClassNameW.side_effect = lambda h, buf, n, c=cls_name: (setattr(buf, "value", c) or len(c))
                api.GetForegroundWindow.return_value = 0
                wins = desktop.list_windows(**kw)
            self.assertEqual(len(wins), 1)
            self.assertEqual(wins[0]["surface"], expected_surface)


class UiaActionTests(unittest.TestCase):
    def test_deadline_expiring_during_lookup_prevents_ui_mutations(self):
        for action in ("focus", "invoke", "set_value"):
            worker = desktop.UiaWorker()
            self.addCleanup(worker.shutdown)
            clock = FakeClock()
            element, pattern = Mock(), Mock()
            pattern.CurrentIsReadOnly = False

            def expire(result):
                clock.now = 15.0
                return result

            element.GetCurrentPattern.return_value.QueryInterface.side_effect = lambda _: expire(pattern)
            with (
                self.subTest(action=action),
                patch.object(desktop, "time", clock),
                patch.object(desktop, "resolve_window", return_value={"handle": 20, "title": "Chat"}),
                patch.object(worker, "_ensure_ready"),
                patch.object(worker, "_uia", Mock()),
                patch.object(worker, "_uia_mod", Mock()),
                patch.object(worker, "_find_matching", return_value=element),
                patch.object(worker, "_read_element", side_effect=lambda _: expire({}) if action == "focus" else {}),
            ):
                with self.assertRaises(desktop._DeadlineExpired):
                    worker.act_ui(action, handle=20, name="Send")
                element.SetFocus.assert_not_called()
                pattern.Invoke.assert_not_called()
                pattern.SetValue.assert_not_called()

    def test_apartment_is_balanced_on_failure_retry_and_repeated_shutdown(self):
        worker = desktop.UiaWorker()
        events = []
        client = Mock()
        client.GetModule.side_effect = [RuntimeError("typelib unavailable"), None]
        with (
            patch.object(desktop.comtypes, "client", client, create=True),
            patch.dict(sys.modules, {"comtypes.gen": SimpleNamespace(UIAutomationClient=Mock())}),
            patch.object(desktop.comtypes, "CoInitializeEx", side_effect=lambda _: events.append(("init", get_ident()))),
            patch.object(desktop.comtypes, "CoUninitialize", side_effect=lambda: events.append(("release", get_ident()))),
        ):
            try:
                with patch.object(desktop.comtypes, "CoInitializeEx", side_effect=OSError("incompatible apartment")):
                    with self.assertRaisesRegex(OSError, "incompatible apartment"):
                        worker._executor.submit(worker._ensure_ready).result(timeout=2)
                self.assertEqual(events, [])
                with self.assertRaisesRegex(RuntimeError, "typelib unavailable"):
                    worker._executor.submit(worker._ensure_ready).result(timeout=2)
                for _ in range(2):
                    worker._executor.submit(worker._ensure_ready).result(timeout=2)
            finally:
                worker.shutdown()
                worker.shutdown()
        self.assertEqual([event for event, _ in events], ["init", "release", "init", "release"])
        self.assertEqual(len({thread for _, thread in events}), 1)
        self.assertNotEqual(events[0][1], get_ident())
