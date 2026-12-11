"""Zero-popup local Obsidian vault fast-lane for win-pilot."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from threading import Lock, RLock
from typing import Any
from urllib.parse import quote
from weakref import WeakValueDictionary


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*]')
_RESERVED_DEVICE = re.compile(
    r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9\xb9\xb2\xb3])", re.IGNORECASE
)
_PATH_LOCKS: WeakValueDictionary[Path, RLock] = WeakValueDictionary()
_PATH_LOCKS_GUARD = Lock()


def _path_lock(target: Path) -> RLock:
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(target)
        if lock is None:
            lock = _PATH_LOCKS[target] = RLock()
        return lock


def _obsidian_config_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return Path(appdata) / "obsidian" / "obsidian.json"
    return Path.home() / "AppData" / "Roaming" / "obsidian" / "obsidian.json"


def _load_vaults() -> list[dict[str, Any]]:
    cfg_path = _obsidian_config_path()
    if not cfg_path.exists():
        raise RuntimeError(f"Obsidian config not found at '{cfg_path}'.")
    raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    vaults_raw = raw.get("vaults", {}) if isinstance(raw, dict) else {}
    if not isinstance(vaults_raw, dict):
        return []
    vaults: list[dict[str, Any]] = []
    for vid, meta in vaults_raw.items():
        if not isinstance(meta, dict):
            continue
        path = meta.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        vpath = Path(path)
        try:
            if not vpath.is_absolute() or not vpath.is_dir():
                continue
        except (OSError, ValueError):
            continue
        try:
            timestamp = int(meta.get("ts", 0))
        except (TypeError, ValueError, OverflowError):
            timestamp = 0
        vaults.append(
            {
                "id": str(vid),
                "name": vpath.name,
                "path": str(vpath),
                "open": bool(meta.get("open", False)),
                "ts": timestamp,
            }
        )
    vaults.sort(key=lambda v: (not v["open"], -v["ts"]))
    return vaults


def _resolve_vault(vault: str = "") -> dict[str, Any]:
    vaults = _load_vaults()
    if not vaults:
        raise RuntimeError("No existing Obsidian vaults found in obsidian.json.")
    query = vault.strip()
    q = query.lower()
    if not q:
        return vaults[0]
    for v in vaults:
        if v["id"].lower() == q or v["name"].lower() == q or v["path"].lower() == q:
            return v
    query_path = Path(query)
    if query_path.is_absolute():
        try:
            resolved_query = query_path.resolve()
        except (OSError, ValueError, RuntimeError):
            resolved_query = None
        if resolved_query is not None:
            for v in vaults:
                try:
                    if Path(v["path"]).resolve() == resolved_query:
                        return v
                except (OSError, ValueError, RuntimeError):
                    continue
    matches = [v for v in vaults if q in v["name"].lower() or q in v["path"].lower()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        candidates = ", ".join(f"{v['name']} (ID: {v['id']})" for v in matches)
        raise RuntimeError(f"Ambiguous Obsidian vault '{vault}'. Matches: {candidates}. Use an exact vault ID or path.")
    raise RuntimeError(f"No Obsidian vault matched '{vault}'.")


def _iter_notes(root: Path, errors: list[OSError] | None = None) -> list[Path]:
    vault_root = root.resolve()
    notes: list[tuple[Path, int]] = []
    onerror = errors.append if errors is not None else None
    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        directory = Path(dirpath)
        resolved_directory = vault_root / directory.relative_to(root)
        walkable = []
        for name in dirnames:
            if name.lower() in (".obsidian", ".trash", ".git"):
                continue
            try:
                # Prune redirected directories, including Windows junctions.
                if (directory / name).resolve(strict=True) == resolved_directory / name:
                    walkable.append(name)
            except OSError as exc:
                if onerror is not None:
                    onerror(exc)
            except RuntimeError:
                continue
        dirnames[:] = walkable
        for fn in filenames:
            if not fn.lower().endswith(".md"):
                continue
            note = directory / fn
            try:
                resolved_note = note.resolve(strict=True)
                if vault_root not in resolved_note.parents:
                    continue
                info = resolved_note.stat()
            except OSError as exc:
                if onerror is not None:
                    onerror(exc)
                continue
            except RuntimeError:
                continue
            if stat.S_ISREG(info.st_mode):
                notes.append((note, info.st_mtime_ns))
    notes.sort(key=lambda entry: entry[1], reverse=True)
    return [note for note, _ in notes]


def _is_reserved_device(name: str) -> bool:
    return _RESERVED_DEVICE.fullmatch(name.partition(".")[0].rstrip(" ")) is not None


def _sanitize_title(title: str) -> str:
    cleaned = _CONTROL_CHARS.sub("", title).strip().rstrip(" .")
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    cleaned = _INVALID_NAME_CHARS.sub("_", cleaned).strip(" .")
    if not cleaned:
        raise ValueError("Note title must not be empty.")
    if _is_reserved_device(cleaned):
        raise ValueError(f"Note title '{cleaned}' is a reserved Windows device name.")
    return cleaned


def _safe_join(root: Path, folder: str, filename: str) -> Path:
    root = root.resolve()
    rel_folder = PureWindowsPath(folder.strip())
    if rel_folder.anchor:
        raise ValueError("Folder path must be relative to the vault root.")
    folder_names = [part for part in rel_folder.parts if part != ".."]
    for part in (*folder_names, filename):
        if (
            not part
            or part.endswith((" ", "."))
            or _CONTROL_CHARS.search(part)
            or _INVALID_NAME_CHARS.search(part)
            or _is_reserved_device(part)
        ):
            raise ValueError(f"Invalid Windows path component '{part}'.")
    base = root.joinpath(*rel_folder.parts).resolve()
    if base != root and root not in base.parents:
        raise ValueError("Folder path escapes vault root.")
    target = (base / filename).resolve()
    if root not in target.parents:
        raise ValueError("Target note path escapes vault root.")
    return target


class NoteNotFoundError(RuntimeError):
    """No note matched the requested title."""


class AmbiguousNoteError(ValueError):
    """Multiple notes matched the requested title at the same priority."""


def _filter_by_folder(root: Path, notes: list[Path], folder: str) -> list[Path]:
    relative = PureWindowsPath(folder.strip())
    if relative.anchor:
        raise ValueError("Folder path must be relative to the vault root.")
    if not relative.parts:
        return notes
    for part in relative.parts:
        if part != ".." and (
            part.endswith((" ", "."))
            or _CONTROL_CHARS.search(part)
            or _INVALID_NAME_CHARS.search(part)
            or _is_reserved_device(part)
        ):
            raise ValueError(f"Invalid Windows path component '{part}'.")
    vault_root = root.resolve()
    base = vault_root.joinpath(*relative.parts).resolve()
    if base == vault_root:
        return notes
    if vault_root not in base.parents:
        raise ValueError("Folder path escapes vault root.")
    prefix = base.relative_to(vault_root).as_posix().lower() + "/"
    return [p for p in notes if p.relative_to(root).as_posix().lower().startswith(prefix)]


def _find_note(root: Path, title: str, folder: str = "", *, allow_fuzzy: bool = True) -> Path:
    q = title.strip().replace("\\", "/")
    if not q:
        raise ValueError("Provide a note title.")
    relative = PureWindowsPath(q)
    if ".." in relative.parts:
        if relative.anchor:
            raise ValueError("Note path must be relative to the vault root.")
        vault_root = root.resolve()
        candidate = vault_root.joinpath(*relative.parts).resolve()
        if vault_root not in candidate.parents:
            raise ValueError("Note path escapes vault root.")
        q = candidate.relative_to(vault_root).as_posix()
    q_stem = q[:-3] if q.lower().endswith(".md") else q
    errors: list[OSError] = []
    notes = _filter_by_folder(root, _iter_notes(root, None if allow_fuzzy else errors), folder)
    relative_paths = {q, f"{q_stem}.md"}
    relative_paths_low = {path.lower() for path in relative_paths}
    q_low = q_stem.lower()
    tiers: list[list[Path]] = [[] for _ in range(5)]
    for p in notes:
        rel = p.relative_to(root).as_posix()
        rel_low = rel.lower()
        stem_low = p.stem.lower()
        if rel in relative_paths:
            tiers[0].append(p)
        elif rel_low in relative_paths_low:
            tiers[1].append(p)
        elif p.stem == q_stem:
            tiers[2].append(p)
        elif stem_low == q_low:
            tiers[3].append(p)
        elif allow_fuzzy and (q_low in stem_low or q_low in rel_low):
            tiers[4].append(p)
    for matches in tiers:
        if len(matches) == 1:
            return matches[0]
        if matches:
            candidates = ", ".join(sorted(p.relative_to(root).as_posix() for p in matches))
            raise AmbiguousNoteError(f"Ambiguous note '{title}'. Matches: {candidates}.")
    if not allow_fuzzy and errors:
        raise errors[0]
    raise NoteNotFoundError(f"No note matched '{title}' in vault '{root}'.")


def _write_new_note(target: Path, content: str) -> None:
    try:
        with open(target, "x", encoding="utf-8", newline="") as note:
            note.write(content)
    except FileExistsError as exc:
        raise RuntimeError(f"Note already exists at '{target}'. Pass overwrite=True to replace.") from exc


def _note_version(target: Path) -> tuple[int, int]:
    info = target.stat()
    return info.st_mtime_ns, info.st_size


def _replace_note(target: Path, content: str, *, expected_version: tuple[int, int] | None = None) -> None:
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", dir=target.parent, encoding="utf-8", newline="", delete=False) as note:
            temporary_path = Path(note.name)
            note.write(content)
        if expected_version is not None:
            try:
                current_version = _note_version(target)
            except FileNotFoundError:
                current_version = None
            if current_version != expected_version:
                raise RuntimeError("Target note was modified concurrently; retry append.")
        os.replace(temporary_path, target)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _open_in_obsidian(vault_id: str, rel_path: Path) -> str:
    rel_no_ext = rel_path.with_suffix("").as_posix()
    uri = f"obsidian://open?vault={quote(vault_id, safe='')}&file={quote(rel_no_ext, safe='')}"
    os.startfile(uri)  # type: ignore[attr-defined]
    return uri


def _open_result(vault_id: str, rel_path: Path) -> dict[str, Any]:
    try:
        uri = _open_in_obsidian(vault_id, rel_path)
    except Exception as exc:
        return {"opened": False, "open_error": str(exc)}
    return {"opened": True, "opened_uri": uri}


def _search_snippets(path: Path, query: str) -> list[str] | None:
    """Scan with bounded reads and return None for binary files."""
    snippets: list[str] = []
    line_breaks = "\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    overlap = len(query) - 1
    lineno = 1
    prefix = tail = ""
    matched = has_more_text = False
    with path.open(encoding="utf-8") as note:
        while chunk := note.read(64 * 1024):
            if "\x00" in chunk:
                return None
            # Read through EOF to detect decoding errors even after finding three snippets.
            if len(snippets) == 3:
                continue
            for part in chunk.splitlines(keepends=True):
                ends_line = part[-1] in line_breaks
                fragment = part[:-1] if ends_line else part
                if not matched:
                    window = tail + fragment.lower()
                    matched = query in window
                    tail = window[-overlap:] if overlap else ""
                if not prefix:
                    fragment = fragment.lstrip()
                remaining = 120 - len(prefix)
                prefix += fragment[:remaining]
                has_more_text = has_more_text or bool(fragment[remaining:].strip())
                if ends_line:
                    if matched:
                        snippet = prefix if has_more_text else prefix.rstrip()
                        snippets.append(f"L{lineno}: {snippet}")
                        if len(snippets) == 3:
                            break
                    lineno += 1
                    prefix = tail = ""
                    matched = has_more_text = False
    if len(snippets) < 3 and matched:
        snippet = prefix if has_more_text else prefix.rstrip()
        snippets.append(f"L{lineno}: {snippet}")
    return snippets


def obsidian_notes(
    action: str,
    title: str = "",
    content: str = "",
    folder: str = "",
    query: str = "",
    vault: str = "",
    overwrite: bool = False,
    open_in_app: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Execute zero-popup Obsidian vault operations directly on local Markdown files."""
    act = action.strip().lower()
    if act == "list_vaults":
        vaults = _load_vaults()
        return {"action": "list_vaults", "count": len(vaults), "vaults": vaults}

    v = _resolve_vault(vault)
    root = Path(v["path"]).resolve()
    lim = max(1, min(int(limit), 200))

    if act == "list":
        notes = _filter_by_folder(root, _iter_notes(root), folder)
        items = []
        for p in notes:
            try:
                size = p.stat().st_size
            except OSError:
                continue
            items.append({"title": p.stem, "relative_path": p.relative_to(root).as_posix(), "bytes": size})
            if len(items) >= lim:
                break
        return {"action": "list", "vault": v["name"], "total": len(notes), "notes": items}

    if act == "read":
        target = _find_note(root, title or query, folder=folder)
        text = target.read_text(encoding="utf-8")
        rel = target.relative_to(root)
        res: dict[str, Any] = {
            "action": "read",
            "vault": v["name"],
            "title": target.stem,
            "path": str(target),
            "relative_path": rel.as_posix(),
            "chars": len(text),
            "content": text,
        }
        if open_in_app:
            res.update(_open_result(v["id"], rel))
        return res

    if act == "create":
        safe_name = _sanitize_title(title) + ".md"
        target = _safe_join(root, folder, safe_name)
        with _path_lock(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            if overwrite:
                _replace_note(target, content)
            else:
                _write_new_note(target, content)
        rel = target.relative_to(root)
        res = {
            "action": "create",
            "vault": v["name"],
            "title": target.stem,
            "path": str(target),
            "relative_path": rel.as_posix(),
            "chars": len(content),
            "written": True,
        }
        if open_in_app:
            res.update(_open_result(v["id"], rel))
        return res

    if act == "append":
        try:
            target = _find_note(root, title, folder=folder, allow_fuzzy=False)
        except NoteNotFoundError:
            safe_name = _sanitize_title(title) + ".md"
            target = _safe_join(root, folder, safe_name)
            existing_target = None
            with _path_lock(target):
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    # Another writer may have created the note since the scan.
                    try:
                        existing_target = _find_note(root, title, folder=folder, allow_fuzzy=False)
                    except NoteNotFoundError:
                        pass
                if existing_target is None:
                    _write_new_note(target, content)
            new_text = content
        else:
            existing_target = target
        if existing_target is not None:
            target = existing_target
            destination = target.resolve(strict=True)
            if root not in destination.parents:
                raise ValueError("Target note path escapes vault root.")
            with _path_lock(destination):
                version = _note_version(destination)
                with destination.open(encoding="utf-8", newline="") as note:
                    existing = note.read()
                sep = ""
                if existing and not existing.endswith(("\r", "\n")):
                    last_newline = existing.rfind("\n")
                    sep = "\r\n" if last_newline > 0 and existing[last_newline - 1] == "\r" else "\n"
                new_text = existing + sep + content
                _replace_note(destination, new_text, expected_version=version)
        rel = target.relative_to(root)
        res = {
            "action": "append",
            "vault": v["name"],
            "title": target.stem,
            "path": str(target),
            "relative_path": rel.as_posix(),
            "chars": len(new_text),
            "written": True,
        }
        if open_in_app:
            res.update(_open_result(v["id"], rel))
        return res

    if act == "search":
        q = (query or title).strip()
        if not q:
            raise ValueError("Provide a non-empty query for search.")
        q_low = q.lower()
        matches: list[dict[str, Any]] = []
        skipped = 0
        for p in _filter_by_folder(root, _iter_notes(root), folder):
            rel = p.relative_to(root).as_posix()
            title_hit = q_low in p.stem.lower() or q_low in rel.lower()
            try:
                snippets = _search_snippets(p, q_low)
            except (OSError, UnicodeDecodeError):
                skipped += 1
                continue
            if snippets is None:
                skipped += 1
                continue
            if title_hit or snippets:
                matches.append(
                    {
                        "title": p.stem,
                        "relative_path": rel,
                        "path": str(p),
                        "snippets": snippets,
                    }
                )
                if len(matches) >= lim:
                    break
        return {
            "action": "search",
            "vault": v["name"],
            "query": q,
            "count": len(matches),
            "matches": matches,
            "skipped": skipped,
        }

    raise ValueError(f"Unsupported obsidian_notes action '{action}'. Use list_vaults, list, read, create, append, or search.")
