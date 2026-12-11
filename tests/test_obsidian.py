import errno
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

from src import obsidian


class ObsidianTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.vault = self.directory / "Work Notes"
        self.vault.mkdir()
        self.config = self.directory / "obsidian.json"
        self.write_config({"work": {"path": str(self.vault), "ts": 4}})
        self.enterContext(patch.object(obsidian, "_obsidian_config_path", return_value=self.config))
        self.start_app = self.enterContext(patch.object(obsidian.os, "startfile"))

    def write_config(self, vaults):
        self.config.write_text(json.dumps({"vaults": vaults}), encoding="utf-8-sig")

    def write_note(self, relative_path, content):
        note = self.vault / relative_path
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_bytes(content)
        return note

    def test_config_accepts_bom_and_ignores_invalid_entries(self):
        personal = self.directory / "Personal"
        personal.mkdir()
        self.write_config({
            "work": {"path": str(self.vault), "ts": {"corrupt": True}, "open": True},
            "personal": {"path": str(personal), "ts": "12"},
            "not_mapping": [],
            "not_string": {"path": 1},
            "relative": {"path": "relative"},
            "blank": {"path": " "},
            "missing": {"path": str(self.directory / "missing")},
        })
        self.assertEqual(
            [(v["id"], v["ts"], v["open"]) for v in obsidian._load_vaults()],
            [("work", 0, True), ("personal", 12, False)],
        )

    def test_fuzzy_vault_lookup_reports_ambiguity(self):
        shared = self.directory / "Shared Notes"
        shared.mkdir()
        self.write_config({"work": {"path": str(self.vault)}, "shared": {"path": str(shared)}})
        with self.assertRaisesRegex(RuntimeError, "Ambiguous Obsidian vault"):
            obsidian._resolve_vault("Notes")
        self.assertEqual(obsidian._resolve_vault("WORK")["path"], str(self.vault))

    def test_sanitize_title_rejects_devices_and_removes_control_characters(self):
        for reserved in ("CON", "nul", "COM1", "CON.txt.md", "C\x00ON"):
            with self.subTest(title=reserved), self.assertRaisesRegex(ValueError, "reserved Windows device"):
                obsidian._sanitize_title(reserved)
        self.assertEqual(obsidian._sanitize_title(" A\x00B\x1fC\x7f?.md "), "ABC_")
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            obsidian._sanitize_title("\x00\x1f")

    def test_path_helpers_reject_absolute_paths_and_vault_escapes(self):
        for folder in (r"..\outside", r"inside\..\..", r"C:\outside", r"\outside"):
            with self.subTest(folder=folder):
                with self.assertRaisesRegex(ValueError, "relative|escapes"):
                    obsidian._safe_join(self.vault, folder, "note.md")
                with self.assertRaisesRegex(ValueError, "relative|escapes"):
                    obsidian._filter_by_folder(self.vault, [], folder)
        self.assertEqual(
            obsidian._safe_join(self.vault, r"inside\sub", "note.md"), self.vault / "inside/sub/note.md"
        )

    def test_exact_relative_path_wins_over_newer_matching_stem(self):
        daily = self.write_note("daily.md", b"root")
        nested = self.write_note("sub/daily.md", b"nested")
        os.utime(daily, (1_600_000_000, 1_600_000_000))
        os.utime(nested, (1_700_000_000, 1_700_000_000))
        self.assertEqual(obsidian._find_note(self.vault, "daily.md"), daily)
        self.assertEqual(obsidian._find_note(self.vault, "DAILY.md"), daily)
        self.assertEqual(obsidian._find_note(self.vault, "sub/daily"), nested)
        self.assertEqual(obsidian._find_note(self.vault, "dail", folder="sub"), nested)

    def test_read_and_append_accept_windows_path_separators(self):
        nested = self.write_note("sub/daily.md", b"nested")
        existing = b"nested"
        for title in (r"sub\daily", r"sub\daily.md"):
            with self.subTest(title=title):
                result = obsidian.obsidian_notes("read", title=title)
                self.assertEqual(result["relative_path"], "sub/daily.md")
                self.assertEqual(result["content"], existing.decode("utf-8"))
                result = obsidian.obsidian_notes("append", title=title, content="new")
                self.assertEqual(result["relative_path"], "sub/daily.md")
                existing += b"\nnew"
                self.assertEqual(nested.read_bytes(), existing)
        self.assertFalse((self.vault / "sub_daily.md").exists())

    def test_read_and_append_reject_title_paths_escaping_the_vault(self):
        for action in ("read", "append"):
            for title in (r"..\daily", "sub/../../daily.md"):
                with self.subTest(action=action, title=title):
                    with self.assertRaisesRegex(ValueError, "Note path escapes vault root"):
                        obsidian.obsidian_notes(action, title=title, content="new")
        self.assertEqual(list(self.vault.iterdir()), [])
        self.write_note("sub/daily.md", b"nested")
        result = obsidian.obsidian_notes("read", title=r"sub\..\sub\daily.md")
        self.assertEqual(result["relative_path"], "sub/daily.md")

    def test_append_does_not_write_on_ambiguous_exact_title(self):
        first = self.write_note("one/daily.md", b"one")
        second = self.write_note("two/daily.md", b"two")
        with self.assertRaisesRegex(obsidian.AmbiguousNoteError, r"one/daily\.md.*two/daily\.md"):
            obsidian.obsidian_notes("append", title="daily", content="new")
        self.assertEqual(first.read_bytes(), b"one")
        self.assertEqual(second.read_bytes(), b"two")
        self.assertFalse((self.vault / "daily.md").exists())

    def test_append_creates_on_missing_exact_note_without_editing_fuzzy_match(self):
        existing = self.write_note("daily journal.md", b"old")
        result = obsidian.obsidian_notes("append", title="daily", content="new")
        self.assertTrue(result["written"])
        self.assertEqual(result["relative_path"], "daily.md")
        self.assertEqual((self.vault / "daily.md").read_bytes(), b"new")
        self.assertEqual(existing.read_bytes(), b"old")

    def test_append_propagates_permission_error_before_creation(self):
        hidden_note = self.write_note("private/daily.md", b"original")
        real_scandir = os.scandir

        def scandir(path):
            if Path(path) == hidden_note.parent:
                raise PermissionError(errno.EACCES, "access denied", path)
            return real_scandir(path)

        # Inject the error at directory enumeration so the real os.walk handles it.
        with patch.object(obsidian.os, "scandir", side_effect=scandir):
            for folder in ("", "private"):
                with self.subTest(folder=folder):
                    with self.assertRaisesRegex(PermissionError, "access denied"):
                        obsidian.obsidian_notes("append", title="daily", content="new", folder=folder)
        self.assertEqual(list(self.vault.rglob("*.md")), [hidden_note])
        self.assertEqual(hidden_note.read_bytes(), b"original")

    def test_create_is_exclusive_and_overwrite_uses_atomic_replace(self):
        note = self.vault / "daily.md"
        with patch.object(obsidian, "open", wraps=open, create=True) as open_note:
            result = obsidian.obsidian_notes("create", title="daily", content="original")
            self.assertTrue(result["written"])
            open_note.assert_called_once_with(note, "x", encoding="utf-8", newline="")
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            obsidian.obsidian_notes("create", title="daily", content="collision")
        self.assertEqual(note.read_bytes(), b"original")

        real_replace = os.replace

        def replace(source, target):
            self.assertEqual(source.parent, target.parent)
            self.assertNotEqual(source, target)
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(source.read_bytes(), b"replacement")
            real_replace(source, target)

        with patch.object(obsidian.os, "replace", side_effect=replace) as atomic_replace:
            result = obsidian.obsidian_notes("create", title="daily", content="replacement", overwrite=True)
        atomic_replace.assert_called_once()
        self.assertTrue(result["written"])
        self.assertEqual(note.read_bytes(), b"replacement")
        self.assertEqual(list(self.vault.iterdir()), [note])

    def test_append_preserves_existing_line_endings(self):
        for title, newline in (("windows", b"\r\n"), ("unix", b"\n")):
            with self.subTest(title=title):
                existing = b"first" + newline + b"second"
                note = self.write_note(f"{title}.md", existing)
                result = obsidian.obsidian_notes("append", title=title, content="third")
                self.assertTrue(result["written"])
                self.assertEqual(note.read_bytes(), existing + newline + b"third")

    def test_concurrent_appends_preserve_both_segments(self):
        note = self.write_note("daily.md", b"original")
        both_found_note = Barrier(2, timeout=5)
        first_replacing = Event()
        second_locking = Event()
        find_note = obsidian._find_note
        path_lock = obsidian._path_lock
        replace_note = obsidian._replace_note

        def find(root, title, **kwargs):
            target = find_note(root, title, **kwargs)
            both_found_note.wait()
            if title == "daily.md":
                self.assertTrue(first_replacing.wait(timeout=5))
            return target

        def lock(target):
            if first_replacing.is_set():
                second_locking.set()
            return path_lock(target)

        def replace(target, content, **kwargs):
            if content.endswith("\nfirst"):
                first_replacing.set()
                self.assertTrue(second_locking.wait(timeout=5))
            replace_note(target, content, **kwargs)

        with (
            patch.object(obsidian, "_find_note", side_effect=find),
            patch.object(obsidian, "_path_lock", side_effect=lock),
            patch.object(obsidian, "_replace_note", side_effect=replace),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(obsidian.obsidian_notes, "append", title="daily", content="first")
            second = pool.submit(obsidian.obsidian_notes, "append", title="daily.md", content="second")
            self.assertTrue(first.result(timeout=10)["written"])
            self.assertTrue(second.result(timeout=10)["written"])
        self.assertEqual(note.read_bytes(), b"original\nfirst\nsecond")

    def test_concurrent_appends_to_missing_note_preserve_both_segments(self):
        both_missed_note = Barrier(2, timeout=5)
        find_note = obsidian._find_note

        def find(*args, **kwargs):
            try:
                return find_note(*args, **kwargs)
            except obsidian.NoteNotFoundError:
                both_missed_note.wait()
                raise

        with patch.object(obsidian, "_find_note", side_effect=find), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(obsidian.obsidian_notes, "append", title="daily", content="first")
            second = pool.submit(obsidian.obsidian_notes, "append", title="daily.md", content="second")
            self.assertTrue(first.result(timeout=10)["written"])
            self.assertTrue(second.result(timeout=10)["written"])
        self.assertCountEqual((self.vault / "daily.md").read_bytes().splitlines(), [b"first", b"second"])

    def test_append_detects_external_edit_and_preserves_it(self):
        note = self.write_note("daily.md", b"original")
        open_temporary = obsidian.NamedTemporaryFile

        def edit_during_replacement(*args, **kwargs):
            note.write_bytes(b"external edit")
            return open_temporary(*args, **kwargs)

        with patch.object(obsidian, "NamedTemporaryFile", side_effect=edit_during_replacement):
            with self.assertRaisesRegex(RuntimeError, r"Target note was modified concurrently; retry append\."):
                obsidian.obsidian_notes("append", title="daily", content="new")
        self.assertEqual(note.read_bytes(), b"external edit")
        self.assertEqual(list(self.vault.iterdir()), [note])

    def test_search_scopes_folder_and_counts_binary_and_invalid_utf8_as_skipped(self):
        self.write_note("work/sub/valid.md", b"line one\nNeedle here\n")
        self.write_note("work/needle-binary.md", b"needle\x00payload")
        self.write_note("work/needle-invalid.md", b"needle\xff")
        self.write_note("work-other/valid.md", b"other needle")
        self.write_note("work-other/invalid.md", b"\xff")
        result = obsidian.obsidian_notes("search", folder="work", query="needle")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["matches"][0]["relative_path"], "work/sub/valid.md")
        self.assertEqual(result["matches"][0]["snippets"], ["L2: Needle here"])

    def test_open_uri_percent_encodes_vault_id_and_file_path(self):
        uri = obsidian._open_in_obsidian("vault & id", Path("notes folder/笔记 #1.md"))
        self.assertEqual(uri, "obsidian://open?vault=vault%20%26%20id&file=notes%20folder%2F%E7%AC%94%E8%AE%B0%20%231")
        self.start_app.assert_called_once_with(uri)

    def test_open_failure_does_not_undo_write(self):
        self.start_app.side_effect = OSError("no Obsidian URI handler")
        result = obsidian.obsidian_notes("create", title="daily", content="saved", open_in_app=True)
        self.assertTrue(result["written"])
        self.assertFalse(result["opened"])
        self.assertEqual(result["open_error"], "no Obsidian URI handler")
        self.assertEqual((self.vault / "daily.md").read_bytes(), b"saved")
