"""Zero-popup local Obsidian vault fast-lane for win-pilot."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote


def _obsidian_config_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return Path(appdata) / "obsidian" / "obsidian.json"
    return Path.home() / "AppData" / "Roaming" / "obsidian" / "obsidian.json"


def _load_vaults() -> list[dict[str, Any]]:
    cfg_path = _obsidian_config_path()
    if not cfg_path.exists():
        raise RuntimeError(f"Obsidian config not found at '{cfg_path}'.")
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    vaults_raw = raw.get("vaults", {}) if isinstance(raw, dict) else {}
    vaults: list[dict[str, Any]] = []
    for vid, meta in vaults_raw.items():
        if not isinstance(meta, dict):
            continue
        vpath = Path(str(meta.get("path", "")))
        if not vpath.exists():
            continue
        vaults.append(
            {
                "id": str(vid),
                "name": vpath.name,
                "path": str(vpath),
                "open": bool(meta.get("open", False)),
                "ts": int(meta.get("ts", 0) or 0),
            }
        )
    vaults.sort(key=lambda v: (not v["open"], -v["ts"]))
    return vaults


def _resolve_vault(vault: str = "") -> dict[str, Any]:
    vaults = _load_vaults()
    if not vaults:
        raise RuntimeError("No existing Obsidian vaults found in obsidian.json.")
    q = vault.strip().lower()
    if not q:
        return vaults[0]
    for v in vaults:
        if v["id"].lower() == q or v["name"].lower() == q or v["path"].lower() == q:
            return v
    for v in vaults:
        if q in v["name"].lower() or q in v["path"].lower():
            return v
    raise RuntimeError(f"No Obsidian vault matched '{vault}'.")


def _iter_notes(root: Path) -> list[Path]:
    notes: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".obsidian", ".trash", ".git")]
        for fn in filenames:
            if fn.lower().endswith(".md"):
                notes.append(Path(dirpath) / fn)
    notes.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return notes


def _sanitize_title(title: str) -> str:
    cleaned = title.strip()
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    cleaned = re.sub(r'[<>:"/\\|?*]', "_", cleaned).strip(" .")
    if not cleaned:
        raise ValueError("Note title must not be empty.")
    return cleaned


def _safe_join(root: Path, folder: str, filename: str) -> Path:
    base = root
    if folder.strip():
        rel_folder = Path(folder.strip().strip("/\\"))
        base = (root / rel_folder).resolve()
        if root.resolve() not in base.parents and base != root.resolve():
            raise ValueError("Folder path escapes vault root.")
    target = (base / filename).resolve()
    if root.resolve() not in target.parents:
        raise ValueError("Target note path escapes vault root.")
    return target


def _find_note(root: Path, title: str, folder: str = "") -> Path:
    q = title.strip()
    if not q:
        raise ValueError("Provide a note title.")
    q_stem = q[:-3] if q.lower().endswith(".md") else q
    notes = _iter_notes(root)
    if folder.strip():
        folder_low = folder.strip().strip("/\\").replace("\\", "/").lower()
        notes = [
            p
            for p in notes
            if p.relative_to(root).as_posix().lower().startswith(folder_low + "/")
        ]

    # Exact relative path or exact stem match first, then case-insensitive, then substring.
    for p in notes:
        rel = p.relative_to(root).as_posix()
        if rel == q or rel == f"{q_stem}.md" or p.stem == q_stem:
            return p
    q_low = q_stem.lower()
    for p in notes:
        if p.stem.lower() == q_low:
            return p
    partial = [p for p in notes if q_low in p.stem.lower() or q_low in p.relative_to(root).as_posix().lower()]
    if not partial:
        raise RuntimeError(f"No note matched '{title}' in vault '{root}'.")
    return partial[0]


def _open_in_obsidian(vault_name: str, rel_path: Path) -> str:
    rel_no_ext = rel_path.with_suffix("").as_posix()
    uri = f"obsidian://open?vault={quote(vault_name)}&file={quote(rel_no_ext)}"
    os.startfile(uri)  # type: ignore[attr-defined]
    return uri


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
    root = Path(v["path"])
    lim = max(1, min(int(limit), 200))

    if act == "list":
        notes = _iter_notes(root)
        if folder.strip():
            f_low = folder.strip().strip("/\\").replace("\\", "/").lower()
            notes = [p for p in notes if p.relative_to(root).as_posix().lower().startswith(f_low + "/")]
        items = [
            {
                "title": p.stem,
                "relative_path": p.relative_to(root).as_posix(),
                "bytes": p.stat().st_size,
            }
            for p in notes[:lim]
        ]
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
            res["opened_uri"] = _open_in_obsidian(v["name"], rel)
        return res

    if act == "create":
        safe_name = _sanitize_title(title) + ".md"
        target = _safe_join(root, folder, safe_name)
        if target.exists() and not overwrite:
            raise RuntimeError(f"Note already exists at '{target}'. Pass overwrite=True to replace.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        rel = target.relative_to(root)
        res = {
            "action": "create",
            "vault": v["name"],
            "title": target.stem,
            "path": str(target),
            "relative_path": rel.as_posix(),
            "chars": len(content),
        }
        if open_in_app:
            res["opened_uri"] = _open_in_obsidian(v["name"], rel)
        return res

    if act == "append":
        try:
            target = _find_note(root, title, folder=folder)
            existing = target.read_text(encoding="utf-8")
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            new_text = existing + sep + content
        except RuntimeError:
            safe_name = _sanitize_title(title) + ".md"
            target = _safe_join(root, folder, safe_name)
            target.parent.mkdir(parents=True, exist_ok=True)
            new_text = content
        target.write_text(new_text, encoding="utf-8")
        rel = target.relative_to(root)
        res = {
            "action": "append",
            "vault": v["name"],
            "title": target.stem,
            "path": str(target),
            "relative_path": rel.as_posix(),
            "chars": len(new_text),
        }
        if open_in_app:
            res["opened_uri"] = _open_in_obsidian(v["name"], rel)
        return res

    if act == "search":
        q = (query or title).strip()
        if not q:
            raise ValueError("Provide a non-empty query for search.")
        q_low = q.lower()
        matches: list[dict[str, Any]] = []
        for p in _iter_notes(root):
            rel = p.relative_to(root).as_posix()
            title_hit = q_low in p.stem.lower() or q_low in rel.lower()
            snippets: list[str] = []
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if q_low in line.lower():
                    snippets.append(f"L{lineno}: {line.strip()[:120]}")
                    if len(snippets) >= 3:
                        break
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
        return {"action": "search", "vault": v["name"], "query": q, "count": len(matches), "matches": matches}

    raise ValueError(f"Unsupported obsidian_notes action '{action}'. Use list_vaults, list, read, create, append, or search.")
