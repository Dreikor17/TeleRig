"""An account renamed to its callsign: its own files follow it (2026-12-08, the one-account TeleRig).

Each account keeps three files under the config folder, named by the hex of its name (uid): its panel
layout (layout_store), its memories (memory_store) and its logbook (log_store). accounts.rename_user()
moves the record; move() moves the files first (each under its own OS lock, os.replace, the caches
dropped), and back() puts them back when the record could not move. A target that is already there is
never overwritten: check() names it first.
"""
from __future__ import annotations

import os
from typing import List, Optional

from . import layout_store, log_store, memory_store
from .store import StoreMissing

MODULES = (layout_store, memory_store, log_store)


def check(old: str, new: str) -> Optional[str]:
    """None when every file of `old` can move to `new`, else what is in the way."""
    if old == new:
        return None
    for m in MODULES:
        if m.path_for(old).exists() and m.path_for(new).exists():
            return f"{m.path_for(new).name} is there already."
    return None


def _move_one(m, old: str, new: str) -> bool:
    src, dst = m.path_for(old), m.path_for(new)
    if not src.exists():
        return False
    st = m._store(old)
    try:
        with st.hold_lock(create=False):
            if dst.exists():
                raise FileExistsError(str(dst))
            os.replace(src, dst)
    except StoreMissing:
        return False
    with m._mu:
        m._stores.pop(src, None)
        m._stores.pop(dst, None)
    return True


def move(old: str, new: str) -> List[str]:
    """Moves old's files to new's names; returns the modules moved (for back()). On an error the ones
    already moved go back before it is raised."""
    done: List[str] = []
    if old == new:
        return done
    try:
        for m in MODULES:
            if _move_one(m, old, new):
                done.append(m.__name__)
    except Exception:
        back(old, new, done)
        raise
    return done


def back(old: str, new: str, done: List[str]) -> None:
    """The record did not move: the files moved go back (best effort)."""
    for m in MODULES:
        if m.__name__ in done:
            try:
                _move_one(m, new, old)
            except Exception:
                pass
